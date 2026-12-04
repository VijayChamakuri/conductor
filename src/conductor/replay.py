"""Read recorded model responses back out of the log.

Day 4 can drive the loop from these instead of calling a provider. The
payload keeps the provider's raw blocks, not just the text the user saw, so
tool arguments and Anthropic thinking signatures are still there.
"""

from __future__ import annotations

from collections.abc import Sequence

from conductor.events import Event, EventType
from conductor.messages import ModelResponse, ToolCall


def recorded_model_responses(events: Sequence[Event]) -> list[ModelResponse]:
    responses: list[ModelResponse] = []
    for event in events:
        if event.type is not EventType.MODEL_RESPONDED:
            continue
        responses.append(model_response_from_event(event))
    return responses


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def model_response_from_event(event: Event) -> ModelResponse:
    if event.type is not EventType.MODEL_RESPONDED:
        raise ValueError(f"expected ModelResponded, got {event.type}")
    payload = event.payload
    usage = dict(payload.get("usage") or {})
    raw = payload.get("raw_content") or []
    calls = tuple(
        ToolCall(
            id=str(item["id"]),
            name=str(item["name"]),
            arguments=dict(item.get("arguments") or {}),
        )
        for item in payload.get("tool_calls") or []
    )
    # Prefer the provider-reported counts. Billed counts are zero on a cache
    # hit, and replay wants the original response, not the billing view.
    input_tokens = _count(usage.get("reported_input_tokens"))
    if "reported_input_tokens" not in usage:
        input_tokens = _count(usage.get("input_tokens"))
    output_tokens = _count(usage.get("reported_output_tokens"))
    if "reported_output_tokens" not in usage:
        output_tokens = _count(usage.get("output_tokens"))
    return ModelResponse(
        content=str(payload.get("content") or ""),
        tool_calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        model=str(payload.get("model") or ""),
        provider=str(payload.get("provider") or ""),
        raw_content=tuple(dict(block) for block in raw),
        stop_reason=payload.get("stop_reason"),
        cached=bool(payload.get("cached")),
    )
