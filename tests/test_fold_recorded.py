"""Fold properties on recorded runs, not generated ones.

tests/test_fold.py generates synthetic logs. These logs come out of the real
loop and Postgres: every core eval task without a fixture server, driven by
its gold script. Hypothesis picks the split points.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from conductor.config import Settings
from conductor.eval.runner import _copy_fixtures
from conductor.eval.scripted import scripted_provider
from conductor.events import Event
from conductor.fold import fold, fold_onto, replay
from conductor.loop import continue_run, prepare_run
from conductor.replay_suite import replay_tasks, state_hash
from conductor.store import Store
from conductor.tools.executor import LocalExecutor


@pytest.fixture(scope="module")
def recorded(
    database_url: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[list[list[Event]]]:
    store = Store(database_url)
    store.reset_for_tests()
    root: Path = tmp_path_factory.mktemp("recorded")
    base = Settings.from_env(
        {
            "DATABASE_URL": database_url,
            "CONDUCTOR_PROVIDER": "fake",
            "CONDUCTOR_MODEL": "fake-model",
        }
    )
    logs: list[list[Event]] = []
    for task in replay_tasks():
        salted = replace(
            base, workspace_root=root, cache_salt=f"recorded:{task.id}", max_steps=task.max_steps
        )
        run_id: UUID = prepare_run(store=store, task=task.prompt, settings=salted)
        _copy_fixtures(task, root / str(run_id))
        state = continue_run(
            run_id, store=store, provider=scripted_provider(task), executor=LocalExecutor()
        )
        assert state.status == "completed", task.id
        logs.append(store.load_events(run_id))
    yield logs
    store.reset_for_tests()


_CHECKS = settings(
    max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)


@_CHECKS
@given(data=st.data())
def test_folding_a_prefix_then_the_rest_equals_folding_the_whole_log(
    recorded: list[list[Event]], data: st.DataObject
) -> None:
    events = data.draw(st.sampled_from(recorded))
    k = data.draw(st.integers(min_value=0, max_value=len(events)))
    assert fold_onto(fold(events[:k]), events[k:]) == fold(events)


@_CHECKS
@given(data=st.data())
def test_replaying_any_prefix_reproduces_the_folded_state(
    recorded: list[list[Event]], data: st.DataObject
) -> None:
    events = data.draw(st.sampled_from(recorded))
    k = data.draw(st.integers(min_value=0, max_value=len(events)))
    prefix = events[:k]
    assert replay(prefix) == fold(prefix)
    assert state_hash(replay(prefix)) == state_hash(fold(prefix))


@_CHECKS
@given(data=st.data())
def test_any_three_way_split_folds_to_the_same_state(
    recorded: list[list[Event]], data: st.DataObject
) -> None:
    events = data.draw(st.sampled_from(recorded))
    a = data.draw(st.integers(min_value=0, max_value=len(events)))
    b = data.draw(st.integers(min_value=a, max_value=len(events)))
    stepped = fold_onto(fold_onto(fold(events[:a]), events[a:b]), events[b:])
    assert stepped == fold(events)


def test_the_recorded_set_is_not_trivial(recorded: list[list[Event]]) -> None:
    assert len(recorded) >= 10
    assert all(len(events) >= 5 for events in recorded)
