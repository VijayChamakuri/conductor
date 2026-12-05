"""Compare committed model turns and tool results in two event logs."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from conductor.events import Event, EventType
from conductor.fold import fold


def _tool(payload: dict[str, Any]) -> dict[str, Any]:
    return {"name": payload.get("name", ""), "arguments": payload.get("arguments") or {}}


def _steps(events: Sequence[Event]) -> dict[int, dict[str, Any]]:
    steps: dict[int, dict[str, Any]] = {}
    for event in events:
        if event.type not in {
            EventType.MODEL_RESPONDED,
            EventType.TOOL_CALLED,
            EventType.OBSERVATION,
        }:
            continue
        payload = event.payload
        step = steps.setdefault(
            int(payload.get("step", 0)), {"model": None, "tools": {}, "observations": {}}
        )
        if event.type is EventType.MODEL_RESPONDED:
            cached = bool(payload.get("cached"))
            step["model"] = {
                "content": payload.get("content") or "",
                "provider": payload.get("provider"),
                "model": payload.get("model"),
                "fallback_from": payload.get("fallback_from"),
                "cached": cached,
                "attempts": payload.get("attempts", 0 if cached else 1),
                "repaired": bool(payload.get("repaired")),
            }
            for index, call in enumerate(payload.get("tool_calls") or []):
                step["tools"][index] = _tool(call)
        elif event.type is EventType.TOOL_CALLED:
            step["tools"][int(payload.get("index", 0))] = _tool(payload)
        else:
            index = int(payload.get("index", 0))
            step["tools"].setdefault(index, _tool(payload))
            step["observations"][index] = {
                "index": index,
                "is_error": bool(payload.get("is_error")),
                "output": payload.get("output") or "",
            }
    for step in steps.values():
        for field in ("tools", "observations"):
            entries = step[field]
            step[field] = [entries[index] for index in sorted(entries)]
    return steps


def _wall_ms(events: Sequence[Event]) -> int:
    if not events or not events[0].created_at or not events[-1].created_at:
        return 0
    # Match the viewer's millisecond timestamps.
    first = int(events[0].created_at.timestamp() * 1000)
    last = int(events[-1].created_at.timestamp() * 1000)
    return max(0, last - first)


def diff_runs(a: Sequence[Event], b: Sequence[Event]) -> dict[str, Any]:
    left, right = _steps(a), _steps(b)
    rows = []
    for step in sorted(left.keys() | right.keys()):
        left_step, right_step = left.get(step), right.get(step)
        changed = [
            field
            for field in ("model", "tools", "observations")
            if (left_step or {}).get(field) != (right_step or {}).get(field)
        ]
        rows.append({"step": step, "a": left_step, "b": right_step, "changed": changed})
    au, bu = fold(a).usage, fold(b).usage
    return {
        "first_divergent_step": next((row["step"] for row in rows if row["changed"]), None),
        "steps": rows,
        "delta": {
            "steps": bu.model_calls - au.model_calls,
            "tokens": bu.input_tokens + bu.output_tokens - au.input_tokens - au.output_tokens,
            "cost_usd": f"{bu.estimated_cost_usd - au.estimated_cost_usd:.8f}",
            "wall_ms": _wall_ms(b) - _wall_ms(a),
        },
    }


def render_diff(a: Sequence[Event], b: Sequence[Event]) -> str:
    import json

    result = diff_runs(a, b)
    divergent = result["first_divergent_step"]
    delta = result["delta"]
    lines = [
        "No divergent step." if divergent is None else f"First divergent step: {divergent}",
        (
            f"Totals delta (B - A): {delta['steps']} steps, {delta['tokens']} tokens, "
            f"{delta['cost_usd']} USD, {delta['wall_ms']} ms wall time"
        ),
    ]
    for row in result["steps"]:
        if not row["changed"]:
            continue
        lines.append(f"Step {row['step']} changed: {', '.join(row['changed'])}")
        for side in ("a", "b"):
            step = row[side]
            fields = {field: step[field] for field in row["changed"]} if step else None
            if fields and "observations" in fields:
                for item in fields["observations"]:
                    if len(item["output"]) > 240:
                        item["output"] = f"{item['output'][:240]}…"
            lines.append(
                f"  {side.upper()} {json.dumps(fields, ensure_ascii=False, sort_keys=True)}"
            )
    return "\n".join(lines)
