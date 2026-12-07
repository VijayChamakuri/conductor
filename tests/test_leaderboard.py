"""Every number on the leaderboard page comes from committed eval JSON (ADR 0018)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from conductor.leaderboard import PAGE, RL_EVAL, RL_SETS, RL_SUMMARY, ROOT, SWEBENCH, build

NUMBER = re.compile(r"[+-]?\d{1,3}(?:,\d{3})+|[+-]?\d+(?:\.\d+)?")


def _text_and_code(page: str) -> tuple[str, list[str]]:
    page = re.sub(r"<style>.*?</style>", " ", page, flags=re.S)
    page = re.sub(r'href="[^"]*"', " ", page)
    codes = re.findall(r"<code>(.*?)</code>", page)
    page = re.sub(r"<code>.*?</code>", " ", page)
    return re.sub(r"<[^>]+>", " ", page), codes


def _expected() -> tuple[list[str], set[str], set[str]]:
    swe = json.loads(SWEBENCH.read_text())
    summary = json.loads(RL_SUMMARY.read_text())
    scores = json.loads(RL_EVAL.read_text())
    numbers: list[str] = []
    codes = {"pass@1", "scripts/leaderboard.py", "evals/swebench-lite-20.json", "evals/rl/m7b/"}
    swe_boot = swe["bootstrap"]
    numbers += [f"{swe_boot['resamples']:,}", str(swe_boot["seed"])]
    for model in sorted(swe["models"].values(), key=lambda m: -m["mean_pass_at_1"]):
        codes.add(model["model"])
        low, high = model["ci_95"]
        numbers += [
            f"{model['mean_pass_at_1'] * 100:.1f}",
            f"{low * 100:.1f}",
            f"{high * 100:.1f}",
            str(len(swe["instance_ids"])),
            str(len(swe["seeds"])),
            f"{float(model['total_cost_usd']):.2f}",
        ]
    gain_boot = summary["sets"]["heldout"]["adapter_minus_base"]
    numbers += [f"{gain_boot['resamples']:,}", str(gain_boot["seed"])]
    codes.add(scores["sets"]["heldout"]["variants"]["base"]["model"])
    for split in RL_SETS:
        result = summary["sets"][split]
        recorded = scores["sets"][split]
        gain = result["adapter_minus_base"]
        numbers += [
            str(recorded["tasks"]),
            str(recorded["k"]),
            f"{result['base_pass_at_1'] * 100:.1f}",
            f"{result['adapter_pass_at_1'] * 100:.1f}",
            f"{gain['mean'] * 100:+.1f}",
            f"{gain['ci_95'][0] * 100:.1f}",
            f"{gain['ci_95'][1] * 100:.1f}",
        ]
    # The CI level is a label, not a result.
    labels = {"95"}
    return numbers, codes, labels


def test_the_committed_page_is_current() -> None:
    assert PAGE.read_text(encoding="utf-8") == build()
    script = ROOT / "scripts" / "leaderboard.py"
    check = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def test_every_number_on_the_page_matches_the_json() -> None:
    text, codes = _text_and_code(PAGE.read_text(encoding="utf-8"))
    numbers, expected_codes, labels = _expected()
    found = [n for n in NUMBER.findall(text) if n not in labels]
    assert found == numbers
    assert set(codes) == expected_codes


def test_seen_and_unseen_are_separate_rows() -> None:
    page = PAGE.read_text(encoding="utf-8")
    for split, label in RL_SETS.items():
        assert page.count(f"{label} ({split})") == 1
    assert "pooled" in page


def test_a_changed_result_changes_the_page(tmp_path: Path) -> None:
    from conductor import leaderboard

    swe = json.loads(SWEBENCH.read_text())
    swe["models"]["anthropic"]["mean_pass_at_1"] = 0.5
    changed = leaderboard.render(
        swe, json.loads(RL_SUMMARY.read_text()), json.loads(RL_EVAL.read_text())
    )
    assert changed != build()
    assert "50.0%" in changed
