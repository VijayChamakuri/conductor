"""`conductor deploy report` on fake data (ADR 0018). No deploy JSON is committed."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from typer.testing import CliRunner

from conductor import cli
from conductor.config import Settings
from conductor.deploy_report import build_report
from conductor.events import EventType
from conductor.loop import prepare_run
from conductor.store import NewEvent, Store

REPORT = {
    "summary": "s",
    "repro_attempted": True,
    "reproduced": True,
    "repro_command": "c",
    "details": "d",
}


def _run(store: Store, settings: Settings, cost: str, final: NewEvent | None) -> UUID:
    run_id = prepare_run(store=store, task="t", settings=settings)
    events = [
        NewEvent(
            type=EventType.MODEL_RESPONDED,
            payload={"step": 1, "usage": {"estimated_cost_usd": cost}},
        )
    ]
    if final is not None:
        events.append(final)
    store.append_many(run_id, events)
    return run_id


def _delivery(
    store: Store, delivery: str, event: str, action: str, outcome: str, **row: object
) -> None:
    with store._connection() as conn:
        conn.execute(
            "INSERT INTO github_deliveries (delivery_id, event, action, repo, outcome, run_id, "
            "comment_state) VALUES (%s, %s, %s, 'o/r', %s, %s, %s)",
            (delivery, event, action, outcome, row.get("run_id"), row.get("comment_state")),
        )


def _fake_window(store: Store, settings: Settings) -> list[UUID]:
    completed = NewEvent(type=EventType.RUN_COMPLETED, payload={"answer": json.dumps(REPORT)})
    not_reproduced = NewEvent(
        type=EventType.RUN_COMPLETED,
        payload={"answer": json.dumps({**REPORT, "reproduced": False})},
    )
    failed = NewEvent(type=EventType.RUN_FAILED, payload={"error": "x", "error_type": "y"})
    runs = [
        _run(store, settings, "0.010", completed),
        _run(store, settings, "0.020", not_reproduced),
        _run(store, settings, "0.030", failed),
        _run(store, settings, "0.040", None),  # still running: no latency
    ]
    _delivery(store, "d1", "issues", "opened", "accepted", run_id=runs[0], comment_state="posted")
    _delivery(
        store, "d2", "issue_comment", "created", "accepted", run_id=runs[1], comment_state="dry_run"
    )
    _delivery(store, "d3", "issues", "opened", "ignored:bot")
    _delivery(store, "d4", "issues", "opened", "accepted", run_id=runs[2], comment_state="posted")
    with store._connection() as conn:
        conn.execute(
            "INSERT INTO playground_runs (run_id, user_id) VALUES (%s, 'invite:x')", (runs[3],)
        )
    return runs


def test_report_counts_from_fake_data(store: Store, settings: Settings, tmp_path: Path) -> None:
    runs = _fake_window(store, settings)
    load = tmp_path / "load.json"
    load.write_text(
        json.dumps(
            {
                "command": "conductor bench load --runs 10 --workers 2",
                "machine": {"cpu_model": "FAKE"},
                "runs": 10,
                "workers": 2,
                "completed": 10,
                "failed": 0,
                "lost_steps": 0,
                "duplicated_steps": 0,
                "throughput_runs_per_s": 1.5,
                "latency": {"p50_ms": 100.0, "p95_ms": 200.0},
            }
        )
    )
    now = datetime.now(UTC)
    report = build_report(
        store, since=now - timedelta(hours=1), until=now + timedelta(hours=1), load_json=load
    )
    assert report["github"] == {
        "deliveries": 4,
        "issues_received": 3,
        "outcomes": {"accepted": 3, "ignored:bot": 1},
        "runs_started": 3,
        "repros_attempted": 2,
        "repros_succeeded": 1,
        "comments_posted": 2,
        "comments_dry_run": 1,
        "comments_failed": 0,
    }
    assert report["playground"] == {"runs_started": 1}
    totals = report["runs"]
    assert totals["n"] == 4 and totals["finished"] == 3
    assert Decimal(totals["total_cost_usd"]) == Decimal("0.100")
    assert Decimal(totals["mean_cost_per_run_usd"]) == Decimal("0.025")
    assert [row["run_id"] for row in totals["per_run"]] == [str(run) for run in runs]
    assert totals["per_run"][3]["latency_s"] is None
    assert totals["latency_p50_s"] is not None and totals["latency_p95_s"] is not None
    assert totals["latency_p50_s"] <= totals["latency_p95_s"]
    assert report["load_test"]["throughput_runs_per_s"] == 1.5
    assert report["load_test"]["latency_p95_ms"] == 200.0


def test_window_excludes_other_times_and_empty_is_null(store: Store, settings: Settings) -> None:
    _fake_window(store, settings)
    past = datetime(2000, 1, 1, tzinfo=UTC)
    report = build_report(store, since=past, until=past + timedelta(days=1))
    assert report["github"]["deliveries"] == 0
    assert report["runs"]["n"] == 0
    assert report["runs"]["latency_p50_s"] is None
    assert report["runs"]["mean_cost_per_run_usd"] is None
    assert report["load_test"] is None


def test_cli_writes_the_json(store: Store, settings: Settings, tmp_path: Path) -> None:
    _fake_window(store, settings)
    output = tmp_path / "report.json"
    result = CliRunner().invoke(cli.app, ["deploy", "report", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert "issues 3, runs 4, repros 1/2, comments posted 2" in result.output
    assert json.loads(output.read_text())["schema"] == "conductor.deploy.report/v1"
