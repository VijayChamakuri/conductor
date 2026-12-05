"""The run queue, from the worker's side.

`run_jobs` rows are inserted by the TypeScript API with the run itself. A
worker claims one with a single `UPDATE ... FOR UPDATE SKIP LOCKED`
statement: two workers never get the same row, and a row locked by one claim
is skipped by the other instead of waited on. The claim sets the lease and
counts the attempt in the same statement.

Every write after the claim is guarded by `lease_owner` and `state =
'running'`. A worker that lost its lease (the orchestrator requeued the job,
or the API canceled it) changes nothing and is told so by a False return.

Requeueing an expired lease is the orchestrator's job (api/src/orchestrator.ts).
The transitions here are the worker's half of the same state machine
(api/src/machine.ts).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from conductor.store import Store

CLAIM_SQL = """
UPDATE run_jobs AS j
SET state = 'running',
    lease_owner = %(owner)s,
    lease_expires_at = now() + make_interval(secs => %(lease)s),
    attempts = j.attempts + 1,
    not_before = NULL,
    updated_at = now()
WHERE j.id = (
    SELECT id FROM run_jobs
    WHERE state = 'queued' AND kind = %(kind)s AND attempts < max_attempts
      AND (not_before IS NULL OR not_before <= COALESCE(%(ready_at)s, now()))
      AND (%(run_id)s::uuid IS NULL OR run_id = %(run_id)s::uuid)
    ORDER BY created_at, id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
RETURNING j.id, j.run_id, j.attempts, j.max_attempts, j.lease_expires_at, j.traceparent
"""


@dataclass(frozen=True)
class Claim:
    job_id: int
    run_id: UUID
    attempts: int
    max_attempts: int
    lease_expires_at: datetime
    traceparent: str | None = None


def enqueue_run(store: Store, run_id: UUID, *, max_attempts: int = 3, kind: str = "run") -> int:
    """Queue a run that already exists. The API does this; tests use it directly."""

    with store._connection() as conn:
        row = conn.execute(
            "INSERT INTO run_jobs (run_id, max_attempts, kind) VALUES (%s, %s, %s) RETURNING id",
            (run_id, max_attempts, kind),
        ).fetchone()
    if row is None:
        raise RuntimeError("insert into run_jobs returned no row")
    return int(row["id"])


def claim(
    store: Store,
    owner: str,
    lease_seconds: float,
    *,
    kind: str = "run",
    run_id: UUID | None = None,
    ready_at: datetime | None = None,
) -> Claim | None:
    with store._connection() as conn:
        row = conn.execute(
            CLAIM_SQL,
            {
                "owner": owner,
                "lease": lease_seconds,
                "kind": kind,
                "run_id": run_id,
                "ready_at": ready_at,
            },
        ).fetchone()
    if row is None:
        return None
    return Claim(
        job_id=int(row["id"]),
        run_id=row["run_id"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        lease_expires_at=row["lease_expires_at"],
        traceparent=row["traceparent"],
    )


def heartbeat(store: Store, job_id: int, owner: str, lease_seconds: float) -> bool:
    """Extend the lease. False means this worker no longer owns the job."""

    return _guarded(
        store,
        """
        UPDATE run_jobs
        SET lease_expires_at = now() + make_interval(secs => %(lease)s), updated_at = now()
        WHERE id = %(id)s AND lease_owner = %(owner)s AND state = 'running'
        RETURNING id
        """,
        {"id": job_id, "owner": owner, "lease": lease_seconds},
    )


def succeed(store: Store, job_id: int, owner: str) -> bool:
    return _guarded(
        store,
        """
        UPDATE run_jobs
        SET state = 'succeeded', lease_owner = NULL, lease_expires_at = NULL,
            last_error = NULL, updated_at = now()
        WHERE id = %(id)s AND lease_owner = %(owner)s AND state = 'running'
        RETURNING id
        """,
        {"id": job_id, "owner": owner},
    )


def fail(store: Store, job_id: int, owner: str, error: str) -> bool:
    """The run ended and did not complete. Not retried: the log is terminal."""

    return _guarded(
        store,
        """
        UPDATE run_jobs
        SET state = 'failed', lease_owner = NULL, lease_expires_at = NULL,
            last_error = %(error)s, updated_at = now()
        WHERE id = %(id)s AND lease_owner = %(owner)s AND state = 'running'
        RETURNING id
        """,
        {"id": job_id, "owner": owner, "error": error},
    )


def retry_or_fail(store: Store, job_id: int, owner: str, error: str) -> str | None:
    """The worker raised. Requeue while attempts remain, else fail.

    Returns the new state, or None when this worker had already lost the job.
    """

    with store._connection() as conn:
        row = conn.execute(
            """
            UPDATE run_jobs
            SET state = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                lease_owner = NULL, lease_expires_at = NULL,
                last_error = %(error)s, updated_at = now()
            WHERE id = %(id)s AND lease_owner = %(owner)s AND state = 'running'
            RETURNING state
            """,
            {"id": job_id, "owner": owner, "error": error},
        ).fetchone()
    return None if row is None else str(row["state"])


def release(store: Store, job_id: int, owner: str) -> bool:
    """Hand the job back on a clean shutdown. The attempt is refunded.

    A release is not a failure. Without the refund, a job whose worker was
    restarted three times would reach `max_attempts` while queued and could
    never be claimed again.
    """

    return _guarded(
        store,
        """
        UPDATE run_jobs
        SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL,
            attempts = attempts - 1, updated_at = now()
        WHERE id = %(id)s AND lease_owner = %(owner)s AND state = 'running'
        RETURNING id
        """,
        {"id": job_id, "owner": owner},
    )


def defer(store: Store, job_id: int, owner: str, resume_at: datetime) -> bool:
    """Release a job until quota reset without burning a crash-recovery attempt."""
    return _guarded(
        store,
        """
        UPDATE run_jobs
        SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL,
            attempts = attempts - 1, not_before = %(resume_at)s, updated_at = now()
        WHERE id = %(id)s AND lease_owner = %(owner)s AND state = 'running'
        RETURNING id
        """,
        {"id": job_id, "owner": owner, "resume_at": resume_at},
    )


def recover_eval(store: Store, run_id: UUID) -> None:
    """Recover an expired benchmark job when the API process is absent."""
    with store._connection() as conn:
        conn.execute(
            """
            UPDATE run_jobs
            SET state = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                lease_owner = NULL, lease_expires_at = NULL, last_error = 'benchmark lease expired',
                updated_at = now()
            WHERE run_id = %s AND kind = 'eval' AND state = 'running' AND lease_expires_at < now()
            """,
            (run_id,),
        )


def get_job(store: Store, job_id: int) -> dict[str, Any] | None:
    with store._connection() as conn:
        row = conn.execute(
            """
            SELECT id, run_id, kind, state, attempts, max_attempts, lease_owner,
                   lease_expires_at, last_error, created_at, updated_at, not_before
            FROM run_jobs WHERE id = %s
            """,
            (job_id,),
        ).fetchone()
    return dict(row) if row else None


def jobs_for_run(store: Store, run_id: UUID) -> list[dict[str, Any]]:
    with store._connection() as conn:
        rows = conn.execute(
            """
            SELECT id, run_id, kind, state, attempts, max_attempts, lease_owner,
                   lease_expires_at, last_error, created_at, updated_at, not_before
            FROM run_jobs WHERE run_id = %s ORDER BY id
            """,
            (run_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _guarded(store: Store, sql: str, params: dict[str, Any]) -> bool:
    with store._connection() as conn:
        row = conn.execute(sql, params).fetchone()
    return row is not None
