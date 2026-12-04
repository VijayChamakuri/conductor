"""Render an eval result.

The markdown is a table you can paste into BENCHMARKS.md after you have
actually run the eval. This module does not invent scores; it only formats
the JSON a run wrote.
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


def load_result(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} is not a JSON object")
    return raw


def render_markdown(result: dict[str, Any]) -> str:
    k = int(result["k"])
    summary = dict(result["summary"])
    lines = [
        f"# Eval {result.get('finished_at') or ''}".rstrip(),
        "",
        "These numbers are the output of this run. They are not a published benchmark.",
        "",
        (
            f"Provider `{result.get('provider')}` model `{result.get('model')}` "
            f"sandbox `{result.get('sandbox')}` k={k}."
        ),
        "",
    ]
    stopped = result.get("stopped_reason")
    if stopped:
        lines.append(
            f"The eval stopped early: `{stopped}`. Tasks without k attempts have no pass@k."
        )
        lines.append("")
    lines.extend(
        [
            "| task | successes | pass@1 | pass@k | model USD | tokens | wall s | flaky |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for task in result.get("tasks") or []:
        row = "| {id} | {successes}/{n} | {p1} | {pk} | {cost} | {tokens} | {wall} | {flaky} |"
        lines.append(
            row.format(
                id=task["id"],
                successes=task["successes"],
                n=task["attempts_recorded"],
                p1=_fmt(task.get("pass_at_1")),
                pk=_fmt(task.get("pass_at_k")),
                cost=format_usd(task.get("model_cost_usd", task.get("cost_usd"))),
                tokens=task["tokens"],
                wall=f"{float(task['wall_seconds']):.3f}",
                flaky="yes" if task["flaky"] else "no",
            )
        )
    billed = summary.get("total_billed_cost_usd", summary.get("total_cost_usd"))
    model_cost = summary.get("total_model_cost_usd", summary.get("total_cost_usd"))
    cached = summary.get("cached_attempts")
    recorded = summary.get("attempts")
    per_solved = summary.get("cost_per_solved_usd")
    cached_text = "n/a" if cached is None else str(cached)
    recorded_text = "n/a" if recorded is None else str(recorded)
    lines.extend(
        [
            "",
            (
                f"Mean pass@1 `{_fmt(summary.get('pass_at_1_mean'))}`. "
                f"Mean pass@k `{_fmt(summary.get('pass_at_k_mean'))}` (k={k})."
            ),
            (
                f"Billed this run USD `{format_usd(billed)}`. "
                f"Model cost USD `{format_usd(model_cost)}`. "
                f"Cached attempts `{cached_text}` of `{recorded_text}`."
            ),
            (
                "Cost per solved task USD "
                f"`{format_usd(per_solved) if per_solved is not None else 'n/a'}` "
                "from model cost."
            ),
            f"Solved `{summary.get('solved')}` of `{summary.get('tasks')}` tasks. "
            f"Model tokens `{summary.get('total_model_tokens', summary.get('total_tokens'))}`. "
            f"Billed tokens `{summary.get('total_billed_tokens', summary.get('total_tokens'))}`.",
        ]
    )
    flaky = summary.get("flaky") or []
    if flaky:
        lines.append("Flaky tasks: " + ", ".join(str(item) for item in flaky) + ".")
    else:
        lines.append("Flaky tasks: none.")
    lines.append("")
    return "\n".join(lines)


def render_trace(result: dict[str, Any], task_id: str | None = None) -> str:
    """Print checker verdicts and tool observations for one result file."""

    tasks = list(result.get("tasks") or [])
    if task_id is not None:
        tasks = [task for task in tasks if task.get("id") == task_id]
        if not tasks:
            return f"no task {task_id} in this result\n"
    lines: list[str] = []
    for task in tasks:
        lines.append(f"task {task.get('id')}")
        attempts = list(task.get("attempts") or [])
        if not attempts:
            lines.append("no attempts")
            lines.append("")
            continue
        for attempt in attempts:
            lines.append(f"attempt {attempt.get('index')}")
            lines.append(f"run_id {attempt.get('run_id')}")
            lines.append(f"passed {attempt.get('passed')} status {attempt.get('status')}")
            fixture_url = attempt.get("fixture_url")
            if fixture_url:
                lines.append(f"fixture_url {fixture_url}")
            lines.append("detail:")
            lines.append(str(attempt.get("detail") or ""))
            probe = attempt.get("probe_output")
            if probe:
                lines.append("probe:")
                lines.append(str(probe))
            observations = attempt.get("observations") or []
            if not observations:
                lines.append(
                    "observations: none in this file. "
                    "conductor show RUN_ID prints the event log when Postgres still has the run."
                )
            else:
                lines.append("observations:")
                for item in observations:
                    flag = "error" if item.get("is_error") else "ok"
                    arguments = json.dumps(item.get("arguments") or {}, ensure_ascii=False)
                    lines.append(f"- {item.get('name')} {flag} {arguments}")
                    lines.append(str(item.get("output") or ""))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_usd(value: object) -> str:
    """Fixed-point dollars. `str(Decimal)` can print `0E-8`."""

    if value is None:
        return "n/a"
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    return f"{amount:.8f}"


def _fmt(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    return f"{value:.3f}"
