"""Postgres store for runs, the append-only event log, and the response cache.

Appends take a row lock on the run, then allocate `max(seq) + 1`. The unique
constraint is the backstop if two connections race. The session advisory lock
in `run_lock` is what keeps two `resume` processes from both deciding the
next step. It is session-level on purpose: a killed process drops its
connection, Postgres releases the lock, and the next resume can proceed.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from conductor.db import apply_migrations, connect
from conductor.events import Event, EventType


class StoreError(Exception):
    pass


class RunNotFound(StoreError):
    pass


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


class Store:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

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
        with self._connection() as conn:
            return conn.execute(
                """
                SELECT id, task, status, workspace_dir, config, created_at, updated_at
                FROM runs
                WHERE id = %s
                """,
                (run_id,),
            ).fetchone()

    def append(self, run_id: UUID, event: NewEvent) -> Event:
        stored = self.append_many(run_id, [event])
        return stored[0]

    def append_many(self, run_id: UUID, events: list[NewEvent]) -> list[Event]:
        if not events:
            return []
        # A concurrent append can take the same seq between our read and our
        # insert. The unique constraint fails the transaction; retry against
        # the newly committed max. The idempotency key is not retried away:
        # a conflict there means the observation is already durable.
        last_error: Exception | None = None
        for _attempt in range(3):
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
        raise StoreError("could not allocate an event sequence") from last_error

    def load_events(self, run_id: UUID) -> list[Event]:
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT seq, type, payload, idempotency_key, created_at
                FROM events
                WHERE run_id = %s
                ORDER BY seq
                """,
                (run_id,),
            ).fetchall()
        return [_event_from_row(row) for row in rows]

    def find_observation(self, run_id: UUID, idempotency_key: str) -> Event | None:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT seq, type, payload, idempotency_key, created_at
                FROM events
                WHERE run_id = %s AND idempotency_key = %s
                """,
                (run_id, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        return _event_from_row(row)

    def cache_get(self, cache_key: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT response FROM llm_cache WHERE cache_key = %s",
                (cache_key,),
            ).fetchone()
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
        """Block other resumers of this run until the block exits or we die."""

        key = advisory_key(str(run_id), "run")
        conn = connect(self.database_url, autocommit=True)
        conn.execute("SELECT pg_advisory_lock(%s)", (key,))
        try:
            yield
        finally:
            try:
                conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
            finally:
                conn.close()

    def reset_for_tests(self) -> None:
        """Empty the tables. Tests only.

        The append-only triggers would refuse a truncate, which is what we
        want in production. Tests disable them for the duration of the
        cleanup and turn them back on before returning.
        """

        with self._connection() as conn:
            conn.execute("ALTER TABLE events DISABLE TRIGGER USER")
            try:
                conn.execute("TRUNCATE events, llm_cache, runs RESTART IDENTITY CASCADE")
            finally:
                conn.execute("ALTER TABLE events ENABLE TRIGGER USER")

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        conn = connect(self.database_url)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _append_once(self, run_id: UUID, events: list[NewEvent]) -> list[Event]:
        with self._connection() as conn:
            locked = conn.execute(
                "SELECT id FROM runs WHERE id = %s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if locked is None:
                raise RunNotFound(str(run_id))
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
