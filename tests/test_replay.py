from uuid import UUID

from conductor.events import Event, EventType
from conductor.loop import prepare_run, start_run
from conductor.models.fake import FakeProvider
from conductor.replay import verify_log
from conductor.store import Store
from conductor.tools.executor import LocalExecutor


def test_replay_accepts_a_finished_fake_run(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    state = start_run(
        store=store,
        provider=FakeProvider(),
        executor=LocalExecutor(),
        task="Create hello.txt",
        settings=settings,
    )
    assert state.status == "completed"
    assert state.run_id is not None
    problems = verify_log(store.load_events(UUID(str(state.run_id))))
    assert problems == []


def test_replay_rejects_a_duplicate_observation() -> None:
    events = [
        Event(seq=1, type=EventType.RUN_STARTED, payload={}),
        Event(seq=1, type=EventType.RUN_STARTED, payload={}),
    ]
    problems = verify_log(events)
    assert any("seq" in problem for problem in problems)


def test_prepare_run_replays_as_running(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    assert verify_log(store.load_events(run_id)) == []
