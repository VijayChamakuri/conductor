"""Check the published M7b results against the archived run data."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evals" / "rl" / "m7b"
SETS = {"heldout": "Seen families", "heldout_unseen": "Unseen families"}


def test_committed_results_report_only_separate_heldout_sets() -> None:
    summary = json.loads((RESULTS / "summary.json").read_text(encoding="utf-8"))
    scores = json.loads((RESULTS / "eval.json").read_text(encoding="utf-8"))
    assert set(summary["sets"]) == set(scores["sets"]) == SETS.keys()

    for split in SETS:
        result = summary["sets"][split]
        recorded = scores["sets"][split]
        assert result == {
            "base_pass_at_1": recorded["variants"]["base"]["pass_at_1"],
            "adapter_pass_at_1": recorded["variants"]["adapter"]["pass_at_1"],
            "adapter_minus_base": recorded["adapter_minus_base"],
        }


@pytest.mark.parametrize(
    ("path", "start"),
    [
        ("AGENTS.md", "| RL gain |"),
        ("README.md", "- **RL gym (M7b done).**"),
        ("CHANGELOG.md", "- M7b GPU run results."),
        ("evals/README.md", "M7b used separate held-out sets"),
    ],
)
def test_rl_headline_matches_the_committed_json(path: str, start: str) -> None:
    summary = json.loads((RESULTS / "summary.json").read_text(encoding="utf-8"))
    scores = json.loads((RESULTS / "eval.json").read_text(encoding="utf-8"))
    (line,) = [
        line
        for line in (ROOT / path).read_text(encoding="utf-8").splitlines()
        if line.startswith(start)
    ]
    percentages = []
    for split, label in SETS.items():
        result = summary["sets"][split]
        gain = result["adapter_minus_base"]
        base = f"{result['base_pass_at_1']:.1%}"
        adapter = f"{result['adapter_pass_at_1']:.1%}"
        mean = f"{gain['mean'] * 100:+.1f}"
        lower, upper = (f"{bound * 100:.1f}" for bound in gain["ci_95"])
        tasks, k = scores["sets"][split]["tasks"], scores["sets"][split]["k"]
        assert (
            f"{label} ({tasks} tasks \N{MULTIPLICATION SIGN} {k} samples), {base} → {adapter}, "
            f"gain {mean} points (95% CI {lower} to {upper} points)" in line
        )
        percentages.extend([base, adapter, "95%"])

    assert re.findall(r"[+-]?\d+(?:\.\d+)?%", line) == percentages


@pytest.mark.parametrize(
    ("path", "start"),
    [
        ("docs/rl.md", "### Results"),
        ("docs/benchmarks.md", "## M7b RL results"),
        ("docs/adr/0016-m7b-results.md", "## Decision and result"),
    ],
)
def test_rl_results_table_matches_the_committed_json(path: str, start: str) -> None:
    summary = json.loads((RESULTS / "summary.json").read_text(encoding="utf-8"))
    scores = json.loads((RESULTS / "eval.json").read_text(encoding="utf-8"))
    doc = (ROOT / path).read_text(encoding="utf-8")
    _, heading, remainder = doc.partition(f"{start}\n")
    assert heading
    section = remainder.split("\n#", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("|")]

    assert rows[:2] == [
        "| Held-out set | Per model | Base pass@1 | Adapter pass@1 | Gain, points (95% CI) |",
        "| --- | --- | --- | --- | --- |",
    ]
    expected = []
    for split, label in SETS.items():
        result = summary["sets"][split]
        gain = result["adapter_minus_base"]
        tasks, k = scores["sets"][split]["tasks"], scores["sets"][split]["k"]
        lower, upper = (f"{bound * 100:.1f}" for bound in gain["ci_95"])
        expected.append(
            f"| {label} (`{split}`) | {tasks} tasks \N{MULTIPLICATION SIGN} {k} samples | "
            f"{result['base_pass_at_1']:.1%} | {result['adapter_pass_at_1']:.1%} | "
            f"{gain['mean'] * 100:+.1f} [{lower}, {upper}] |"
        )

    assert rows[2:] == expected
