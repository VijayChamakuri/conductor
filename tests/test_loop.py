"""End-to-end loop behavior against Postgres.

These tests use the fake provider. A killed process is an exception raised
from a hook after the database commit (or, for the paid-call case, after the
cache commit and before the event commit). The next `continue_run` is a new
provider object, which is what a new process would have.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from threading import Thread
from uuid import UUID

import pytest

from conductor.config import Settings
from conductor.db import connect
from conductor.events import Event, EventType
from conductor.fold import fold, replay
from conductor.loop import (
    Clock,
    CrashRequested,
    LoopHooks,
    _apply_tool,
    continue_run,
    prepare_run,
    start_run,
)
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.store import IdempotencyConflict, NewEvent, RunClosed, Store
from conductor.tools.executor import LocalExecutor
from tests.support import CountingExecutor


def _script() -> tuple[ScriptStep, ...]:
    return (
        ScriptStep(
            tool_name="file",
            arguments={
                "operation": "write",
                "path": "hello.txt",
                "content": "hello from conductor\n",
            },
        ),
        ScriptStep(answer="Wrote hello.txt in the workspace."),
    )


def test_fake_provider_completes_a_real_task(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FakeProvider(script=_script())
    executor = CountingExecutor()
    state = start_run(
        store=store,
        provider=provider,
        executor=executor,
        task="Create hello.txt",
        settings=settings,
    )
    assert state.status == "completed"
    assert state.final_answer == "Wrote hello.txt in the workspace."
    assert provider.calls == 2
    workspace = settings.workspace_root / str(state.run_id)
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello from conductor\n"
    assert [name for name, _args in executor.calls] == ["file"]
    events = store.load_events(UUID(str(state.run_id)))
    assert [event.type for event in events] == [
        EventType.RUN_STARTED,
        EventType.MODEL_REQUESTED,
        EventType.MODEL_RESPONDED,
        EventType.TOOL_CALLED,
        EventType.OBSERVATION,
        EventType.MODEL_REQUESTED,
        EventType.MODEL_RESPONDED,
        EventType.RUN_COMPLETED,
    ]
    assert [event.seq for event in events] == list(range(1, 9))
    for size in range(len(events) + 1):
        assert fold(events[:size]) == replay(events[:size])
    header = store.get_run(UUID(str(state.run_id)))
    assert header is not None
    assert "sk-" not in str(header["config"])
    assert header["config"]["provider"] == "fake"


def test_second_run_of_the_same_task_does_not_call_the_provider(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FakeProvider(script=_script())
    start_run(
        store=store,
        provider=provider,
        executor=LocalExecutor(),
        task="Create hello.txt",
        settings=settings,
    )
    assert provider.calls == 2
    start_run(
        store=store,
        provider=provider,
        executor=LocalExecutor(),
        task="Create hello.txt",
        settings=settings,
    )
    assert provider.calls == 2
    start_run(
        store=store,
        provider=provider,
        executor=LocalExecutor(),
        task="Create a different file",
        settings=settings,
    )
    assert provider.calls == 4


def test_crash_after_model_response_does_not_pay_again(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    first = FakeProvider(script=_script())

    def kill(_response: object) -> None:
        raise RuntimeError("killed after the provider returned")

    with pytest.raises(RuntimeError, match="killed after the provider"):
        start_run(
            store=store,
            provider=first,
            executor=CountingExecutor(),
            task="Create hello.txt",
            settings=settings,
            hooks=LoopHooks(after_model_call=kill),
        )
    assert first.calls == 1
    run_id = _only_run(store)
    assert [event.type for event in store.load_events(run_id)] == [EventType.RUN_STARTED]

    second = FakeProvider(script=_script())
    resumed = CountingExecutor()
    state = continue_run(
        run_id,
        store=store,
        provider=second,
        executor=resumed,
    )
    assert state.status == "completed"
    # The first turn was served from the cache. Only the final answer is new.
    assert second.calls == 1
    assert [name for name, _args in resumed.calls] == ["file"]
    responded = [
        event for event in store.load_events(run_id) if event.type is EventType.MODEL_RESPONDED
    ]
    assert responded[0].payload["cached"] is True
    assert responded[1].payload["cached"] is False


def test_crash_after_observation_does_not_redo_the_tool(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    first_executor = CountingExecutor()

    def kill(events: object) -> None:
        batch = list(events)  # type: ignore[arg-type]
        if any(event.type is EventType.OBSERVATION for event in batch):
            raise RuntimeError("killed after the observation committed")

    with pytest.raises(RuntimeError, match="observation committed"):
        start_run(
            store=store,
            provider=FakeProvider(script=_script()),
            executor=first_executor,
            task="Create hello.txt",
            settings=settings,
            hooks=LoopHooks(after_events=kill),
        )
    assert len(first_executor.calls) == 1
    run_id = _only_run(store)
    workspace = settings.workspace_root / str(run_id)
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello from conductor\n"

    second = FakeProvider(script=_script())
    resumed = CountingExecutor()
    state = continue_run(run_id, store=store, provider=second, executor=resumed)
    assert state.status == "completed"
    assert resumed.calls == []
    assert second.calls == 1
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello from conductor\n"


def test_crash_before_observation_retries_the_open_tool(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    """The in-flight tool is the one step that can run twice.

    Its side effect may already have happened when the process dies, and
    there is no observation to replay. The next resume runs it again.
    Completed observations are a different test.
    """

    def kill() -> None:
        raise RuntimeError("killed before the observation commit")

    with pytest.raises(RuntimeError, match="before the observation"):
        start_run(
            store=store,
            provider=FakeProvider(script=_script()),
            executor=CountingExecutor(),
            task="Create hello.txt",
            settings=settings,
            hooks=LoopHooks(before_observation_commit=kill),
        )
    run_id = _only_run(store)
    types = [event.type for event in store.load_events(run_id)]
    assert EventType.OBSERVATION not in types
    assert EventType.MODEL_RESPONDED in types

    resumed = CountingExecutor()
    state = continue_run(
        run_id,
        store=store,
        provider=FakeProvider(script=_script()),
        executor=resumed,
    )
    assert state.status == "completed"
    assert [name for name, _args in resumed.calls] == ["file"]


def test_applying_a_recorded_tool_again_does_not_execute_it(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    # Stop right after the observation commits so the run is still open:
    # the unique index, not the closed-run guard, is what must reject the
    # second observation.
    def stop_after_observation(events: Sequence[Event]) -> None:
        if any(event.type is EventType.OBSERVATION for event in events):
            raise CrashRequested("observation committed")

    with pytest.raises(CrashRequested) as crashed:
        start_run(
            store=store,
            provider=FakeProvider(script=_script()),
            executor=LocalExecutor(),
            task="Create hello.txt",
            settings=settings,
            hooks=LoopHooks(after_events=stop_after_observation),
        )
    assert crashed.value.run_id is not None
    run_id = crashed.value.run_id
    events = store.load_events(run_id)
    responded_at = next(
        index for index, event in enumerate(events) if event.type is EventType.MODEL_RESPONDED
    )
    pending = fold(events[: responded_at + 1]).pending_tools
    assert len(pending) == 1
    spy = CountingExecutor()
    _apply_tool(
        store,
        run_id,
        fold(events[: responded_at + 1]),
        pending[0],
        spy,
        Clock(),
        {},
        None,
    )
    assert spy.calls == []
    with pytest.raises(IdempotencyConflict):
        store.append(
            run_id,
            NewEvent(
                type=EventType.OBSERVATION,
                idempotency_key=pending[0].idempotency_key,
                payload={"idempotency_key": pending[0].idempotency_key, "output": "again"},
            ),
        )


def test_a_closed_run_takes_no_more_events(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    state = start_run(
        store=store,
        provider=FakeProvider(script=_script()),
        executor=LocalExecutor(),
        task="Create hello.txt",
        settings=settings,
    )
    run_id = UUID(str(state.run_id))
    before = len(store.load_events(run_id))
    with pytest.raises(RunClosed):
        store.append(run_id, NewEvent(type=EventType.RUN_FAILED, payload={"error": "late"}))
    assert len(store.load_events(run_id)) == before


def test_should_stop_leaves_the_run_resumable(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    stopped = continue_run(
        run_id,
        store=store,
        provider=FakeProvider(script=_script()),
        executor=LocalExecutor(),
        hooks=LoopHooks(should_stop=lambda: True),
    )
    assert stopped.status == "running"
    assert len(store.load_events(run_id)) == 1
    finished = continue_run(
        run_id, store=store, provider=FakeProvider(script=_script()), executor=LocalExecutor()
    )
    assert finished.status == "completed"


def test_two_resumers_execute_each_tool_once(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    executor = CountingExecutor()
    provider = FakeProvider(script=_script())
    results: list[str] = []

    def worker() -> None:
        finished = continue_run(run_id, store=store, provider=provider, executor=executor)
        results.append(finished.status)

    threads = [Thread(target=worker), Thread(target=worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert results == ["completed", "completed"]
    assert [name for name, _args in executor.calls] == ["file"]
    assert provider.calls == 2


def test_max_steps_stops_before_another_model_call(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FakeProvider(script=_script())
    executor = CountingExecutor()
    state = start_run(
        store=store,
        provider=provider,
        executor=executor,
        task="Create hello.txt",
        settings=replace(settings, max_steps=1),
    )
    assert state.status == "budget_exceeded"
    assert state.budget_reason == "max_steps"
    assert provider.calls == 1
    assert [name for name, _args in executor.calls] == ["file"]
    assert EventType.BUDGET_EXCEEDED in [
        event.type for event in store.load_events(UUID(str(state.run_id)))
    ]


def test_dollar_cap_records_the_response_and_skips_the_tool(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FakeProvider(
        script=(
            ScriptStep(
                tool_name="shell",
                arguments={"command": "printf hi"},
                input_tokens=10_000,
                output_tokens=1_000,
            ),
            ScriptStep(answer="hi"),
        )
    )
    # The worst case of the first call (request bytes plus max_output_tokens
    # at Haiku rates) is about $0.0008, under the cap, so the call is made.
    # The scripted response reports more input tokens than the request has
    # bytes, which no honest provider does; that is how this test gets a
    # recorded response over the cap.
    priced = replace(
        settings,
        provider="anthropic",
        model="claude-haiku-5-5",
        max_dollars=Decimal("0.001"),
    )
    executor = CountingExecutor()
    state = start_run(
        store=store,
        provider=provider,
        executor=executor,
        task="say hi",
        settings=priced,
    )
    assert state.status == "budget_exceeded"
    assert state.budget_reason == "max_dollars"
    assert executor.calls == []
    assert provider.calls == 1
    assert state.usage.estimated_cost_usd > priced.max_dollars


def test_a_call_that_could_cross_the_dollar_cap_is_refused_before_it_is_made(
    store: Store, settings: Settings
) -> None:
    provider = FakeProvider(script=_script())
    state = start_run(
        store=store,
        provider=provider,
        executor=CountingExecutor(),
        task="Create hello.txt",
        settings=replace(
            settings, provider="anthropic", model="claude-haiku-5-5", max_dollars=Decimal("0.0005")
        ),
    )
    assert state.status == "budget_exceeded"
    assert state.budget_reason == "max_dollars"
    assert provider.calls == 0
    budget = store.load_events(UUID(str(state.run_id)))[-1]
    assert budget.type is EventType.BUDGET_EXCEEDED
    assert Decimal(budget.payload["projected"]["cost_usd"]) > Decimal("0.0005")
    assert budget.payload["usage"]["estimated_cost_usd"] == "0"


def test_an_unpriced_model_fails_the_run_before_any_call(store: Store, settings: Settings) -> None:
    provider = FakeProvider(script=_script())
    state = start_run(
        store=store,
        provider=provider,
        executor=CountingExecutor(),
        task="Create hello.txt",
        settings=replace(settings, provider="openai", model="some-model"),
    )
    assert state.status == "failed"
    assert provider.calls == 0
    failed = store.load_events(UUID(str(state.run_id)))[-1]
    assert failed.payload["error_type"] == "price_unknown"
    assert "--price-in" in failed.payload["error"]


def test_zero_dollar_cap_does_not_call_the_model(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FakeProvider(script=_script())
    state = start_run(
        store=store,
        provider=provider,
        executor=CountingExecutor(),
        task="Create hello.txt",
        settings=replace(
            settings, provider="anthropic", model="claude-haiku-5-5", max_dollars=Decimal("0")
        ),
    )
    assert state.status == "budget_exceeded"
    assert state.budget_reason == "max_dollars"
    assert provider.calls == 0


def test_token_cap_stops_the_run(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FakeProvider(
        script=(
            ScriptStep(
                tool_name="shell",
                arguments={"command": "printf hi"},
                input_tokens=100,
                output_tokens=50,
            ),
        )
    )
    executor = CountingExecutor()
    state = start_run(
        store=store,
        provider=provider,
        executor=executor,
        task="say hi",
        settings=replace(settings, max_tokens=10),
    )
    assert state.status == "budget_exceeded"
    assert state.budget_reason == "max_tokens"
    assert executor.calls == []


def test_wall_clock_cap_stops_before_the_tool(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    clock = ManualClock()

    class Slow(FakeProvider):
        def complete(self, request):  # type: ignore[no-untyped-def]
            clock.now += 5
            return super().complete(request)

    executor = CountingExecutor()
    state = start_run(
        store=store,
        provider=Slow(script=_script()),
        executor=executor,
        task="Create hello.txt",
        settings=replace(settings, max_wall_seconds=1),
        clock=clock,
    )
    assert state.status == "budget_exceeded"
    assert state.budget_reason == "max_wall_seconds"
    assert executor.calls == []


class ManualClock(Clock):
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


def _only_run(store: Store) -> UUID:
    with connect(store.database_url) as conn:
        rows = conn.execute("SELECT id FROM runs").fetchall()
    assert len(rows) == 1
    run_id = rows[0]["id"]
    assert isinstance(run_id, UUID)
    return run_id
