"""The agent loop.

Each iteration folds the log, then does one thing: run the next pending
tool, stop because a budget cap is already exceeded, ask the model, or
record the model's final answer. Nothing is remembered in this process that
is not also in the log. That is why `continue_run` can be a fresh process.

Model responses are written as two events in one transaction
(`ModelRequested` and `ModelResponded`). A crash cannot leave a request
without its response. The response cache is committed even earlier, inside
the provider wrapper, so a crash between the HTTP call and the event append
still does not pay twice.

Tool calls are different. The shell may already have run when the process
is killed, before `Observation` is committed. Resume will run that one tool
again. Observations that did commit are looked up by idempotency key and
are not run again. See docs/adr/0003-idempotency-keys.md.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from conductor.budget import budget_block_reason, projected_block_reason, worst_case
from conductor.chaos import maybe_chaos
from conductor.config import Settings
from conductor.events import Event, EventType, tool_idempotency_key
from conductor.fold import PendingTool, RunState, fold
from conductor.messages import ModelRequest, ModelResponse
from conductor.models.base import ModelProvider, ProviderError
from conductor.models.router import CachingProvider, request_cache_key
from conductor.models.timing import measure_model_work
from conductor.otel import add_metric, model_labels, observe_metric, span, step_span, tool_label
from conductor.pricing import PriceUnknown, estimate_cost_usd, override_price
from conductor.prompts import SYSTEM_PROMPT
from conductor.spend import REASON as SPEND_REASON
from conductor.spend import DailySpendGuard, daily_cap
from conductor.store import IdempotencyConflict, NewEvent, RunClosed, RunNotFound, Store
from conductor.tools.base import ToolContext, ToolResult, truncate
from conductor.tools.executor import ToolExecutor


class CrashRequested(Exception):
    """Stop on purpose after a committed step, leaving the log runnable.

    `conductor run --crash-after observation` raises this from a hook once a
    tool result is in Postgres. The run stays `running`. Resume folds the log
    and does not execute that tool again. This is not a failed run and it
    does not append `RunFailed`.
    """

    def __init__(self, message: str, run_id: UUID | None = None) -> None:
        super().__init__(message)
        self.run_id = run_id


@dataclass
class LoopHooks:
    """Test seams. Production passes none of these.

    A hook may raise `CrashRequested` to stop after a committed step. The
    CLI does that for `--crash-after`.

    `after_model_call` runs after the provider returns (and after the cache
    has stored the response) but before the events are appended. Raising
    there simulates a kill that must not be paid for twice.

    `before_observation_commit` runs after the tool has executed and before
    `ToolCalled` / `Observation` are committed. Raising there simulates a
    kill that will retry that one tool.

    `should_stop` is checked before each step. The worker sets it on SIGTERM
    or when it loses its lease. Returning True leaves the run `running` at a
    commit boundary so another process can continue it.
    """

    after_model_call: Callable[[ModelResponse], None] | None = None
    after_events: Callable[[Sequence[Event]], None] | None = None
    before_observation_commit: Callable[[], None] | None = None
    should_stop: Callable[[], bool] | None = None


class Clock:
    def monotonic(self) -> float:
        import time

        return time.monotonic()


def prepare_run(
    *,
    store: Store,
    task: str,
    settings: Settings,
    run_id: UUID | None = None,
    system_prompt: str = SYSTEM_PROMPT,
) -> UUID:
    """Commit `RunStarted` and return. The loop has not called the model yet."""

    run_id = run_id or uuid4()
    workspace = settings.workspace_root / str(run_id)
    workspace.mkdir(parents=True, exist_ok=True)
    store.create_run(
        run_id,
        task,
        str(workspace),
        settings.public_dict(),
        NewEvent(
            type=EventType.RUN_STARTED,
            payload={
                "run_id": str(run_id),
                "task": task,
                "provider": settings.provider,
                "model": settings.model,
                "workspace": str(workspace),
                "system": system_prompt,
                "budget": {
                    "max_dollars": str(settings.max_dollars),
                    "max_tokens": settings.max_tokens,
                    "max_wall_seconds": settings.max_wall_seconds,
                    "max_steps": settings.max_steps,
                },
                "temperature": settings.temperature,
                "max_output_tokens": settings.max_output_tokens,
                "thinking": settings.thinking,
                "effort": settings.effort,
                "cache_enabled": settings.cache_enabled,
                "cache_salt": settings.cache_salt,
                "base_url": settings.base_url,
                "price": settings.price_payload(),
                "response_schema": settings.response_schema,
            },
        ),
    )
    return run_id


def start_run(
    *,
    store: Store,
    provider: ModelProvider,
    executor: ToolExecutor,
    task: str,
    settings: Settings,
    hooks: LoopHooks | None = None,
    clock: Clock | None = None,
    run_id: UUID | None = None,
    environ: dict[str, str] | None = None,
) -> RunState:
    run_id = prepare_run(store=store, task=task, settings=settings, run_id=run_id)
    try:
        return continue_run(
            run_id,
            store=store,
            provider=provider,
            executor=executor,
            hooks=hooks,
            clock=clock,
            environ=environ,
        )
    except CrashRequested as exc:
        # The observation (or other committed step) is already in Postgres.
        # Attach the id so the CLI can print the log and the resume command.
        if exc.run_id is None:
            exc.run_id = run_id
        raise


def continue_run(
    run_id: UUID,
    *,
    store: Store,
    provider: ModelProvider,
    executor: ToolExecutor,
    hooks: LoopHooks | None = None,
    clock: Clock | None = None,
    environ: dict[str, str] | None = None,
) -> RunState:
    if store.get_run(run_id) is None:
        raise RunNotFound(str(run_id))
    clock = clock or Clock()
    env = os.environ if environ is None else environ
    cached = (
        provider
        if isinstance(provider, CachingProvider)
        else CachingProvider(
            provider,
            store,
            enabled=True,
        )
    )
    with span("conductor.run", run_id=str(run_id)) as current:
        try:
            state = _drive(run_id, store, cached, executor, clock, env, hooks)
        except RunClosed:
            # The API may close the run while a tool is in progress.
            state = fold(store.load_events(run_id))
        if current is not None:
            current.set_attributes(
                {
                    **model_labels(state.provider or "", state.model or ""),
                    "status": state.status,
                    "input_tokens": state.usage.input_tokens,
                    "output_tokens": state.usage.output_tokens,
                    "cost_usd": float(state.usage.estimated_cost_usd),
                }
            )
            if state.status in {"failed", "budget_exceeded"}:
                from opentelemetry.trace import StatusCode

                current.set_status(StatusCode.ERROR)
        return state


def _finish(store: Store, run_id: UUID, event: NewEvent) -> RunState:
    store.append(run_id, event)
    events = store.load_events(run_id)
    state = fold(events)
    first, last = events[0].created_at, events[-1].created_at
    labels = {"status": state.status}
    add_metric("runs", 1, labels)
    if first is not None and last is not None:
        observe_metric("run_duration", (last - first).total_seconds(), labels)
    return state


def _drive(
    run_id: UUID,
    store: Store,
    cached: ModelProvider,
    executor: ToolExecutor,
    clock: Clock,
    env: Mapping[str, str],
    hooks: LoopHooks | None,
) -> RunState:
    with store.run_lock(run_id):
        prepare = getattr(executor, "prepare", None)
        if callable(prepare):
            opening = fold(store.load_events(run_id))
            if opening.workspace:
                prepare(Path(opening.workspace), env)
        while True:
            state = fold(store.load_events(run_id))
            if state.status != "running" or (hooks and hooks.should_stop and hooks.should_stop()):
                return state
            if _ready_to_complete(state):
                return _finish(
                    store,
                    run_id,
                    NewEvent(
                        type=EventType.RUN_COMPLETED, payload={"answer": state.messages[-1].content}
                    ),
                )
            step = (
                state.pending_tools[0].step if state.pending_tools else state.usage.model_calls + 1
            )
            with step_span(str(run_id), step) as current:
                if not state.pending_tools:
                    terminal = _ask_model(run_id, store, state, cached, executor, clock, env, hooks)
                    if terminal is not None:
                        _mark_error(current)
                        return terminal
                    state = fold(store.load_events(run_id))
                while state.pending_tools:
                    if state.status != "running" or (
                        hooks and hooks.should_stop and hooks.should_stop()
                    ):
                        return state
                    reason = budget_block_reason(state, about_to="tool")
                    if reason is not None:
                        _mark_error(current)
                        return _append_budget(store, run_id, state, reason)
                    if _apply_tool(
                        store, run_id, state, state.pending_tools[0], executor, clock, env, hooks
                    ):
                        _mark_error(current)
                    state = fold(store.load_events(run_id))


def _mark_error(current: Any) -> None:
    if current is not None:
        from opentelemetry.trace import StatusCode

        current.set_status(StatusCode.ERROR)


def _ask_model(
    run_id: UUID,
    store: Store,
    state: RunState,
    cached: ModelProvider,
    executor: ToolExecutor,
    clock: Clock,
    env: Mapping[str, str],
    hooks: LoopHooks | None,
) -> RunState | None:
    # The run's own RunStarted decides whether this resume uses the cache.
    if isinstance(cached, CachingProvider):
        cached.enabled = state.cache_enabled
    reason = budget_block_reason(state, about_to="model")
    if reason is not None:
        return _append_budget(store, run_id, state, reason)
    request = _request_from_state(state, executor)
    guard: DailySpendGuard | None = None
    reservation: int | None = None
    if not (isinstance(cached, CachingProvider) and cached.would_hit(request)):
        try:
            projected_tokens, projected_cost = worst_case(
                request, _candidates(cached, state), override_price(state.price)
            )
        except PriceUnknown as exc:
            return _append_failed(store, run_id, str(exc), "price_unknown")
        reason = projected_block_reason(state, tokens=projected_tokens, cost_usd=projected_cost)
        if reason is not None:
            return _append_budget(
                store,
                run_id,
                state,
                reason,
                projection={"tokens": projected_tokens, "cost_usd": str(projected_cost)},
            )
        if projected_cost > 0:
            # Paid call: reserve its worst case against the node's daily cap.
            guard = DailySpendGuard(store, daily_cap(env))
            reservation = guard.reserve(run_id, projected_cost)
            if reservation is None:
                return _append_budget(
                    store,
                    run_id,
                    state,
                    SPEND_REASON,
                    projection={"tokens": projected_tokens, "cost_usd": str(projected_cost)},
                )

    step = state.usage.model_calls + 1
    labels = model_labels(request.provider, request.model)
    try:
        with span("conductor.model", run_id=str(run_id), step=step, **labels) as current:
            try:
                with measure_model_work(clock.monotonic) as timing:
                    response = cached.complete(request)
            except ProviderError as exc:
                if current is not None:
                    current.set_attribute("retry_attempt", exc.attempts)
                    add_metric("model_calls", 1, labels)
                    add_metric("model_retries", max(0, exc.attempts - 1), labels)
                raise
            events = _model_events(state, request, response, step, timing.duration_ms)
            if current is not None:
                _record_model(current, events[-1].payload)
    except ProviderError as exc:
        if guard is not None and reservation is not None and not exc.attempts:
            # Nothing was sent, so nothing was billed.
            guard.settle(reservation, Decimal(0))
        return _append_failed(store, run_id, str(exc), exc.error_type, attempts=exc.attempts)
    if guard is not None and reservation is not None:
        guard.settle(reservation, Decimal(str(events[-1].payload["usage"]["estimated_cost_usd"])))
    # The cache row is committed. A kill before the model events is a cache hit on resume.
    maybe_chaos("model", run_id)
    if hooks and hooks.after_model_call:
        hooks.after_model_call(response)
    stored = store.append_many(run_id, events)
    maybe_chaos("model-responded", run_id)
    if hooks and hooks.after_events:
        hooks.after_events(stored)
    return None


def _record_model(current: Any, payload: dict[str, Any]) -> None:
    labels = model_labels(payload["provider"], payload["model"])
    usage = payload["usage"]
    cached = payload["cached"]
    attempts = 0 if cached else payload["attempts"]
    current.set_attributes(
        {
            **labels,
            "input_tokens": usage["model_input_tokens"],
            "output_tokens": usage["model_output_tokens"],
            "cost_usd": float(usage["estimated_cost_usd"]),
            "cache_hit": cached,
            "retry_attempt": attempts,
        }
    )
    if payload["fallback_from"]:
        current.set_attribute(
            "fallback_from", model_labels(payload["fallback_from"], "")["provider"]
        )
    add_metric("model_calls", 1, labels)
    add_metric("tokens", usage["input_tokens"] + usage["output_tokens"], labels)
    add_metric("cost_usd", float(usage["estimated_cost_usd"]), labels)
    add_metric("cache_hits", int(cached), labels)
    add_metric("model_retries", max(0, attempts - 1), labels)


def _ready_to_complete(state: RunState) -> bool:
    if not state.messages:
        return False
    last = state.messages[-1]
    return last.role == "assistant" and not state.pending_tools


def _request_from_state(state: RunState, executor: ToolExecutor) -> ModelRequest:
    if state.provider is None or state.model is None:
        raise RuntimeError("running state is missing provider or model")
    return ModelRequest(
        provider=state.provider,
        model=state.model,
        system=state.system_prompt,
        messages=state.messages,
        tools=executor.specs(),
        temperature=state.temperature,
        max_output_tokens=state.max_output_tokens,
        thinking=state.thinking,
        effort=state.effort,
        cache_salt=state.cache_salt,
        response_schema=state.response_schema,
        base_url=state.base_url,
    )


def _candidates(provider: ModelProvider, state: RunState) -> tuple[tuple[str, str], ...]:
    found = getattr(provider, "candidates", None)
    if found:
        return tuple(found)
    return ((state.provider or "", state.model or ""),)


def _append_failed(
    store: Store,
    run_id: UUID,
    error: str,
    error_type: str,
    *,
    attempts: int | None = None,
) -> RunState:
    payload: dict[str, object] = {"error": error, "error_type": error_type}
    if attempts is not None:
        payload["attempts"] = attempts
    return _finish(store, run_id, NewEvent(type=EventType.RUN_FAILED, payload=payload))


def _model_events(
    state: RunState,
    request: ModelRequest,
    response: ModelResponse,
    step: int,
    duration_ms: int,
) -> list[NewEvent]:
    requested = state.provider or response.provider
    answered = response.provider or requested
    model = state.model or response.model
    override = override_price(state.price)
    answered_model = response.model or model
    if response.cached:
        billed_in = 0
        billed_out = 0
        cost = Decimal("0")
    else:
        billed_in = response.input_tokens
        billed_out = response.output_tokens
        cost = estimate_cost_usd(answered, answered_model, billed_in, billed_out, override=override)
    # `model_*` is the cost of the provider call that produced this response,
    # including when this step is replaying that call from the cache. The
    # billed fields stay zero on a hit so a rerun does not spend the cap.
    model_cost = estimate_cost_usd(
        answered, answered_model, response.input_tokens, response.output_tokens, override=override
    )
    usage = {
        "input_tokens": billed_in,
        "output_tokens": billed_out,
        "estimated_cost_usd": str(cost),
        "reported_input_tokens": response.input_tokens,
        "reported_output_tokens": response.output_tokens,
        "model_input_tokens": response.input_tokens,
        "model_output_tokens": response.output_tokens,
        "model_cost_usd": str(model_cost),
    }
    return [
        NewEvent(
            type=EventType.MODEL_REQUESTED,
            payload={
                "step": step,
                "model": model,
                "provider": requested,
                "cache_key": request_cache_key(request),
            },
        ),
        NewEvent(
            type=EventType.MODEL_RESPONDED,
            payload={
                "step": step,
                "content": response.content,
                "tool_calls": [
                    {"id": call.id, "name": call.name, "arguments": call.arguments}
                    for call in response.tool_calls
                ],
                "raw_content": [dict(block) for block in response.raw_content],
                "usage": usage,
                "model": response.model or model,
                "provider": answered,
                "fallback_from": response.fallback_from,
                "cached": response.cached,
                "duration_ms": duration_ms,
                "stop_reason": response.stop_reason,
                "attempts": response.attempts,
                "repaired": response.repaired,
            },
        ),
    ]


def _apply_tool(
    store: Store,
    run_id: UUID,
    state: RunState,
    pending: PendingTool,
    executor: ToolExecutor,
    clock: Clock,
    environ: Mapping[str, str],
    hooks: LoopHooks | None,
) -> bool:
    existing = store.find_observation(run_id, pending.idempotency_key)
    if existing is not None:
        return bool(existing.payload["is_error"])
    # Recompute so a bug that drifts the folded key fails loudly instead of
    # writing an observation the next fold will not attach to this call.
    expected = tool_idempotency_key(
        state.run_id or str(run_id),
        pending.step,
        pending.index,
        pending.call.name,
        pending.call.arguments,
    )
    if expected != pending.idempotency_key:
        raise RuntimeError("idempotency key on the folded tool does not match the formula")
    workspace = Path(state.workspace or ".")
    started = clock.monotonic()
    with span(
        "conductor.tool", run_id=str(run_id), step=pending.step, tool=tool_label(pending.call.name)
    ) as current:
        try:
            result = executor.execute(
                pending.call.name,
                dict(pending.call.arguments),
                ToolContext(workspace=workspace, environ=environ),
            )
        except Exception as exc:
            result = _tool_exception(exc, environ)
        if result.is_error:
            _mark_error(current)
    duration_ms = _elapsed_ms(clock, started)
    # The tool has run. ToolCalled and Observation are not committed yet.
    # A kill here retries this one tool. That is at-least-once.
    maybe_chaos("tool", run_id)
    if hooks and hooks.before_observation_commit:
        hooks.before_observation_commit()
    try:
        events = store.append_many(
            run_id,
            [
                NewEvent(
                    type=EventType.TOOL_CALLED,
                    payload={
                        "step": pending.step,
                        "index": pending.index,
                        "call_id": pending.call.id,
                        "name": pending.call.name,
                        "arguments": pending.call.arguments,
                        "idempotency_key": pending.idempotency_key,
                    },
                ),
                NewEvent(
                    type=EventType.OBSERVATION,
                    idempotency_key=pending.idempotency_key,
                    payload={
                        "step": pending.step,
                        "index": pending.index,
                        "call_id": pending.call.id,
                        "name": pending.call.name,
                        "arguments": pending.call.arguments,
                        "idempotency_key": pending.idempotency_key,
                        "output": result.output,
                        "is_error": result.is_error,
                        "duration_ms": duration_ms,
                        **(
                            {"egress": [dict(item) for item in result.egress]}
                            if result.egress
                            else {}
                        ),
                    },
                ),
            ],
        )
    except IdempotencyConflict:
        # Another worker committed this observation between our check and
        # our insert. The row is the result. Do not raise, and do not run
        # the tool again on the next iteration: the fold will see it.
        return result.is_error
    maybe_chaos("observation", run_id)
    if hooks and hooks.after_events:
        hooks.after_events(events)
    return result.is_error


def _tool_exception(exc: Exception, environ: Mapping[str, str]) -> ToolResult:
    detail = f"{type(exc).__name__}: {exc}"
    # Observations are sent to the model. Scrub host credentials before recording them.
    sensitive = ("_KEY", "_TOKEN", "_PASSWORD", "_SECRET", "_CREDENTIALS", "_HEADERS")
    values = {
        value
        for key, value in environ.items()
        if value and (key.upper().endswith(sensitive) or key.upper() == "DATABASE_URL")
    }
    for value in sorted(values, key=len, reverse=True):
        detail = detail.replace(value, "[redacted]")
    detail = detail.replace("\x00", "\\x00").encode("utf-8", errors="backslashreplace").decode()
    return ToolResult(output=truncate(detail), is_error=True)


def _append_budget(
    store: Store,
    run_id: UUID,
    state: RunState,
    reason: str,
    *,
    projection: dict[str, object] | None = None,
) -> RunState:
    usage = state.usage
    payload: dict[str, object] = {
        "reason": reason,
        "usage": {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "estimated_cost_usd": str(usage.estimated_cost_usd),
            "active_ms": usage.active_ms,
            "model_calls": usage.model_calls,
        },
    }
    if projection is not None:
        # The worst case of the call that was refused, not spending that happened.
        payload["projected"] = projection
    return _finish(store, run_id, NewEvent(type=EventType.BUDGET_EXCEEDED, payload=payload))


def _elapsed_ms(clock: Clock, started: float) -> int:
    return max(int((clock.monotonic() - started) * 1000), 0)
