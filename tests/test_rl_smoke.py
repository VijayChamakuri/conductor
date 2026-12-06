"""The $0 smoke: a tiny random model through GRPO + LoRA, held-out eval, and export.

Needs the `rl` extra (the CI `rl-smoke` job installs it with CPU torch).
It proves the pipeline runs. A random model's rewards say nothing about learning.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("trl")
pq = pytest.importorskip("pyarrow.parquet")

from conductor.config import Settings  # noqa: E402
from conductor.rl.smoke import SMOKE_HELDOUT, run_smoke  # noqa: E402
from conductor.store import Store  # noqa: E402
from conductor.tools.executor import LocalExecutor  # noqa: E402


def test_smoke_trains_saves_evaluates_and_exports(
    store: Store, settings: Settings, tmp_path: Path
) -> None:
    summary = run_smoke(tmp_path, LocalExecutor(), git_sha="smoke", store=store, settings=settings)
    train = summary["train"]
    assert train["steps"] >= 2
    assert train["steps_per_minute"] and train["steps_per_minute"] > 0
    adapter = Path(train["adapter_dir"])
    assert (adapter / "adapter_config.json").is_file()
    assert any(adapter.glob("adapter_model.*"))
    evaluated = json.loads(Path(summary["eval_json"]).read_text())
    assert set(evaluated["sets"]) == {"heldout", "heldout_unseen"}
    for scored in evaluated["sets"].values():
        assert scored["tasks"] == SMOKE_HELDOUT == 5
        assert set(scored["variants"]) == {"base", "adapter"}
        assert "adapter_minus_base" in scored
    assert train["scored_completions"] == train["completions_per_step"] * train["steps"]
    table = pq.read_table(summary["parquet"])
    phases = table.column("phase").to_pylist()
    assert phases.count("train") == train["completions_per_step"] * train["steps"]
    assert phases.count("eval") == 2 * 5 * 2 * evaluated["k"]
    assert set(table.column("split").to_pylist()) == {"train", "heldout", "heldout_unseen"}
    rows = table.to_pylist()
    trained = {row["task_id"] for row in rows if row["phase"] == "train"}
    evaluated_ids = {row["task_id"] for row in rows if row["phase"] == "eval"}
    assert trained.isdisjoint(evaluated_ids)
