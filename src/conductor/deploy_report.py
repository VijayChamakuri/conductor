"""`conductor deploy report`: what the M8b live window did (ADR 0018).

Reads the GitHub App deliveries, the triage and playground runs, and their
event logs from Postgres, plus an optional `conductor bench load` JSON from
the cloud node, and writes one JSON document:

- GitHub: issues received, deliveries by outcome, runs started, repros
  attempted and succeeded (from each triage run's structured report),
  comments posted (and stored in dry run).
- Playground: runs started.
- Runs (triage and playground together): total and per-run cost, and p50 /
  p95 latency from the run's first to its terminal event (finished runs).
- Load test: the given bench JSON's headline fields, copied, or null.

Every number is computed from the database or copied from the bench JSON.
Nothing is estimated.
"""

from __future__ import annotations

import json
import shlex
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from conductor.bench import git_sha, percentile
from conductor.store import Store

SCHEMA = "conductor.deploy.report/v1"

_DELIVERIES = """
SELECT delivery_id, event, action, outcome, run_id::text AS run_id, comment_state
FROM github_deliveries
WHERE received_at >= %(since)s AND received_at < %(until)s
"""

_RUNS = """
WITH deploy_runs AS (
    SELECT run_id, 'github' AS source FROM github_deliveries WHERE run_id IS NOT NULL
    UNION ALL
    SELECT run_id, 'playground' AS source FROM playground_runs
)
SELECT r.id::text AS run_id, d.source, r.status, r.created_at,
       (SELECT max(e.created_at) FROM events e
         WHERE e.run_id = r.id
           AND e.type IN ('RunCompleted', 'RunFailed', 'BudgetExceeded')) AS ended_at,
       (SELECT coalesce(sum((e.payload->'usage'->>'estimated_cost_usd')::numeric), 0)
          FROM events e WHERE e.run_id = r.id AND e.type = 'ModelResponded') AS cost_usd,
       (SELECT e.payload->>'answer' FROM events e
         WHERE e.run_id = r.id AND e.type = 'RunCompleted' LIMIT 1) AS answer
FROM deploy_runs d JOIN runs r ON r.id = d.run_id
WHERE r.created_at >= %(since)s AND r.created_at < %(until)s
ORDER BY r.created_at, r.id
"""


def _report_flags(answer: str | None) -> tuple[bool, bool]:
    if not answer:
        return False, False
    try:
        parsed = json.loads(answer)
    except json.JSONDecodeError:
        return False, False
    if not isinstance(parsed, dict):
        return False, False
    attempted = parsed.get("repro_attempted") is True
    return attempted, attempted and parsed.get("reproduced") is True


def _load_test(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    bench = json.loads(path.read_text(encoding="utf-8"))
    latency = bench.get("latency", {})
    return {
        "source": str(path),
        "command": bench.get("command"),
        "machine": bench.get("machine"),
        "runs": bench.get("runs"),
        "workers": bench.get("workers"),
        "completed": bench.get("completed"),
        "failed": bench.get("failed"),
        "lost_steps": bench.get("lost_steps"),
        "duplicated_steps": bench.get("duplicated_steps"),
        "throughput_runs_per_s": bench.get("throughput_runs_per_s"),
        "latency_p50_ms": latency.get("p50_ms"),
        "latency_p95_ms": latency.get("p95_ms"),
    }


def build_report(
    store: Store,
    *,
    since: datetime,
    until: datetime,
    load_json: Path | None = None,
    command: list[str] | None = None,
) -> dict[str, Any]:
    window = {"since": since, "until": until}
    with store._connection() as conn:
        deliveries = conn.execute(_DELIVERIES, window).fetchall()
        runs = conn.execute(_RUNS, window).fetchall()

    github_runs = [run for run in runs if run["source"] == "github"]
    flags = [_report_flags(run["answer"]) for run in github_runs]
    comment_states = Counter(row["comment_state"] for row in deliveries if row["comment_state"])
    costs = [Decimal(run["cost_usd"]) for run in runs]
    latencies = [
        (run["ended_at"] - run["created_at"]).total_seconds()
        for run in runs
        if run["ended_at"] is not None
    ]
    total = sum(costs, Decimal(0))
    return {
        "schema": SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "command": shlex.join(["conductor", *(command or [])]),
        "git_sha": git_sha(),
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "github": {
            "deliveries": len(deliveries),
            "issues_received": sum(
                1 for row in deliveries if row["event"] == "issues" and row["action"] == "opened"
            ),
            "outcomes": dict(sorted(Counter(row["outcome"] for row in deliveries).items())),
            "runs_started": len(github_runs),
            "repros_attempted": sum(1 for attempted, _ in flags if attempted),
            "repros_succeeded": sum(1 for _, reproduced in flags if reproduced),
            "comments_posted": comment_states.get("posted", 0),
            "comments_dry_run": comment_states.get("dry_run", 0),
            "comments_failed": comment_states.get("failed", 0),
        },
        "playground": {"runs_started": sum(1 for run in runs if run["source"] == "playground")},
        "runs": {
            "n": len(runs),
            "finished": len(latencies),
            "status": dict(sorted(Counter(run["status"] for run in runs).items())),
            "total_cost_usd": str(total),
            "mean_cost_per_run_usd": str(total / len(runs)) if runs else None,
            "latency_p50_s": round(percentile(latencies, 0.5), 3) if latencies else None,
            "latency_p95_s": round(percentile(latencies, 0.95), 3) if latencies else None,
            "per_run": [
                {
                    "run_id": run["run_id"],
                    "source": run["source"],
                    "status": run["status"],
                    "cost_usd": str(cost),
                    "latency_s": (
                        round((run["ended_at"] - run["created_at"]).total_seconds(), 3)
                        if run["ended_at"] is not None
                        else None
                    ),
                }
                for run, cost in zip(runs, costs, strict=True)
            ],
        },
        "load_test": _load_test(load_json),
    }
