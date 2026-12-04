"""Folding a prefix is replaying that prefix.

The property test builds whole runs, then checks every prefix two ways:
`fold` (the split implementation the process uses) and `replay` (a straight
loop). It also checks counters that were computed by walking the events
directly, so a bug in `apply_event` cannot satisfy the test by being shared
between fold and replay.
"""

from __future__ import annotations

from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from conductor.events import Event, EventType, tool_idempotency_key
from conductor.fold import RunState, fold, replay

_REASONS = ["max_steps", "max_dollars", "max_tokens", "max_wall_seconds"]


@st.composite
def event_logs(draw: st.DrawFn) -> list[Event]:
    task = draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=24))
    steps = draw(st.integers(min_value=0, max_value=3))
    events: list[Event] = [
        Event(
            seq=0,
            type=EventType.RUN_STARTED,
            payload={
                "run_id": "run-property",
                "task": task,
                "provider": "fake",
                "model": "fake-model",
                "workspace": "/tmp/workspace",
                "system": "system",
                "budget": {
                    "max_dollars": "0.05",
                    "max_tokens": 50000,
                    "max_wall_seconds": 120,
                    "max_steps": 8,
                },
                "temperature": 0,
                "max_output_tokens": 128,
                "thinking": "disabled",
                "effort": "low",
                "cache_enabled": True,
            },
        )
    ]
    for step in range(1, steps + 1):
        tool_count = draw(st.integers(min_value=0, max_value=2))
        calls = []
        for index in range(tool_count):
            name = draw(st.sampled_from(["shell", "file", "http"]))
            arguments = {"n": f"{step}-{index}"}
            calls.append(
                {
                    "id": f"call_{step}_{index}",
                    "name": name,
                    "arguments": arguments,
                    "index": index,
                }
            )
        input_tokens = draw(st.integers(min_value=0, max_value=50))
        output_tokens = draw(st.integers(min_value=0, max_value=20))
        duration_ms = draw(st.integers(min_value=0, max_value=30))
        cost = Decimal(input_tokens + output_tokens) / Decimal(1_000_000)
        events.append(
            Event(
                seq=0,
                type=EventType.MODEL_REQUESTED,
                payload={"step": step, "model": "fake-model", "provider": "fake"},
            )
        )
        events.append(
            Event(
                seq=0,
                type=EventType.MODEL_RESPONDED,
                payload={
                    "step": step,
                    "content": "" if calls else f"answer-{step}",
                    "tool_calls": [
                        {"id": call["id"], "name": call["name"], "arguments": call["arguments"]}
                        for call in calls
                    ],
                    "usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "estimated_cost_usd": str(cost),
                    },
                    "duration_ms": duration_ms,
                    "cached": False,
                    "model": "fake-model",
                    "provider": "fake",
                },
            )
        )
        for call in calls:
            key = tool_idempotency_key(
                "run-property",
                step,
                int(call["index"]),
                str(call["name"]),
                dict(call["arguments"]),
            )
            output = draw(st.text(alphabet="abc ", min_size=0, max_size=12))
            tool_ms = draw(st.integers(min_value=0, max_value=15))
            events.append(
                Event(
                    seq=0,
                    type=EventType.TOOL_CALLED,
                    payload={
                        "step": step,
                        "index": call["index"],
                        "call_id": call["id"],
                        "name": call["name"],
                        "idempotency_key": key,
                    },
                )
            )
            events.append(
                Event(
                    seq=0,
                    type=EventType.OBSERVATION,
                    payload={
                        "step": step,
                        "index": call["index"],
                        "call_id": call["id"],
                        "name": call["name"],
                        "arguments": call["arguments"],
                        "idempotency_key": key,
                        "output": output,
                        "is_error": False,
                        "duration_ms": tool_ms,
                    },
                    idempotency_key=key,
                )
            )
    ending = draw(st.sampled_from(["none", "completed", "budget", "failed"]))
    if ending == "completed":
        events.append(
            Event(
                seq=0,
                type=EventType.RUN_COMPLETED,
                payload={"answer": "done"},
            )
        )
    elif ending == "budget":
        events.append(
            Event(
                seq=0,
                type=EventType.BUDGET_EXCEEDED,
                payload={"reason": draw(st.sampled_from(_REASONS))},
            )
        )
    elif ending == "failed":
        events.append(Event(seq=0, type=EventType.RUN_FAILED, payload={"error": "boom"}))
    return [
        Event(
            seq=index,
            type=event.type,
            payload=event.payload,
            idempotency_key=event.idempotency_key,
        )
        for index, event in enumerate(events, start=1)
    ]


@given(events=event_logs())
@settings(max_examples=40, deadline=None)
def test_every_prefix_folds_like_a_replay(events: list[Event]) -> None:
    for size in range(len(events) + 1):
        prefix = events[:size]
        folded = fold(prefix)
        assert folded == replay(prefix)
        _assert_independent_of_apply(prefix, folded)


def _assert_independent_of_apply(prefix: list[Event], state: RunState) -> None:
    if not prefix:
        assert state.status == "idle"
        assert state.last_seq == 0
        return
    assert state.last_seq == prefix[-1].seq

    responded = [event for event in prefix if event.type is EventType.MODEL_RESPONDED]
    assert state.usage.model_calls == len(responded)
    assert state.usage.input_tokens == sum(
        int(event.payload["usage"]["input_tokens"]) for event in responded
    )
    assert state.usage.output_tokens == sum(
        int(event.payload["usage"]["output_tokens"]) for event in responded
    )
    assert state.usage.estimated_cost_usd == sum(
        (Decimal(str(event.payload["usage"]["estimated_cost_usd"])) for event in responded),
        start=Decimal("0"),
    )
    observations = [event for event in prefix if event.type is EventType.OBSERVATION]
    assert len(state.completed_tools) == len(observations)
    assert [tool.output for tool in state.completed_tools] == [
        str(event.payload["output"]) for event in observations
    ]
    active = sum(int(event.payload.get("duration_ms") or 0) for event in responded)
    active += sum(int(event.payload.get("duration_ms") or 0) for event in observations)
    assert state.usage.active_ms == active

    pending = _expected_pending(prefix)
    assert [tool.idempotency_key for tool in state.pending_tools] == pending

    terminals = [
        event
        for event in prefix
        if event.type
        in {
            EventType.RUN_COMPLETED,
            EventType.RUN_FAILED,
            EventType.BUDGET_EXCEEDED,
        }
    ]
    if not terminals:
        assert state.status == "running"
    elif terminals[-1].type is EventType.RUN_COMPLETED:
        assert state.status == "completed"
        assert state.final_answer == terminals[-1].payload["answer"]
    elif terminals[-1].type is EventType.BUDGET_EXCEEDED:
        assert state.status == "budget_exceeded"
        assert state.budget_reason == terminals[-1].payload["reason"]
    else:
        assert state.status == "failed"
        assert state.error == terminals[-1].payload["error"]

    assert [(message.role, message.content) for message in state.messages] == _expected_messages(
        prefix
    )


def _expected_pending(prefix: list[Event]) -> list[str]:
    pending: list[str] = []
    for event in prefix:
        if event.type is EventType.MODEL_RESPONDED:
            step = int(event.payload["step"])
            pending = []
            for index, call in enumerate(event.payload.get("tool_calls") or []):
                pending.append(
                    tool_idempotency_key(
                        "run-property",
                        step,
                        index,
                        str(call["name"]),
                        dict(call["arguments"]),
                    )
                )
        elif event.type is EventType.OBSERVATION:
            key = str(event.payload["idempotency_key"])
            pending = [item for item in pending if item != key]
    return pending


def _expected_messages(prefix: list[Event]) -> list[tuple[str, str]]:
    messages: list[tuple[str, str]] = []
    for event in prefix:
        if event.type is EventType.RUN_STARTED and not messages:
            messages.append(("user", str(event.payload["task"])))
        elif event.type is EventType.MODEL_RESPONDED:
            messages.append(("assistant", str(event.payload.get("content") or "")))
        elif event.type is EventType.OBSERVATION:
            messages.append(("tool", str(event.payload.get("output") or "")))
    return messages
