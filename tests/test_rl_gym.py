"""The RL task gym: pinned, deterministic, and held-out tasks never reach training."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from conductor.rl import gym
from conductor.rl.gym import GYM_DIR, GYM_SEED, Task, _call, generate, load_split, training_tasks


def _key(task: Task) -> str:
    return task.id.split("-", 1)[1]


def test_committed_files_are_the_pinned_seed() -> None:
    expected = generate(GYM_SEED)
    for split, tasks in expected.items():
        text = "".join(task.to_json() + "\n" for task in tasks)
        assert (GYM_DIR / f"{split}.jsonl").read_text(encoding="utf-8") == text
    assert generate(GYM_SEED) == expected  # deterministic


def test_split_sizes_and_unique_ids() -> None:
    train, heldout = load_split("train"), load_split("heldout")
    assert (len(train), len(heldout)) == (gym.TRAIN_SIZE, gym.HELDOUT_SIZE) == (200, 50)
    ids = [task.id for task in train + heldout]
    assert len(ids) == len(set(ids))


def test_heldout_tasks_never_reach_training() -> None:
    train, heldout = training_tasks(), load_split("heldout")
    assert {t.id for t in train}.isdisjoint({t.id for t in heldout})
    assert {_key(t) for t in train}.isdisjoint({_key(t) for t in heldout})
    assert {t.buggy_source for t in train}.isdisjoint({t.buggy_source for t in heldout})
    assert all(task.split == "train" for task in train)


def test_training_refuses_a_split_with_a_leaked_heldout_task(tmp_path: Path) -> None:
    shutil.copy(GYM_DIR / "heldout.jsonl", tmp_path / "heldout.jsonl")
    leaked = json.loads((GYM_DIR / "heldout.jsonl").read_text().splitlines()[0])
    leaked["split"] = "train"
    train_text = (GYM_DIR / "train.jsonl").read_text() + json.dumps(leaked) + "\n"
    (tmp_path / "train.jsonl").write_text(train_text)
    with pytest.raises(ValueError, match="held-out tasks found"):
        training_tasks(tmp_path)


def test_load_split_rejects_a_mislabeled_row(tmp_path: Path) -> None:
    (tmp_path / "heldout.jsonl").write_text((GYM_DIR / "train.jsonl").read_text())
    with pytest.raises(ValueError, match="another split"):
        load_split("heldout", tmp_path)
    with pytest.raises(ValueError):
        load_split("validation")


@pytest.mark.parametrize("split", ["train", "heldout"])
def test_every_reference_passes_and_every_bug_shows(split: str) -> None:
    for task in load_split(split):
        for test in task.tests:
            assert _call(task.reference_source, task.entry_point, test["args"]) == test["expected"]
        failures = 0
        for test in task.tests:
            try:
                failures += (
                    _call(task.buggy_source, task.entry_point, test["args"]) != test["expected"]
                )
            except Exception:
                failures += 1
        assert failures, task.id
        assert task.buggy_source in task.prompt
        assert task.reference_source not in task.prompt
        assert "expected" not in task.prompt
