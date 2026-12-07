"""Postgres store for runs, the append-only event log, and the response cache.

One connection is kept per thread and reused. Opening a TCP connection per
query exhausts Docker Desktop's port proxy long before Postgres itself is
unhappy. psycopg connections are not shared across threads, so each thread
owns the one it opened.

Docker Desktop's port proxy can also drop a connection that is already open,
or a brand-new handshake, while Postgres stays up. The handshake retry lives
in `db.connect` (migrations, the advisory lock, and a replacement query
connection). A cached connection that is closed or broken is discarded. A
statement that raises OperationalError discards it too. Reads are retried.
An append is retried only when an idempotency key makes a duplicate insert
a no-op. Other writes are not retried: the failed call raises, and the next
call opens a new connection.

Appends take a row lock on the run, then allocate `max(seq) + 1`. The unique
constraint is the backstop if two connections race. The session advisory lock
in `run_lock` is a separate autocommit connection: a killed process drops
that session, Postgres releases the lock, and the next resume can proceed.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeVar
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from conductor.db import apply_migrations, connect
from conductor.events import Event, EventType


class StoreError(Exception):
    pass


class RunNotFound(StoreError):
    pass


class RunClosed(StoreError):
    """The run already has a terminal event. Nothing more may be appended.

    The API cancels a run by appending `RunFailed` while a worker may still be
    inside a tool. The worker's next append lands here instead of writing
    after the terminal event, and the loop folds the closed log and returns.
    """

    def __init__(self, run_id: UUID, status: str) -> None:
        super().__init__(f"run {run_id} is {status}")
        self.run_id = run_id
        self.status = status


class IdempotencyConflict(StoreError):
    def __init__(self, idempotency_key: str) -> None:
        super().__init__(f"observation already recorded for {idempotency_key}")
        self.idempotency_key = idempotency_key


@dataclass(frozen=True)
class NewEvent:
    type: EventType
    payload: dict[str, Any]
    idempotency_key: str | None = None


_TERMINAL_STATUS = {
    EventType.RUN_COMPLETED: "completed",
    EventType.RUN_FAILED: "failed",
    EventType.BUDGET_EXCEEDED: "budget_exceeded",
    EventType.RUN_STARTED: "running",
}


_T = TypeVar("_T")
_READ_ATTEMPTS = 3
# OperationalError: the server closed a live socket ("consuming input failed").
# InterfaceError: we touched a connection that is already closed.
_TRANSIENT = (psycopg.OperationalError, psycopg.InterfaceError)


class Store:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self._local = threading.local()

    def migrate(self) -> list[str]:
        return apply_migrations(self.database_url)

    def create_run(
        self,
        run_id: UUID,
        task: str,
        workspace_dir: str,
        config: dict[str, Any],
        started: NewEvent,
    ) -> Event:
        """Insert the run row and its RunStarted event in one transaction.

        A crash between those two writes would leave a run that can never
        resume: the header says running, the log is empty, and the folder
        has no first event to fold. One commit closes that window.
        """

        if started.type is not EventType.RUN_STARTED:
            raise StoreError("the first event of a run must be RunStarted")
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO runs (id, task, status, workspace_dir, config)
                VALUES (%s, %s, 'running', %s, %s)
                """,
                (run_id, task, workspace_dir, Jsonb(config)),
            )
            return self._insert(conn, run_id, 1, started)

    def get_run(self, run_id: UUID) -> dict[str, Any] | None:
        def op(conn: psycopg.Connection[dict[str, Any]]) -> dict[str, Any] | None:
            return conn.execute(
                """
                SELECT id, task, status, workspace_dir, config, created_at, updated_at
                FROM runs
                WHERE id = %s
                """,
                (run_id,),
            ).fetchone()

        return self._read(op)

    def append(self, run_id: UUID, event: NewEvent) -> Event:
        stored = self.append_many(run_id, [event])
        return stored[0]

    def append_many(self, run_id: UUID, events: list[NewEvent]) -> list[Event]:
        if not events:
            return []
        # A concurrent append can take the same seq between our read and our
        # insert. The unique constraint fails the transaction; retry against
        # the newly committed max. An idempotency-key conflict is not a race:
        # the observation is already durable, and the caller treats it as a no-op.
        # A dropped connection is retried only for that same case. A batch with
        # no key could have committed before the error came back, and a second
        # insert would duplicate it.
        last_error: Exception | None = None
        for attempt in range(_READ_ATTEMPTS):
            try:
                return self._append_once(run_id, events)
            except psycopg.errors.UniqueViolation as exc:
                constraint = exc.diag.constraint_name or ""
                detail = " ".join(
                    part
                    for part in (
                        constraint,
                        exc.diag.message_primary,
                        exc.diag.message_detail,
                    )
                    if part
                )
                if "idempotency" in detail:
                    key = next(
                        (item.idempotency_key for item in events if item.idempotency_key),
                        "",
                    )
                    raise IdempotencyConflict(key or "") from exc
                if constraint != "events_run_seq_uq":
                    raise
                last_error = exc
            except _TRANSIENT as exc:
                self._discard()
                if not _retryable_append(events):
                    raise
                last_error = exc
                if attempt + 1 == _READ_ATTEMPTS:
                    raise
                time.sleep(0.05 * (attempt + 1))
        raise StoreError("could not allocate an event sequence") from last_error

    def load_events(self, run_id: UUID) -> list[Event]:
        def op(conn: psycopg.Connection[dict[str, Any]]) -> list[dict[str, Any]]:
            return conn.execute(
                """
                SELECT seq, type, payload, idempotency_key, created_at
                FROM events
                WHERE run_id = %s
                ORDER BY seq
                """,
                (run_id,),
            ).fetchall()

        return [_event_from_row(row) for row in self._read(op)]

    def find_observation(self, run_id: UUID, idempotency_key: str) -> Event | None:
        def op(conn: psycopg.Connection[dict[str, Any]]) -> dict[str, Any] | None:
            return conn.execute(
                """
                SELECT seq, type, payload, idempotency_key, created_at
                FROM events
                WHERE run_id = %s AND idempotency_key = %s
                """,
                (run_id, idempotency_key),
            ).fetchone()

        row = self._read(op)
        if row is None:
            return None
        return _event_from_row(row)

    def cache_get(self, cache_key: str) -> dict[str, Any] | None:
        def op(conn: psycopg.Connection[dict[str, Any]]) -> dict[str, Any] | None:
            return conn.execute(
                "SELECT response FROM llm_cache WHERE cache_key = %s",
                (cache_key,),
            ).fetchone()

        row = self._read(op)
        if row is None:
            return None
        response = row["response"]
        if not isinstance(response, dict):
            raise StoreError("llm_cache.response was not a JSON object")
        return response

    def cache_put(
        self,
        cache_key: str,
        *,
        provider: str,
        model: str,
        request: dict[str, Any],
        response: dict[str, Any],
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO llm_cache (cache_key, provider, model, request, response)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (cache_key) DO NOTHING
                """,
                (cache_key, provider, model, Jsonb(request), Jsonb(response)),
            )

    @contextmanager
    def run_lock(self, run_id: UUID) -> Iterator[None]:
        """Block other resumers of this run until the block exits or we die.

        This connection is not the reused query connection. The advisory lock
        is session-level, so it has to live on a connection that stays open
        for the whole critical section and is not committed away.
        """

        key = advisory_key(str(run_id), "run")
        conn = _connect_with_retry(self.database_url, autocommit=True)
        try:
            conn.execute("SELECT pg_advisory_lock(%s)", (key,))
            try:
                yield
            finally:
                # A dead session already dropped the lock. An unlock error
                # here must not replace the exception from the body.
                _unlock_quietly(conn, key)
        finally:
            _close_quietly(conn)

    def reset_for_tests(self) -> None:
        """Empty the tables. Tests only.

        The append-only triggers would refuse a truncate, which is what we
        want in production. Tests disable them for the duration of the
        cleanup and turn them back on before returning.
        """

        with self._connection() as conn:
            conn.execute("ALTER TABLE events DISABLE TRIGGER USER")
            try:
                conn.execute(
                    "TRUNCATE rl_rewards, run_jobs, events, llm_cache, runs, eval_jobs, "
                    "code_chunks, model_quota, spend_ledger, github_deliveries, playground_runs, "
                    "playground_sessions RESTART IDENTITY CASCADE"
                )
            finally:
                conn.execute("ALTER TABLE events ENABLE TRIGGER USER")

    def _read(self, op: Callable[[psycopg.Connection[dict[str, Any]]], _T]) -> _T:
        """Run a read, retrying a dropped connection.

        The operation must not write. A transient OperationalError is the
        Docker port-proxy closing an idle socket, not a statement result.
        """

        last: psycopg.Error | None = None
        for attempt in range(_READ_ATTEMPTS):
            try:
                with self._connection() as conn:
                    return op(conn)
            except _TRANSIENT as exc:
                last = exc
                self._discard()
                if attempt + 1 == _READ_ATTEMPTS:
                    raise
                time.sleep(0.05 * (attempt + 1))
        raise StoreError("read failed") from last

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """One transaction on this thread's connection. The connection stays open."""

        conn = self._borrow()
        try:
            yield conn
            conn.commit()
        except _TRANSIENT:
            # The socket died under us. Do not hand this connection to the
            # next statement on the thread.
            _rollback_quietly(conn)
            self._discard()
            raise
        except Exception:
            _rollback_quietly(conn)
            if _dead(conn):
                self._discard()
            raise

    def _borrow(self) -> psycopg.Connection[dict[str, Any]]:
        conn = getattr(self._local, "conn", None)
        if isinstance(conn, psycopg.Connection) and not _dead(conn):
            if conn.info.transaction_status != TransactionStatus.IDLE:
                _rollback_quietly(conn)
            if not _dead(conn) and conn.info.transaction_status == TransactionStatus.IDLE:
                return conn
        self._discard()
        fresh = _connect_with_retry(self.database_url)
        self._local.conn = fresh
        return fresh

    def _discard(self) -> None:
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if isinstance(conn, psycopg.Connection):
            _close_quietly(conn)

    def _append_once(self, run_id: UUID, events: list[NewEvent]) -> list[Event]:
        with self._connection() as conn:
            locked = conn.execute(
                "SELECT id, status FROM runs WHERE id = %s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if locked is None:
                raise RunNotFound(str(run_id))
            if locked["status"] != "running":
                raise RunClosed(run_id, str(locked["status"]))
            current = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM events WHERE run_id = %s",
                (run_id,),
            ).fetchone()
            if current is None:
                raise StoreError("sequence query returned no row")
            seq = int(current["seq"])
            stored: list[Event] = []
            for offset, item in enumerate(events, start=1):
                stored.append(self._insert(conn, run_id, seq + offset, item))
            status = _TERMINAL_STATUS.get(events[-1].type)
            if status is None:
                conn.execute(
                    "UPDATE runs SET updated_at = now() WHERE id = %s",
                    (run_id,),
                )
            else:
                conn.execute(
                    "UPDATE runs SET status = %s, updated_at = now() WHERE id = %s",
                    (status, run_id),
                )
            return stored

    def _insert(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run_id: UUID,
        seq: int,
        item: NewEvent,
    ) -> Event:
        row = conn.execute(
            """
            INSERT INTO events (run_id, seq, type, payload, idempotency_key)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING seq, type, payload, idempotency_key, created_at
            """,
            (run_id, seq, item.type.value, Jsonb(item.payload), item.idempotency_key),
        ).fetchone()
        if row is None:
            raise StoreError("insert did not return the event")
        return _event_from_row(row)


def _connect_with_retry(
    database_url: str, *, autocommit: bool = False
) -> psycopg.Connection[dict[str, Any]]:
    """Open the lock connection or a replacement query connection.

    The handshake retry is `db.connect`. This does not add a second loop.
    """

    return connect(database_url, autocommit=autocommit)


def _retryable_append(events: list[NewEvent]) -> bool:
    """True when a second insert of this batch cannot duplicate a committed row.

    The observation's idempotency key is unique per run. ToolCalled rides in
    the same transaction, so a retry that finds the key already stored rolls
    the whole batch back and surfaces IdempotencyConflict. The loop treats
    that as "already recorded".
    """

    return any(item.idempotency_key for item in events)


def _dead(conn: psycopg.Connection[dict[str, Any]]) -> bool:
    """True when this connection must not be used for another statement."""

    try:
        if conn.closed or conn.broken:
            return True
    except psycopg.OperationalError:
        return True
    try:
        status = conn.info.transaction_status
    except psycopg.OperationalError:
        return True
    return status == TransactionStatus.UNKNOWN


def _rollback_quietly(conn: psycopg.Connection[dict[str, Any]]) -> None:
    try:
        if not conn.closed:
            conn.rollback()
    except psycopg.OperationalError:
        return


def _unlock_quietly(conn: psycopg.Connection[dict[str, Any]], key: int) -> None:
    try:
        if conn.closed:
            return
        conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
    except psycopg.OperationalError:
        return


def _close_quietly(conn: psycopg.Connection[dict[str, Any]]) -> None:
    try:
        conn.close()
    except psycopg.OperationalError:
        return


def advisory_key(*parts: str) -> int:
    digest = hashlib.sha256("\0".join(parts).encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _event_from_row(row: dict[str, Any]) -> Event:
    payload = row["payload"]
    if not isinstance(payload, dict):
        raise StoreError("event payload was not a JSON object")
    created_at = row["created_at"]
    if created_at is not None and not isinstance(created_at, datetime):
        raise StoreError("event created_at was not a timestamp")
    return Event(
        seq=int(row["seq"]),
        type=EventType(str(row["type"])),
        payload=payload,
        idempotency_key=row["idempotency_key"],
        created_at=created_at,
    )
