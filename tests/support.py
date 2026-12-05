"""Small test doubles shared by the loop tests."""

from __future__ import annotations

from threading import Lock

from conductor.messages import ToolSpec
from conductor.tools.base import ToolContext, ToolResult
from conductor.tools.executor import LocalExecutor, ToolExecutor


class CountingExecutor:
    def __init__(self, inner: ToolExecutor | None = None) -> None:
        self.inner = inner if inner is not None else LocalExecutor()
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._lock = Lock()

    def specs(self) -> tuple[ToolSpec, ...]:
        return self.inner.specs()

    def execute(self, name: str, arguments: dict[str, object], ctx: ToolContext) -> ToolResult:
        with self._lock:
            self.calls.append((name, dict(arguments)))
        return self.inner.execute(name, arguments, ctx)


class SlowExecutor:
    """Blocks inside `execute` until released, so a test can act mid-tool."""

    def __init__(self, inner: ToolExecutor | None = None) -> None:
        import threading

        self.inner = inner if inner is not None else LocalExecutor()
        self.entered = threading.Event()
        self.release = threading.Event()

    def specs(self) -> tuple[ToolSpec, ...]:
        return self.inner.specs()

    def execute(self, name: str, arguments: dict[str, object], ctx: ToolContext) -> ToolResult:
        self.entered.set()
        self.release.wait(timeout=30)
        return self.inner.execute(name, arguments, ctx)


def requeue_expired(database_url: str) -> list[tuple[int, str]]:
    """What the API's orchestrator does on each sweep, for Python-only tests.

    The orchestrator is TypeScript (api/src/orchestrator.ts) and its tests
    run against the same table. Python tests that need a requeue without
    starting Node use this mirror of its outcome.
    """

    from conductor.db import connect

    with connect(database_url) as conn:
        rows = conn.execute(
            """
            UPDATE run_jobs
            SET state = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                last_error = 'lease expired (owner ' || lease_owner || ', attempt '
                    || attempts || '/' || max_attempts || ')',
                lease_owner = NULL, lease_expires_at = NULL, updated_at = now()
            WHERE state = 'running' AND lease_expires_at < now()
            RETURNING id, state
            """
        ).fetchall()
        conn.commit()
    return [(int(row["id"]), str(row["state"])) for row in rows]


def expire_lease(database_url: str, job_id: int) -> None:
    from conductor.db import connect

    with connect(database_url) as conn:
        conn.execute(
            "UPDATE run_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (job_id,),
        )
        conn.commit()


def keys_from_dotenv(*names: str) -> dict[str, str]:
    """Values of `names` from the shell, or else from the repo-root .env.

    For live tests only. load_dotenv never overrides a set variable and does
    nothing without .env (CI has none). The environment is put back
    afterwards, so nothing else from .env leaks into the suite and the
    conftest fixture still strips keys for every other test. Never print the
    result.
    """

    import os
    from pathlib import Path

    from conductor.config import load_dotenv

    saved = dict(os.environ)
    try:
        load_dotenv(Path(__file__).resolve().parents[1] / ".env")
        return {name: os.environ.get(name, "").strip() for name in names}
    finally:
        os.environ.clear()
        os.environ.update(saved)
