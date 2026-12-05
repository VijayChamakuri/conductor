"""Eval jobs as JSON rows.

A later TypeScript process inserts `conductor.eval.job/v1` payloads. This
process claims them with `FOR UPDATE SKIP LOCKED` and runs one task. There
is no HTTP server and no long-running worker here.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from conductor.store import Store

JOB_SCHEMA = "conductor.eval.job/v1"

CLAIM_SQL = """
UPDATE eval_jobs
SET status = 'claimed', claimed_at = now()
WHERE id = (
    SELECT id FROM eval_jobs
    WHERE status = 'queued'
    ORDER BY id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
RETURNING id, batch_id, task_id, payload
"""


def make_job(
    *,
    task_id: str,
    suite: str,
    attempt: int = 0,
    provider: str = "fake",
    model: str = "fake-model",
    sandbox: str = "local",
) -> dict[str, Any]:
    return {
        "schema": JOB_SCHEMA,
        "task_id": task_id,
        "suite": suite,
        "attempt": attempt,
        "provider": provider,
        "model": model,
        "sandbox": sandbox,
    }


def enqueue(store: Store, batch_id: UUID, jobs: list[dict[str, Any]]) -> None:
    if not jobs:
        return
    with store._connection() as conn:
        for job in jobs:
            if job.get("schema") != JOB_SCHEMA:
                raise ValueError(f"job schema must be {JOB_SCHEMA}")
            conn.execute(
                """
                INSERT INTO eval_jobs (batch_id, task_id, payload)
                VALUES (%s, %s, %s)
                """,
                (batch_id, str(job["task_id"]), Jsonb(job)),
            )


def claim_job(store: Store) -> dict[str, Any] | None:
    with store._connection() as conn:
        row = conn.execute(CLAIM_SQL).fetchone()
    return dict(row) if row else None


def finish_job(store: Store, job_id: int, result: dict[str, Any], *, ok: bool) -> None:
    status = "done" if ok else "failed"
    with store._connection() as conn:
        conn.execute(
            """
            UPDATE eval_jobs
            SET status = %s, result = %s, finished_at = now()
            WHERE id = %s
            """,
            (status, Jsonb(result), job_id),
        )
