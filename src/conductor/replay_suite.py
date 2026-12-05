"""Replay determinism: record fake-provider runs, then rebuild each from the log.

For every recorded run the suite hashes the state the live loop returned,
then reloads the events through a separate store and checks that these all
produce the same hash:

- `fold` of the whole log (the split fold production uses),
- `replay`, a plain left fold,
- `fold_onto(fold(prefix), rest)` for every split point.

It also requires `verify_log` to find no problems. A run counts as identical
only when every check agrees. The tasks are the core eval tasks that need no
fixture server, driven by their gold scripts, so nothing is paid for.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from conductor.config import Settings
from conductor.eval.runner import _copy_fixtures
from conductor.eval.scripted import scripted_provider
from conductor.eval.tasks import Task, load_tasks
from conductor.fold import RunState, fold, fold_onto, replay
from conductor.loop import continue_run, prepare_run
from conductor.replay import verify_log
from conductor.store import Store
from conductor.tools.executor import LocalExecutor

SCHEMA = "conductor.replay_determinism/v1"


def state_hash(state: RunState) -> str:
    body = json.dumps(asdict(state), sort_keys=True, separators=(",", ":"), default=_default)
    return hashlib.sha256(body.encode()).hexdigest()


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"cannot hash {type(value).__name__}")


def replay_tasks() -> list[Task]:
    return [task for task in load_tasks(None, suite="core") if task.fixture_server is None]


def check_run(store: Store, run_id: UUID, live: RunState) -> dict[str, Any]:
    events = store.load_events(run_id)
    expected = state_hash(live)
    hashes = {
        "fold": state_hash(fold(events)),
        "replay": state_hash(replay(events)),
    }
    split_mismatches = [
        k
        for k in range(len(events) + 1)
        if state_hash(fold_onto(fold(events[:k]), events[k:])) != expected
    ]
    problems = verify_log(events)
    identical = (
        all(value == expected for value in hashes.values())
        and not split_mismatches
        and not problems
    )
    return {
        "run_id": str(run_id),
        "events": len(events),
        "state_hash": expected,
        "identical": identical,
        "split_mismatches": split_mismatches,
        "problems": problems,
    }


def run_replay_suite(
    store: Store,
    settings: Settings,
    *,
    n: int,
    results_dir: Path | None,
) -> dict[str, Any]:
    if n < 1:
        raise ValueError("n must be >= 1")
    tasks = replay_tasks()
    rows: list[dict[str, Any]] = []
    for index in range(n):
        task = tasks[index % len(tasks)]
        salted = replace(
            settings,
            provider="fake",
            model="fake-model",
            sandbox="local",
            cache_salt=f"replay-suite:{task.id}:{index}",
            max_steps=task.max_steps,
        )
        run_id = prepare_run(store=store, task=task.prompt, settings=salted)
        _copy_fixtures(task, salted.workspace_root / str(run_id))
        live = continue_run(
            run_id,
            store=store,
            provider=scripted_provider(task),
            executor=LocalExecutor(),
        )
        # A second Store has its own connection: the check reads what was
        # committed, not anything cached on the recording connection.
        row = check_run(Store(store.database_url), run_id, live)
        row["task_id"] = task.id
        row["status"] = live.status
        rows.append(row)
    identical = sum(1 for row in rows if row["identical"])
    summary: dict[str, Any] = {
        "schema": SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "n": n,
        "identical": identical,
        "runs": rows,
    }
    if results_dir is not None:
        results_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        path = results_dir / f"replay-determinism-{stamp}.json"
        path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        summary["json_path"] = str(path)
    return summary
