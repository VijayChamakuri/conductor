"""Load the eval set.

Tasks live in `evaldata/tasks/<id>/` so an installed checkout can find them
without depending on the process cwd. `gold.json` is for the harness test
only. It is never copied into the run workspace.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Task:
    id: str
    prompt: str
    checker: dict[str, Any]
    max_steps: int
    directory: Path
    fixture_files: tuple[str, ...]
    fixture_server: dict[str, str] | None
    suite: str = "core"

    def fixture_path(self, name: str) -> Path:
        return self.directory / "files" / name


def tasks_root() -> Path:
    return Path(__file__).resolve().parents[1] / "evaldata" / "tasks"


def load_tasks(selected: list[str] | None = None, *, suite: str | None = "core") -> list[Task]:
    """Load tasks. `suite` defaults to `core`, the original 20.

    Other suites (`tau`, `triage`) are opt-in so the committed baseline gate
    keeps comparing the same 20 tasks. `suite="all"` is every directory.
    A future worker claims a job whose payload names `suite` and `task_id`;
    it does not import a Python task class from the orchestrator.
    """

    root = tasks_root()
    if not root.is_dir():
        raise FileNotFoundError(f"eval tasks not found at {root}")
    found: list[Task] = []
    for path in sorted(root.iterdir()):
        task_file = path / "task.json"
        if not task_file.is_file():
            continue
        raw = json.loads(task_file.read_text(encoding="utf-8"))
        task = _parse_task(path, raw)
        found.append(task)
    if suite is not None and suite != "all":
        found = [task for task in found if task.suite == suite]
    if not found:
        raise FileNotFoundError(f"no tasks in {root}")
    if selected:
        by_id = {task.id: task for task in found}
        missing = [task_id for task_id in selected if task_id not in by_id]
        if missing:
            raise KeyError(f"unknown task id(s): {', '.join(missing)}")
        return [by_id[task_id] for task_id in selected]
    return found


def load_gold(task: Task) -> list[dict[str, Any]]:
    path = task.directory / "gold.json"
    if not path.is_file():
        raise FileNotFoundError(f"{task.id} has no gold.json")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{task.id} gold.json must be a list")
    return raw


def _parse_task(directory: Path, raw: dict[str, Any]) -> Task:
    task_id = str(raw["id"])
    if task_id != directory.name:
        raise ValueError(f"{directory} id is {task_id!r}; the directory name must match")
    server = raw.get("fixture_server")
    if server is not None and not isinstance(server, dict):
        raise ValueError(f"{task_id} fixture_server must be an object")
    files = tuple(str(name) for name in raw.get("fixtures") or [])
    return Task(
        id=task_id,
        prompt=str(raw["prompt"]),
        checker=dict(raw["checker"]),
        max_steps=int(raw.get("max_steps") or 6),
        directory=directory,
        fixture_files=files,
        fixture_server={str(k): str(v) for k, v in server.items()} if server else None,
        suite=str(raw.get("suite") or "core"),
    )
