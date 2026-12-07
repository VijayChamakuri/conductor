"""The global daily spend guard (ADR 0018, `conductor.spend`)."""

from __future__ import annotations

import threading
from dataclasses import replace
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from conductor.config import ConfigError, Settings
from conductor.events import EventType
from conductor.loop import prepare_run, start_run
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.spend import DEFAULT_DAILY_CAP_USD, DailySpendGuard, daily_cap, utc_today
from conductor.store import Store
from conductor.tools.executor import LocalExecutor

ANSWER = (ScriptStep(answer="done"),)


def _priced(settings: Settings) -> Settings:
    # The scripted fake answers, but the run is labelled as a priced
    # openai_compat model, so the guard treats every call as paid exactly as
    # it would for a real provider. No network call is made. The cache is off
    # so racing runs cannot share one response.
    return replace(
        settings,
        provider="openai_compat",
        model="stub-model",
        price_in=Decimal("1"),
        price_out=Decimal("1"),
        cache_enabled=False,
    )


def _run_ids(store: Store, settings: Settings, n: int) -> list[UUID]:
    return [prepare_run(store=store, task=f"task {i}", settings=settings) for i in range(n)]


def test_cap_parsing() -> None:
    assert daily_cap({}) == DEFAULT_DAILY_CAP_USD == Decimal("1.00")
    assert daily_cap({"CONDUCTOR_DAILY_SPEND_CAP_USD": "2.50"}) == Decimal("2.50")
    for bad in ("-1", "lots", "NaN"):
        with pytest.raises(ConfigError):
            daily_cap({"CONDUCTOR_DAILY_SPEND_CAP_USD": bad})


def test_reservations_count_until_settled(store: Store, settings: Settings) -> None:
    (run_id,) = _run_ids(store, settings, 1)
    guard = DailySpendGuard(store, Decimal("1.00"))
    first = guard.reserve(run_id, Decimal("0.60"))
    assert first is not None
    # The open reservation counts its ceiling, so a second one cannot fit.
    assert guard.reserve(run_id, Decimal("0.60")) is None
    guard.settle(first, Decimal("0.10"))
    assert guard.committed_today() == Decimal("0.10")
    assert guard.reserve(run_id, Decimal("0.60")) is not None
    assert guard.committed_today() == Decimal("0.70")


def test_spend_on_another_day_does_not_count(store: Store, settings: Settings) -> None:
    (run_id,) = _run_ids(store, settings, 1)
    yesterday = DailySpendGuard(
        store, Decimal("1.00"), today=lambda: utc_today().replace(year=2000)
    )
    assert yesterday.reserve(run_id, Decimal("1.00")) is not None
    assert DailySpendGuard(store, Decimal("1.00")).reserve(run_id, Decimal("1.00")) is not None


def test_racing_reservations_never_cross_the_cap(store: Store, settings: Settings) -> None:
    run_ids = _run_ids(store, settings, 8)
    guard = DailySpendGuard(store, Decimal("1.00"))
    start = threading.Barrier(len(run_ids))
    granted: list[int | None] = []
    lock = threading.Lock()

    def take(run_id: UUID) -> None:
        # Each thread has its own connection (Store keeps one per thread).
        start.wait()
        result = guard.reserve(run_id, Decimal("0.30"))
        with lock:
            granted.append(result)

    threads = [threading.Thread(target=take, args=(run_id,)) for run_id in run_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(1 for g in granted if g is not None) == 3
    assert guard.committed_today() == Decimal("0.90")


def test_a_paid_run_over_the_cap_ends_with_a_budget_reason(
    store: Store, settings: Settings
) -> None:
    priced = _priced(settings)
    (earlier,) = _run_ids(store, settings, 1)
    spent = DailySpendGuard(store, Decimal("1.00"))
    reservation = spent.reserve(earlier, Decimal("1.00"))
    assert reservation is not None
    spent.settle(reservation, Decimal("1.00"))

    provider = FakeProvider(script=ANSWER)
    state = start_run(
        store=store,
        provider=provider,
        executor=LocalExecutor(),
        task="say done",
        settings=priced,
        environ={"CONDUCTOR_DAILY_SPEND_CAP_USD": "1.00"},
    )
    assert state.status == "budget_exceeded"
    assert state.budget_reason == "daily_spend_cap"
    assert provider.calls == 0
    events = store.load_events(UUID(str(state.run_id)))
    assert EventType.MODEL_RESPONDED not in {event.type for event in events}
    assert events[-1].payload["reason"] == "daily_spend_cap"


def test_a_paid_run_under_the_cap_settles_its_billed_cost(store: Store, settings: Settings) -> None:
    state = start_run(
        store=store,
        provider=FakeProvider(script=ANSWER),
        executor=LocalExecutor(),
        task="say done",
        settings=_priced(settings),
        environ={"CONDUCTOR_DAILY_SPEND_CAP_USD": "1.00"},
    )
    assert state.status == "completed"
    with store._connection() as conn:
        rows = conn.execute("SELECT ceiling_usd, cost_usd FROM spend_ledger").fetchall()
    assert len(rows) == 1
    assert rows[0]["cost_usd"] == state.usage.estimated_cost_usd > 0
    assert rows[0]["ceiling_usd"] >= rows[0]["cost_usd"]


def test_free_calls_do_not_touch_the_ledger(store: Store, settings: Settings) -> None:
    state = start_run(
        store=store,
        provider=FakeProvider(script=ANSWER),
        executor=LocalExecutor(),
        task="say done",
        settings=settings,
        environ={"CONDUCTOR_DAILY_SPEND_CAP_USD": "0"},
    )
    assert state.status == "completed"
    assert DailySpendGuard(store, Decimal("0")).committed_today() == 0


def test_concurrent_runs_racing_at_the_cap(store: Store, settings: Settings) -> None:
    priced = _priced(settings)
    # Measure one call's worst-case reservation, then leave room for 1.5 of them.
    probe = start_run(
        store=store,
        provider=FakeProvider(script=ANSWER),
        executor=LocalExecutor(),
        task="say done",
        settings=priced,
        environ={"CONDUCTOR_DAILY_SPEND_CAP_USD": "100"},
    )
    with store._connection() as conn:
        ceiling = conn.execute("SELECT ceiling_usd FROM spend_ledger").fetchone()["ceiling_usd"]
        conn.execute("DELETE FROM spend_ledger")
    cap = ceiling * Decimal("1.5")
    assert probe.status == "completed"

    start = threading.Barrier(2)
    states = []
    lock = threading.Lock()

    def run() -> None:
        start.wait()
        state = start_run(
            store=Store(settings.database_url),
            provider=FakeProvider(script=ANSWER),
            executor=LocalExecutor(),
            task="say done",
            settings=priced,
            run_id=uuid4(),
            environ={"CONDUCTOR_DAILY_SPEND_CAP_USD": str(cap)},
        )
        with lock:
            states.append(state)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(state.status for state in states) == ["budget_exceeded", "completed"]
    refused = next(state for state in states if state.status == "budget_exceeded")
    assert refused.budget_reason == "daily_spend_cap"
    assert DailySpendGuard(store, cap).committed_today() <= cap
