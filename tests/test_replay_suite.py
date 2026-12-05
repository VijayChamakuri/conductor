from __future__ import annotations

import json
from pathlib import Path

from conductor.config import Settings
from conductor.fold import RunState, fold
from conductor.replay_suite import run_replay_suite, state_hash
from conductor.store import Store


def test_replay_suite_finds_every_recorded_run_identical(
    store: Store, settings: Settings, tmp_path: Path
) -> None:
    summary = run_replay_suite(store, settings, n=6, results_dir=tmp_path)
    assert (summary["n"], summary["identical"]) == (6, 6)
    written = json.loads(Path(summary["json_path"]).read_text(encoding="utf-8"))
    assert written["schema"] == "conductor.replay_determinism/v1"
    assert all(run["identical"] and not run["split_mismatches"] for run in written["runs"])


def test_state_hash_sees_a_one_field_difference() -> None:
    assert state_hash(RunState()) == state_hash(fold([]))
    assert state_hash(RunState()) != state_hash(RunState(last_seq=1))
