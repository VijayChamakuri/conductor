"""`conductor worker` against Postgres, with the fake provider.

The worker-kill path with real processes and the TypeScript orchestrator is
`conductor chaos --mode worker` (tests/test_api_e2e.py when the API is up,
and the CI api job). Here a killed worker is a claim whose lease is never
renewed, followed by the orchestrator's requeue (tests.support.requeue_expired).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence

import pytest

from conductor import runqueue
from conductor.config import Settings
from conductor.events import Event, EventType
from conductor.fold import fold
from conductor.loop import CrashRequested, LoopHooks, prepare_run
from conductor.replay import verify_log
from conductor.session import drive_run
from conductor.store import NewEvent, Store
from conductor.worker import Worker, WorkerOptions
from tests.support import CountingExecutor, SlowExecutor, expire_lease, requeue_expired


def _start(worker: Worker) -> threading.Thread:
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    return thread


def _wait_for(predicate, timeout: float = 20.0) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def _job_state(store: Store, job_id: int) -> str:
    row = runqueue.get_job(store, job_id)
    assert row is not None
    return str(row["state"])


def _options(worker_id: str, **overrides: object) -> WorkerOptions:
    values: dict[str, object] = {
        "worker_id": worker_id,
        "concurrency": 2,
        "lease_seconds": 3.0,
        "poll_seconds": 0.05,
    }
    values.update(overrides)
    return WorkerOptions(**values)  # type: ignore[arg-type]


def test_a_worker_drives_queued_runs_to_completion(store: Store, settings: Settings) -> None:
    runs = [prepare_run(store=store, task="Create hello.txt", settings=settings) for _ in range(3)]
    jobs = [runqueue.enqueue_run(store, run_id) for run_id in runs]
    worker = Worker(store, settings, _options("w1"), log=False)
    thread = _start(worker)
    try:
        _wait_for(lambda: all(_job_state(store, job) == "succeeded" for job in jobs))
    finally:
        worker.stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    for run_id in runs:
        events = store.load_events(run_id)
        assert fold(events).status == "completed"
        assert verify_log(events) == []
        written = settings.workspace_root / str(run_id) / "hello.txt"
        assert written.read_text(encoding="utf-8") == "hello from conductor\n"


def test_a_dead_workers_job_is_finished_by_another_with_no_lost_or_repeated_step(
    store: Store, settings: Settings
) -> None:
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    job_id = runqueue.enqueue_run(store, run_id)
    victim = runqueue.claim(store, "victim#0", 3.0)
    assert victim is not None

    # The victim commits the tool's observation, then dies: no heartbeat, no
    # outcome, the lease is left to run out.
    def die_after_observation(events: Sequence[Event]) -> None:
        if any(event.type is EventType.OBSERVATION for event in events):
            raise CrashRequested("killed")

    first = CountingExecutor()
    with pytest.raises(CrashRequested):
        drive_run(
            store,
            run_id,
            settings,
            hooks=LoopHooks(after_events=die_after_observation),
            executor=first,
        )
    assert [name for name, _ in first.calls] == ["file"]

    expire_lease(store.database_url, job_id)
    assert requeue_expired(store.database_url) == [(job_id, "queued")]

    second = CountingExecutor()
    worker = Worker(store, settings, _options("rescuer"), log=False, executor=second)
    thread = _start(worker)
    try:
        _wait_for(lambda: _job_state(store, job_id) == "succeeded")
    finally:
        worker.stop.set()
        thread.join(timeout=10)

    assert second.calls == []
    events = store.load_events(run_id)
    assert verify_log(events) == []
    assert fold(events).status == "completed"
    assert sum(1 for event in events if event.type is EventType.OBSERVATION) == 1
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert row["attempts"] == 2


def test_stop_releases_the_job_at_a_step_boundary(store: Store, settings: Settings) -> None:
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    job_id = runqueue.enqueue_run(store, run_id)
    slow = SlowExecutor()
    worker = Worker(store, settings, _options("w1", concurrency=1), log=False, executor=slow)
    thread = _start(worker)
    try:
        assert slow.entered.wait(timeout=20)
        worker.stop.set()
        slow.release.set()
        thread.join(timeout=20)
    finally:
        slow.release.set()
        worker.stop.set()
    assert not thread.is_alive()
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert (row["state"], row["attempts"], row["lease_owner"]) == ("queued", 0, None)
    # The tool that was running finished and committed; nothing after it ran.
    state = fold(store.load_events(run_id))
    assert state.status == "running"
    assert len(state.completed_tools) == 1


def test_a_lost_lease_changes_nothing_and_the_requeued_job_still_finishes_once(
    store: Store, settings: Settings
) -> None:
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    job_id = runqueue.enqueue_run(store, run_id)
    slow = SlowExecutor()
    options = _options("w1", concurrency=1, lease_seconds=0.6)
    worker = Worker(store, settings, options, log=False, executor=slow)
    thread = _start(worker)
    try:
        assert slow.entered.wait(timeout=20)
        # The orchestrator decided this worker was gone while it sat in a tool.
        expire_lease(store.database_url, job_id)
        requeue_expired(store.database_url)
        time.sleep(0.5)
        slow.release.set()
        # The stale attempt records no outcome. The requeued job is claimed
        # again (here by the same worker) and finishes from the log.
        _wait_for(lambda: _job_state(store, job_id) == "succeeded")
    finally:
        slow.release.set()
        worker.stop.set()
        thread.join(timeout=20)
    assert worker.finished == [(job_id, "lost"), (job_id, "succeeded")]
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert row["attempts"] == 2
    events = store.load_events(run_id)
    assert verify_log(events) == []
    assert sum(1 for event in events if event.type is EventType.OBSERVATION) == 1


def test_cancel_mid_tool_closes_the_run_and_the_worker_leaves_the_job_canceled(
    store: Store, settings: Settings
) -> None:
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    job_id = runqueue.enqueue_run(store, run_id)
    slow = SlowExecutor()
    worker = Worker(store, settings, _options("w1", concurrency=1), log=False, executor=slow)
    thread = _start(worker)
    try:
        assert slow.entered.wait(timeout=20)
        # What POST /runs/:id/cancel writes (api/src/runs.ts cancelRun).
        store.append(run_id, NewEvent(type=EventType.RUN_FAILED, payload={"error": "canceled"}))
        with store._connection() as conn:
            conn.execute(
                "UPDATE run_jobs SET state = 'canceled', lease_owner = NULL, "
                "lease_expires_at = NULL WHERE id = %s",
                (job_id,),
            )
        slow.release.set()
        _wait_for(lambda: worker.finished != [])
    finally:
        slow.release.set()
        worker.stop.set()
        thread.join(timeout=20)
    events = store.load_events(run_id)
    assert events[-1].type is EventType.RUN_FAILED
    assert fold(events).status == "failed"
    assert _job_state(store, job_id) == "canceled"


def test_options_refuse_a_heartbeat_slower_than_the_lease(store: Store, settings: Settings) -> None:
    with pytest.raises(ValueError):
        Worker(store, settings, _options("w1", lease_seconds=1.0, heartbeat_seconds=2.0))


def test_a_run_without_run_started_fails_the_job_at_once(store: Store, settings: Settings) -> None:
    from uuid import uuid4

    run_id = uuid4()
    with store._connection() as conn:
        conn.execute(
            "INSERT INTO runs (id, task, status, workspace_dir, config) "
            "VALUES (%s, 'broken', 'running', '/tmp/none', '{}')",
            (run_id,),
        )
    job_id = runqueue.enqueue_run(store, run_id, max_attempts=3)
    worker = Worker(store, settings, _options("w1", concurrency=1), log=False)
    thread = _start(worker)
    try:
        _wait_for(lambda: worker.finished != [])
    finally:
        worker.stop.set()
        thread.join(timeout=10)
    assert worker.finished == [(job_id, "failed")]
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert (row["state"], row["attempts"]) == ("failed", 1)
    assert "RunNotStarted" in str(row["last_error"])


def test_a_missing_run_is_not_retried(
    store: Store, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conductor import worker as worker_module
    from conductor.store import RunNotFound

    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    job_id = runqueue.enqueue_run(store, run_id, max_attempts=3)

    def vanished(*_args: object, **_kwargs: object) -> None:
        raise RunNotFound(str(run_id))

    monkeypatch.setattr(worker_module, "drive_run", vanished)
    worker = Worker(store, settings, _options("w1", concurrency=1), log=False)
    thread = _start(worker)
    try:
        _wait_for(lambda: worker.finished != [])
    finally:
        worker.stop.set()
        thread.join(timeout=10)
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert (row["state"], row["attempts"]) == ("failed", 1)
    assert "RunNotFound" in str(row["last_error"])
