"""Read recorded model responses back out of the log, and check a log folds.

`conductor replay` does not call a model or a tool. It folds the events
twice and checks that a straight walk of the same rows agrees. A mismatch
means the log could not be the input that produced this final state.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from conductor.events import Event, EventType
from conductor.fold import RunState, apply_event, fold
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


def verify_log(events: Sequence[Event]) -> list[str]:
    """Return human-readable problems. An empty list means the log checks out.

    The check is pure. It does not open a provider, a tool, or the database.
    """

    problems: list[str] = []
    ordered = tuple(sorted(events, key=lambda event: event.seq))
    if not ordered:
        return ["the log is empty"]
    seqs = [event.seq for event in ordered]
    if seqs != list(range(1, len(ordered) + 1)):
        problems.append(f"event seq is {seqs}, expected 1..{len(ordered)}")
        return problems
    first = fold(ordered)
    second = fold(ordered)
    if _fingerprint(first) != _fingerprint(second):
        problems.append("folding the log twice did not produce the same state")
    walked = RunState()
    tool_calls = 0
    observation_keys: list[str] = []
    billed = Decimal("0")
    model_calls = 0
    for index, event in enumerate(ordered):
        walked = apply_event(walked, event)
        prefix = fold(ordered[: index + 1])
        if _fingerprint(walked) != _fingerprint(prefix):
            problems.append(f"prefix through seq {event.seq} does not match a fresh fold")
            break
        if event.type is EventType.MODEL_RESPONDED:
            model_calls += 1
            usage = event.payload.get("usage") or {}
            billed += Decimal(str(usage.get("estimated_cost_usd") or "0"))
            tool_calls += len(event.payload.get("tool_calls") or [])
        if event.type is EventType.OBSERVATION:
            key = event.idempotency_key or str(event.payload.get("idempotency_key") or "")
            observation_keys.append(key)
    if walked.usage.model_calls != model_calls:
        problems.append(
            f"fold counted {walked.usage.model_calls} model calls, the walk counted {model_calls}"
        )
    if walked.usage.estimated_cost_usd != billed:
        problems.append(
            f"fold cost {walked.usage.estimated_cost_usd} does not match the walk {billed}"
        )
    if len(observation_keys) != len(set(observation_keys)):
        problems.append("two observations share an idempotency key")
    if first.status == "completed" and tool_calls != len(observation_keys):
        problems.append(
            f"completed run has {tool_calls} tool calls and {len(observation_keys)} observations"
        )
    if first.final_answer != second.final_answer or first.status != second.status:
        problems.append("the two folds disagree on the terminal state")
    return problems


def _fingerprint(state: RunState) -> tuple[object, ...]:
    return (
        state.status,
        state.last_seq,
        state.final_answer,
        state.budget_reason,
        state.error,
        state.usage.model_calls,
        state.usage.input_tokens,
        state.usage.output_tokens,
        str(state.usage.estimated_cost_usd),
        tuple(tool.idempotency_key for tool in state.pending_tools),
        len(state.messages),
    )
