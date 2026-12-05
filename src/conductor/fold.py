"""Fold events into the run state.

The agent loop does not keep its own conversation. Every decision starts by
folding the log. That is what makes a new process able to resume: it has no
other memory, and it does not need any.

`fold` splits the log and folds each half onto the state from the half before
it. A straight loop would be easier to read, and `replay` is that loop. The
split is the production implementation so a test can check the two against
each other. They must agree for every prefix. If they do not, a resume would
disagree with the process that crashed about what had already happened.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from conductor.events import TERMINAL_EVENT_TYPES, Event, EventType, tool_idempotency_key
from conductor.messages import Message, ToolCall

_ZERO = Decimal("0")


@dataclass(frozen=True)
class BudgetLimits:
    max_dollars: Decimal
    max_tokens: int
    max_wall_seconds: float
    max_steps: int


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: Decimal = _ZERO
    active_ms: int = 0
    model_calls: int = 0


@dataclass(frozen=True)
class PendingTool:
    step: int
    index: int
    call: ToolCall
    idempotency_key: str


@dataclass(frozen=True)
class CompletedTool:
    step: int
    index: int
    call: ToolCall
    idempotency_key: str
    output: str
    is_error: bool


@dataclass(frozen=True)
class RunState:
    run_id: str | None = None
    task: str | None = None
    status: str = "idle"
    provider: str | None = None
    model: str | None = None
    workspace: str | None = None
    system_prompt: str = ""
    budget: BudgetLimits | None = None
    temperature: float = 0.0
    max_output_tokens: int = 1024
    thinking: str = "disabled"
    effort: str = "low"
    cache_enabled: bool = True
    cache_salt: str = ""
    # Fields RunStarted gained in milestone 3. Older runs fold to the defaults.
    base_url: str = ""
    price: dict[str, str] | None = None
    response_schema: dict[str, Any] | None = None
    messages: tuple[Message, ...] = ()
    pending_tools: tuple[PendingTool, ...] = ()
    completed_tools: tuple[CompletedTool, ...] = ()
    usage: Usage = Usage()
    last_seq: int = 0
    final_answer: str | None = None
    error: str | None = None
    budget_reason: str | None = None


def initial_state() -> RunState:
    return RunState()


def fold(events: Sequence[Event]) -> RunState:
    return _fold_from(initial_state(), events)


def fold_onto(state: RunState, events: Sequence[Event]) -> RunState:
    """Continue a fold from a state already computed for an earlier prefix.

    `fold_onto(fold(events[:k]), events[k:])` must equal `fold(events)` for
    every k. A resumed process relies on exactly that.
    """

    return _fold_from(state, events)


def replay(events: Sequence[Event]) -> RunState:
    """Left fold. Tests compare this with `fold` on every prefix."""

    state = initial_state()
    for event in events:
        state = apply_event(state, event)
    return state


def _fold_from(state: RunState, events: Sequence[Event]) -> RunState:
    if not events:
        return state
    if len(events) == 1:
        return apply_event(state, events[0])
    mid = len(events) // 2
    return _fold_from(_fold_from(state, events[:mid]), events[mid:])


def apply_event(state: RunState, event: Event) -> RunState:
    if event.type in TERMINAL_EVENT_TYPES and state.status != "running":
        # A second terminal event would hide the reason the run actually
        # stopped. Keep the first one and only advance the sequence.
        return replace(state, last_seq=event.seq)

    payload = event.payload
    updated = replace(state, last_seq=event.seq)
    if event.type is EventType.RUN_STARTED:
        return _apply_started(updated, payload)
    if event.type is EventType.MODEL_REQUESTED:
        return updated
    if event.type is EventType.MODEL_RESPONDED:
        return _apply_model_response(updated, payload)
    if event.type is EventType.TOOL_CALLED:
        return updated
    if event.type is EventType.OBSERVATION:
        return _apply_observation(updated, payload)
    if event.type is EventType.BUDGET_EXCEEDED:
        return replace(
            updated,
            status="budget_exceeded",
            budget_reason=str(payload.get("reason") or "budget"),
        )
    if event.type is EventType.RUN_COMPLETED:
        return replace(
            updated,
            status="completed",
            final_answer=str(payload.get("answer") or ""),
        )
    if event.type is EventType.RUN_FAILED:
        return replace(updated, status="failed", error=str(payload.get("error") or ""))
    raise ValueError(f"unknown event type {event.type!r}")


def _apply_started(state: RunState, payload: dict[str, Any]) -> RunState:
    if state.status != "idle":
        return state
    budget_raw = dict(payload["budget"])
    budget = BudgetLimits(
        max_dollars=Decimal(str(budget_raw["max_dollars"])),
        max_tokens=int(budget_raw["max_tokens"]),
        max_wall_seconds=float(budget_raw["max_wall_seconds"]),
        max_steps=int(budget_raw["max_steps"]),
    )
    task = str(payload["task"])
    return replace(
        state,
        run_id=str(payload["run_id"]),
        task=task,
        status="running",
        provider=str(payload["provider"]),
        model=str(payload["model"]),
        workspace=str(payload["workspace"]),
        system_prompt=str(payload.get("system") or ""),
        budget=budget,
        temperature=float(payload.get("temperature") or 0),
        max_output_tokens=int(payload.get("max_output_tokens") or 1024),
        thinking=str(payload.get("thinking") or "disabled"),
        effort=str(payload.get("effort") or "low"),
        cache_enabled=bool(payload.get("cache_enabled", True)),
        cache_salt=str(payload.get("cache_salt") or ""),
        base_url=str(payload.get("base_url") or ""),
        price=dict(payload["price"]) if isinstance(payload.get("price"), dict) else None,
        response_schema=(
            dict(payload["response_schema"])
            if isinstance(payload.get("response_schema"), dict)
            else None
        ),
        messages=(Message(role="user", content=task),),
    )


def _apply_model_response(state: RunState, payload: dict[str, Any]) -> RunState:
    step = int(payload["step"])
    calls = tuple(_tool_call(item) for item in payload.get("tool_calls") or [])
    raw = payload.get("raw_content")
    raw_content = tuple(dict(block) for block in raw) if raw else None
    message = Message(
        role="assistant",
        content=str(payload.get("content") or ""),
        tool_calls=calls,
        raw_content=raw_content,
    )
    run_id = state.run_id or ""
    pending = tuple(
        PendingTool(
            step=step,
            index=index,
            call=call,
            idempotency_key=tool_idempotency_key(run_id, step, index, call.name, call.arguments),
        )
        for index, call in enumerate(calls)
    )
    usage_raw = dict(payload.get("usage") or {})
    duration_ms = int(payload.get("duration_ms") or 0)
    usage = Usage(
        input_tokens=state.usage.input_tokens + int(usage_raw.get("input_tokens") or 0),
        output_tokens=state.usage.output_tokens + int(usage_raw.get("output_tokens") or 0),
        estimated_cost_usd=state.usage.estimated_cost_usd
        + Decimal(str(usage_raw.get("estimated_cost_usd") or "0")),
        active_ms=state.usage.active_ms + max(duration_ms, 0),
        model_calls=state.usage.model_calls + 1,
    )
    return replace(
        state,
        messages=(*state.messages, message),
        pending_tools=pending,
        usage=usage,
    )


def _apply_observation(state: RunState, payload: dict[str, Any]) -> RunState:
    key = str(payload["idempotency_key"])
    call_id = str(payload.get("call_id") or "")
    matched = next(
        (
            pending
            for pending in state.pending_tools
            if pending.idempotency_key == key or pending.call.id == call_id
        ),
        None,
    )
    output = str(payload.get("output") or "")
    is_error = bool(payload.get("is_error"))
    if matched is None:
        call = ToolCall(
            id=call_id,
            name=str(payload.get("name") or ""),
            arguments=dict(payload.get("arguments") or {}),
        )
        completed = CompletedTool(
            step=int(payload.get("step") or 0),
            index=int(payload.get("index") or 0),
            call=call,
            idempotency_key=key,
            output=output,
            is_error=is_error,
        )
        pending = state.pending_tools
    else:
        completed = CompletedTool(
            step=matched.step,
            index=matched.index,
            call=matched.call,
            idempotency_key=key,
            output=output,
            is_error=is_error,
        )
        pending = tuple(item for item in state.pending_tools if item.idempotency_key != key)
    tool_message = Message(
        role="tool",
        content=output,
        tool_call_id=matched.call.id if matched is not None else call_id,
        is_error=is_error,
    )
    duration_ms = int(payload.get("duration_ms") or 0)
    usage = replace(state.usage, active_ms=state.usage.active_ms + max(duration_ms, 0))
    return replace(
        state,
        messages=(*state.messages, tool_message),
        pending_tools=pending,
        completed_tools=(*state.completed_tools, completed),
        usage=usage,
    )


def _tool_call(item: dict[str, Any]) -> ToolCall:
    return ToolCall(
        id=str(item["id"]),
        name=str(item["name"]),
        arguments=dict(item.get("arguments") or {}),
    )
