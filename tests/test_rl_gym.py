"""The RL task gym: pinned, deterministic, and held-out tasks never reach training."""

from __future__ import annotations

import collections
import json
import shutil
from pathlib import Path

import pytest

from conductor.rl import gym
from conductor.rl.gym import (
    FAMILIES,
    GYM_DIR,
    SEEN_FAMILIES,
    SPLITS,
    UNSEEN_FAMILIES,
    Task,
    _call,
    drift,
    generate,
    load_split,
    training_tasks,
)

ALL = {split: load_split(split) for split in SPLITS}


def _key(task: Task) -> str:
    return task.id.rsplit("-", 1)[1]


def test_committed_files_are_the_pinned_seed() -> None:
    assert drift() == []
    assert generate() == generate()  # deterministic


def test_split_sizes() -> None:
    assert len(ALL["train"]) == gym.TRAIN_SIZE == 200
    assert len(ALL["heldout"]) == gym.HELDOUT_SIZE == 50
    assert len(ALL["heldout_unseen"]) == gym.UNSEEN_PER_FAMILY * len(UNSEEN_FAMILIES) == 30


def test_no_task_is_in_two_splits() -> None:
    for left in SPLITS:
        for right in SPLITS:
            if left >= right:
                continue
            a, b = ALL[left], ALL[right]
            assert {t.id for t in a}.isdisjoint({t.id for t in b}), (left, right)
            assert {_key(t) for t in a}.isdisjoint({_key(t) for t in b}), (left, right)
            assert {t.buggy_source for t in a}.isdisjoint({t.buggy_source for t in b})
    ids = [task.id for tasks in ALL.values() for task in tasks]
    assert len(ids) == len(set(ids))


def test_family_assignment() -> None:
    train_families = {t.family for t in ALL["train"]}
    assert train_families == set(SEEN_FAMILIES) and len(SEEN_FAMILIES) == 9
    assert train_families.isdisjoint(UNSEEN_FAMILIES)
    assert {t.family for t in ALL["heldout"]} == train_families
    assert {t.family for t in ALL["heldout_unseen"]} == set(UNSEEN_FAMILIES)


def test_heldout_is_stratified() -> None:
    families = collections.Counter(t.family for t in ALL["heldout"])
    assert max(families.values()) - min(families.values()) <= 1
    for family in SEEN_FAMILIES:
        bugs = {t.bug for t in ALL["heldout"] if t.family == family}
        variants = next(f for f in FAMILIES if f.name == family).bugs
        assert bugs == set(variants), family
    unseen = collections.Counter(t.family for t in ALL["heldout_unseen"])
    assert set(unseen.values()) == {gym.UNSEEN_PER_FAMILY}


def test_every_family_has_two_or_three_bug_variants() -> None:
    for family in FAMILIES:
        assert 2 <= len(family.bugs) <= 3, family.name
    used = {(t.family, t.bug) for tasks in ALL.values() for t in tasks}
    assert used == {(f.name, bug) for f in FAMILIES for bug in f.bugs}


def _copy(tmp_path: Path) -> Path:
    for split in SPLITS:
        shutil.copy(GYM_DIR / f"{split}.jsonl", tmp_path / f"{split}.jsonl")
    return tmp_path


def _append_to_train(directory: Path, row: dict[str, object]) -> None:
    row = {**row, "split": "train"}
    with (directory / "train.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


@pytest.mark.parametrize("source", ["heldout", "heldout_unseen"])
def test_training_refuses_a_leaked_heldout_task(tmp_path: Path, source: str) -> None:
    directory = _copy(tmp_path)
    leaked = json.loads((GYM_DIR / f"{source}.jsonl").read_text().splitlines()[0])
    _append_to_train(directory, leaked)
    with pytest.raises(ValueError, match="found in training"):
        training_tasks(directory)


def test_training_refuses_an_unseen_family_even_with_a_new_id(tmp_path: Path) -> None:
    directory = _copy(tmp_path)
    row = json.loads((GYM_DIR / "heldout_unseen.jsonl").read_text().splitlines()[0])
    row["id"] = row["id"] + "x"
    row["buggy_source"] = row["buggy_source"] + "\n"
    _append_to_train(directory, row)
    with pytest.raises(ValueError, match="found in training"):
        training_tasks(directory)


def test_load_split_rejects_a_mislabeled_row(tmp_path: Path) -> None:
    (tmp_path / "heldout.jsonl").write_text((GYM_DIR / "train.jsonl").read_text())
    with pytest.raises(ValueError, match="another split"):
        load_split("heldout", tmp_path)
    with pytest.raises(ValueError):
        load_split("validation")


@pytest.mark.parametrize("split", SPLITS)
def test_every_reference_passes_and_every_bug_shows(split: str) -> None:
    for task in ALL[split]:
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
