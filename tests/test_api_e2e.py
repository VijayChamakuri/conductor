"""End to end through the real API: CLI -> API -> Postgres queue -> workers.

Skipped unless an API answers at CONDUCTOR_API_URL (default
http://127.0.0.1:8787). The CI api job starts one; locally use
`docker compose --profile api up -d --wait` or `cd api && npm run dev`.
No other worker may be running against the database while these run.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from uuid import UUID

import pytest
from typer.testing import CliRunner

from conductor import cli, runqueue
from conductor.api_client import ApiClient, ApiError, api_url
from conductor.chaos import run_worker_chaos
from conductor.config import Settings
from conductor.events import EventType
from conductor.replay import verify_log
from conductor.store import Store


def _api_up() -> bool:
    client = ApiClient(api_url(), timeout=2)
    try:
        client.health()
        return True
    except ApiError:
        return False
    finally:
        client.close()


# CI sets CONDUCTOR_E2E_REQUIRED=1 so a missing API fails instead of skipping.
pytestmark = pytest.mark.skipif(
    not os.environ.get("CONDUCTOR_E2E_REQUIRED") and not _api_up(),
    reason=f"no Conductor API at {api_url()}",
)
runner = CliRunner()


@pytest.fixture
def workers(store: Store) -> Iterator[list[subprocess.Popen[bytes]]]:
    del store
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "conductor",
                "worker",
                "--id",
                f"e2e-{index}",
                "--concurrency",
                "2",
                "--poll-seconds",
                "0.1",
            ],
            env=os.environ.copy(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for index in (1, 2)
    ]
    yield procs
    for proc in procs:
        proc.send_signal(signal.SIGTERM)
    codes = [proc.wait(timeout=20) for proc in procs]
    assert codes == [0, 0], "workers must exit 0 on SIGTERM"


def test_a_cli_run_goes_through_the_api_and_a_worker_finishes_it(
    store: Store, settings: Settings, workers: list[subprocess.Popen[bytes]]
) -> None:
    del workers
    result = runner.invoke(
        cli.app,
        ["run", "Create hello.txt", "--provider", "fake", "--model", "fake-model", "--wait", "60"],
    )
    assert result.exit_code == 0, result.output
    assert "status: completed" in result.stdout
    run_id = UUID(
        next(line for line in result.stdout.splitlines() if line.startswith("run_id: "))[8:]
    )
    jobs = runqueue.jobs_for_run(store, run_id)
    assert [(job["state"], job["attempts"]) for job in jobs] == [("succeeded", 1)]
    events = store.load_events(run_id)
    assert verify_log(events) == []
    assert sum(1 for event in events if event.type is EventType.OBSERVATION) == 1
    written = settings.workspace_root.resolve() / str(run_id) / "hello.txt"
    assert written.read_text(encoding="utf-8") == "hello from conductor\n"

    shown = runner.invoke(cli.app, ["show", str(run_id)])
    assert shown.exit_code == 0, shown.output
    assert "job: " in shown.stdout and "succeeded" in shown.stdout


def test_a_killed_worker_is_replaced_through_the_api(store: Store, settings: Settings) -> None:
    del settings
    lines = run_worker_chaos(
        n=4,
        seed=1,
        cover=True,
        database_url=store.database_url,
        api=api_url(),
        results_dir=None,
    )
    assert [line.split()[2] for line in lines] == [
        "model",
        "model-responded",
        "tool",
        "observation",
    ]


def test_mcp_server_drives_a_real_run_through_the_api(
    store: Store, workers: list[subprocess.Popen[bytes]]
) -> None:
    import json
    import time

    from conductor.mcp.stdio import McpStdioClient

    del store, workers
    client = McpStdioClient([sys.executable, "-m", "conductor", "mcp", "serve"])
    try:
        started = json.loads(client.call("start_run", {"task": "Create hello.txt"}).output)
        status = "running"
        for _ in range(200):
            detail = json.loads(client.call("get_run", {"run_id": started["run_id"]}).output)
            status = detail["status"]
            # RunCompleted is appended before the worker records the job's
            # outcome in its own transaction; wait for both.
            if status != "running" and detail["job_state"] not in {"queued", "running"}:
                break
            time.sleep(0.1)
    finally:
        client.close()
    assert status == "completed"
    assert detail["job_state"] == "succeeded"
    assert detail["answer"] == "Wrote hello.txt in the workspace."
