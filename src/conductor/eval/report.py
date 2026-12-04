"""Render an eval result.

The markdown is a table you can paste into BENCHMARKS.md after you have
actually run the eval. This module does not invent scores; it only formats
the JSON a run wrote.
"""

from __future__ import annotations

import json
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
            "| task | successes | pass@1 | pass@k | cost USD | tokens | wall s | flaky |",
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
                cost=task["cost_usd"],
                tokens=task["tokens"],
                wall=f"{float(task['wall_seconds']):.3f}",
                flaky="yes" if task["flaky"] else "no",
            )
        )
    lines.extend(
        [
            "",
            (
                f"Mean pass@1 `{_fmt(summary.get('pass_at_1_mean'))}`. "
                f"Mean pass@k `{_fmt(summary.get('pass_at_k_mean'))}` (k={k})."
            ),
            (
                f"Total cost USD `{summary.get('total_cost_usd')}`. "
                f"Cost per solved task USD `{summary.get('cost_per_solved_usd')}`."
            ),
            f"Solved `{summary.get('solved')}` of `{summary.get('tasks')}` tasks. "
            f"Tokens `{summary.get('total_tokens')}`.",
        ]
    )
    flaky = summary.get("flaky") or []
    if flaky:
        lines.append("Flaky tasks: " + ", ".join(str(item) for item in flaky) + ".")
    else:
        lines.append("Flaky tasks: none.")
    lines.append("")
    return "\n".join(lines)


def _fmt(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    return f"{value:.3f}"
