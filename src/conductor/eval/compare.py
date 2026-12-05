"""Compare an eval result with a committed baseline.

The regression gate fails in three cases:

- A task that previously had successes now has fewer (or is missing).
- The solved-task count drops.
- A billed-dollar or model-token ceiling recorded on the baseline is exceeded.

A task that newly passes is not a failure. Wall time is not compared. It
moves around between machines, and a slower pass is not a wrong pass.

`conductor eval baseline` writes the slim file CI commits. `conductor eval
compare` accepts that file or a full eval result on either side, so two
result files can be diffed before anyone updates the baseline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from conductor.eval.bootstrap import Interval, paired_bootstrap
from conductor.eval.report import format_usd, load_result

SCHEMA = "conductor.eval.baseline/v1"


@dataclass(frozen=True)
class TaskSnapshot:
    id: str
    successes: int
    attempts: int


@dataclass(frozen=True)
class TaskDiff:
    task_id: str
    baseline_successes: int | None
    baseline_attempts: int | None
    current_successes: int | None
    current_attempts: int | None
    # ok, regression, missing, improved, new, dropped
    verdict: str


@dataclass(frozen=True)
class CeilingDiff:
    name: str
    limit: str
    current: str
    exceeded: bool


@dataclass(frozen=True)
class CompareReport:
    baseline_name: str
    current_name: str
    baseline_solved: int
    current_solved: int
    tasks: tuple[TaskDiff, ...]
    ceilings: tuple[CeilingDiff, ...]
    notes: tuple[str, ...]
    significance: bool = False
    pass_mean_diff: float | None = None
    pass_ci_low: float | None = None
    pass_ci_high: float | None = None
    cost_mean_diff: float | None = None
    cost_ci_low: float | None = None
    cost_ci_high: float | None = None

    @property
    def ok(self) -> bool:
        if any(item.exceeded for item in self.ceilings):
            return False
        if self.significance:
            if self.pass_ci_high is not None and self.pass_ci_high < 0:
                return False
            return not (self.cost_ci_low is not None and self.cost_ci_low > 0)
        if self.current_solved < self.baseline_solved:
            return False
        return not any(task.verdict in {"regression", "missing"} for task in self.tasks)

    def render(self) -> str:
        lines = [
            "# Eval compare",
            "",
            f"Baseline: `{self.baseline_name}`",
            f"Current: `{self.current_name}`",
            "",
            _solved_line(self.baseline_solved, self.current_solved),
            "",
            "| task | baseline | current | verdict |",
            "| --- | --- | --- | --- |",
        ]
        for task in self.tasks:
            base = _pair(task.baseline_successes, task.baseline_attempts)
            current = _pair(task.current_successes, task.current_attempts)
            lines.append(f"| {task.task_id} | {base} | {current} | {task.verdict} |")
        lines.extend(["", "| ceiling | limit | current | verdict |", "| --- | ---: | ---: | --- |"])
        if not self.ceilings:
            lines.append("| (none) |  |  |  |")
        for item in self.ceilings:
            verdict = "regression" if item.exceeded else "ok"
            lines.append(f"| {item.name} | {item.limit} | {item.current} | {verdict} |")
        lines.extend(["", _ci_line(self)])
        if self.notes:
            lines.extend(["", "Notes", ""])
            lines.extend(f"- {note}" for note in self.notes)
        lines.extend(["", f"result: {'pass' if self.ok else 'fail'}", ""])
        return "\n".join(lines)


def compare_files(baseline: Path, current: Path, *, significance: bool = False) -> CompareReport:
    return compare_payloads(
        load_result(baseline),
        load_result(current),
        baseline_name=str(baseline),
        current_name=str(current),
        significance=significance,
    )


def compare_payloads(
    baseline: dict[str, Any],
    current: dict[str, Any],
    *,
    baseline_name: str = "baseline",
    current_name: str = "current",
    significance: bool = False,
) -> CompareReport:
    base_tasks = _tasks(baseline)
    current_tasks = _tasks(current)
    base_solved = _solved(baseline, base_tasks)
    current_solved = _solved(current, current_tasks)
    ceilings = _ceilings(baseline)
    current_billed = _money(current, "billed")
    current_tokens = _tokens(current)
    diffs = _diff_tasks(base_tasks, current_tasks)
    ceiling_diffs = _diff_ceilings(ceilings, current_billed, current_tokens)
    notes = _notes(baseline, current, base_solved, current_solved)
    pass_ci, cost_ci = _intervals(base_tasks, current_tasks, baseline, current)
    return CompareReport(
        baseline_name=baseline_name,
        current_name=current_name,
        baseline_solved=base_solved,
        current_solved=current_solved,
        tasks=tuple(diffs),
        ceilings=tuple(ceiling_diffs),
        notes=tuple(notes),
        significance=significance,
        pass_mean_diff=None if pass_ci is None else pass_ci.mean,
        pass_ci_low=None if pass_ci is None else pass_ci.low,
        pass_ci_high=None if pass_ci is None else pass_ci.high,
        cost_mean_diff=None if cost_ci is None else cost_ci.mean,
        cost_ci_low=None if cost_ci is None else cost_ci.low,
        cost_ci_high=None if cost_ci is None else cost_ci.high,
    )


def _intervals(
    base_tasks: list[TaskSnapshot],
    current_tasks: list[TaskSnapshot],
    baseline: dict[str, Any],
    current: dict[str, Any],
) -> tuple[Interval | None, Interval | None]:
    base_by = {task.id: task for task in base_tasks}
    current_by = {task.id: task for task in current_tasks}
    paired = [
        task_id
        for task_id, task in base_by.items()
        if task_id in current_by and task.attempts and current_by[task_id].attempts
    ]
    if not paired:
        return None, None
    pass_ci = paired_bootstrap(
        [base_by[task_id].successes / base_by[task_id].attempts for task_id in paired],
        [current_by[task_id].successes / current_by[task_id].attempts for task_id in paired],
    )
    base_cost = _task_costs(baseline)
    current_cost = _task_costs(current)
    cost_ids = [task_id for task_id in paired if task_id in base_cost and task_id in current_cost]
    cost_ci = None
    if cost_ids:
        cost_ci = paired_bootstrap(
            [base_cost[task_id] for task_id in cost_ids],
            [current_cost[task_id] for task_id in cost_ids],
        )
    return pass_ci, cost_ci


def _task_costs(payload: dict[str, Any]) -> dict[str, float]:
    raw = payload.get("tasks")
    if not isinstance(raw, list):
        return {}
    costs: dict[str, float] = {}
    for item in raw:
        if not isinstance(item, dict) or "model_cost_usd" not in item:
            continue
        try:
            costs[str(item["id"])] = float(item["model_cost_usd"])
        except (TypeError, ValueError):
            continue
    return costs


def _ci_line(report: CompareReport) -> str:
    if report.pass_ci_low is None or report.pass_ci_high is None or report.pass_mean_diff is None:
        return "Paired bootstrap 95% CI: n/a"
    text = (
        f"Paired bootstrap 95% CI pass@1 diff {report.pass_mean_diff:.4f} "
        f"[{report.pass_ci_low:.4f}, {report.pass_ci_high:.4f}]"
    )
    has_cost = (
        report.cost_ci_low is not None
        and report.cost_ci_high is not None
        and report.cost_mean_diff is not None
    )
    if has_cost:
        text += (
            f"; cost diff {report.cost_mean_diff:.8f} "
            f"[{report.cost_ci_low:.8f}, {report.cost_ci_high:.8f}]"
        )
    if report.significance:
        text += "; significance mode"
    return text


def baseline_from_result(result: dict[str, Any]) -> dict[str, Any]:
    """Slim, stable document. Wall time and run ids are left out on purpose."""

    tasks = _tasks(result)
    billed = _money(result, "billed")
    tokens = _tokens(result)
    if billed is None or tokens is None:
        raise ValueError("eval result is missing billed cost or model tokens")
    return {
        "schema": SCHEMA,
        "provider": result.get("provider"),
        "model": result.get("model"),
        "sandbox": result.get("sandbox"),
        "k": result.get("k"),
        "solved": _solved(result, tasks),
        "tasks": [
            {"id": task.id, "successes": task.successes, "attempts": task.attempts}
            for task in tasks
        ],
        "ceilings": {
            "billed_cost_usd": format_usd(billed),
            "model_tokens": tokens,
        },
        "notes": (
            "Fake-provider regression gate. Each task replays its gold.json "
            "through the real loop and sandbox. This is not a model score. "
            "Wall time is omitted because it is not stable across machines. "
            "Update this file only when a pass/fail change or a higher ceiling "
            "is intentional: conductor eval baseline RESULT --output evals/baseline.json"
        ),
    }


def write_baseline(result_path: Path, output_path: Path) -> dict[str, Any]:
    document = baseline_from_result(load_result(result_path))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return document


def _tasks(payload: dict[str, Any]) -> list[TaskSnapshot]:
    raw = payload.get("tasks")
    if not isinstance(raw, list):
        raise ValueError("eval file is missing a tasks list")
    seen: set[str] = set()
    tasks: list[TaskSnapshot] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("each task must be an object")
        task_id = str(item.get("id") or "")
        if not task_id:
            raise ValueError("a task is missing id")
        if task_id in seen:
            raise ValueError(f"duplicate task id {task_id}")
        seen.add(task_id)
        successes = _required_int(item, "successes", task_id)
        attempts = _attempts(item, task_id)
        if attempts < 0 or successes < 0 or successes > attempts:
            raise ValueError(
                f"{task_id} has successes {successes} and attempts {attempts}, "
                "which cannot be a real run"
            )
        tasks.append(TaskSnapshot(id=task_id, successes=successes, attempts=attempts))
    return tasks


def _attempts(item: dict[str, Any], task_id: str) -> int:
    # A full result stores the count on attempts_recorded and the detail list
    # on attempts. A baseline stores the count on attempts. Reading the list
    # length by accident would make every task look like it had one attempt
    # object and hide a real drop.
    if "attempts_recorded" in item:
        return _required_int(item, "attempts_recorded", task_id)
    raw = item.get("attempts")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{task_id} is missing an attempt count")
    return raw


def _required_int(item: dict[str, Any], key: str, task_id: str) -> int:
    raw = item.get(key)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{task_id} is missing integer {key}")
    return raw


def _solved(payload: dict[str, Any], tasks: list[TaskSnapshot]) -> int:
    if payload.get("schema") == SCHEMA:
        raw = payload.get("solved")
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError("baseline is missing integer solved")
        return raw
    summary = payload.get("summary")
    if isinstance(summary, dict) and "solved" in summary:
        raw = summary["solved"]
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError("summary.solved must be an integer")
        return raw
    return sum(1 for task in tasks if task.successes > 0)


def _ceilings(payload: dict[str, Any]) -> dict[str, Decimal | int]:
    """Limits the current run must not exceed.

    A slim baseline declares them. A full result used as a baseline uses its
    own billed cost and model tokens, so any increase is a regression.
    """

    if payload.get("schema") == SCHEMA:
        raw = payload.get("ceilings") or {}
        if not isinstance(raw, dict):
            raise ValueError("ceilings must be an object")
        limits: dict[str, Decimal | int] = {}
        if raw.get("billed_cost_usd") is not None:
            limits["billed_cost_usd"] = _decimal(raw["billed_cost_usd"], "billed_cost_usd")
        if raw.get("model_tokens") is not None:
            token_limit = raw["model_tokens"]
            if isinstance(token_limit, bool) or not isinstance(token_limit, int):
                raise ValueError("ceilings.model_tokens must be an integer")
            limits["model_tokens"] = token_limit
        return limits
    limits = {}
    billed = _money(payload, "billed")
    tokens = _tokens(payload)
    if billed is not None:
        limits["billed_cost_usd"] = billed
    if tokens is not None:
        limits["model_tokens"] = tokens
    return limits


def _money(payload: dict[str, Any], kind: str) -> Decimal | None:
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        return None
    if kind == "billed":
        raw = summary.get("total_billed_cost_usd", summary.get("total_cost_usd"))
    else:
        raw = summary.get("total_model_cost_usd", summary.get("total_cost_usd"))
    if raw is None:
        return None
    return _decimal(raw, "cost")


def _tokens(payload: dict[str, Any]) -> int | None:
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        return None
    raw = summary.get("total_model_tokens", summary.get("total_tokens"))
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("model token total must be an integer")
    return raw


def _decimal(raw: object, label: str) -> Decimal:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} is not a decimal: {raw!r}") from exc


def _diff_tasks(
    baseline: list[TaskSnapshot],
    current: list[TaskSnapshot],
) -> list[TaskDiff]:
    current_by_id = {task.id: task for task in current}
    diffs: list[TaskDiff] = []
    seen: set[str] = set()
    for task in baseline:
        seen.add(task.id)
        other = current_by_id.get(task.id)
        if other is None:
            verdict = "missing" if task.successes > 0 else "dropped"
            diffs.append(
                TaskDiff(
                    task_id=task.id,
                    baseline_successes=task.successes,
                    baseline_attempts=task.attempts,
                    current_successes=None,
                    current_attempts=None,
                    verdict=verdict,
                )
            )
            continue
        if other.successes < task.successes:
            verdict = "regression"
        elif other.successes > task.successes:
            verdict = "improved"
        else:
            verdict = "ok"
        diffs.append(
            TaskDiff(
                task_id=task.id,
                baseline_successes=task.successes,
                baseline_attempts=task.attempts,
                current_successes=other.successes,
                current_attempts=other.attempts,
                verdict=verdict,
            )
        )
    for task in current:
        if task.id in seen:
            continue
        diffs.append(
            TaskDiff(
                task_id=task.id,
                baseline_successes=None,
                baseline_attempts=None,
                current_successes=task.successes,
                current_attempts=task.attempts,
                verdict="new",
            )
        )
    return diffs


def _diff_ceilings(
    ceilings: dict[str, Decimal | int],
    billed: Decimal | None,
    tokens: int | None,
) -> list[CeilingDiff]:
    diffs: list[CeilingDiff] = []
    if "billed_cost_usd" in ceilings:
        limit = ceilings["billed_cost_usd"]
        if not isinstance(limit, Decimal):
            raise ValueError("billed ceiling must be a decimal")
        if billed is None:
            diffs.append(
                CeilingDiff(
                    name="billed USD",
                    limit=format_usd(limit),
                    current="missing",
                    exceeded=True,
                )
            )
        else:
            diffs.append(
                CeilingDiff(
                    name="billed USD",
                    limit=format_usd(limit),
                    current=format_usd(billed),
                    exceeded=billed > limit,
                )
            )
    if "model_tokens" in ceilings:
        limit = ceilings["model_tokens"]
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("token ceiling must be an integer")
        if tokens is None:
            diffs.append(
                CeilingDiff(
                    name="model tokens",
                    limit=str(limit),
                    current="missing",
                    exceeded=True,
                )
            )
        else:
            diffs.append(
                CeilingDiff(
                    name="model tokens",
                    limit=str(limit),
                    current=str(tokens),
                    exceeded=tokens > limit,
                )
            )
    return diffs


def _notes(
    baseline: dict[str, Any],
    current: dict[str, Any],
    base_solved: int,
    current_solved: int,
) -> list[str]:
    notes: list[str] = []
    if current_solved > base_solved:
        notes.append(
            f"solved increased from {base_solved} to {current_solved}. "
            "Update the baseline when that is intentional."
        )
    stopped = current.get("stopped_reason")
    if stopped:
        notes.append(f"current run stopped early: {stopped}")
    for label in ("provider", "sandbox"):
        base = baseline.get(label)
        cur = current.get(label)
        if base and cur and base != cur:
            notes.append(f"{label} differs: baseline {base}, current {cur}")
    return notes


def _solved_line(baseline: int, current: int) -> str:
    if current < baseline:
        mark = " regression"
    elif current > baseline:
        mark = " increased"
    else:
        mark = ""
    return f"Solved {baseline} -> {current}.{mark}"


def _pair(successes: int | None, attempts: int | None) -> str:
    if successes is None or attempts is None:
        return "absent"
    label = "pass" if successes > 0 else "fail"
    return f"{label} {successes}/{attempts}"
