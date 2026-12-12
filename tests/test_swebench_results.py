"""Rendering of docs/benchmarks.md from evals/swebench-lite-20.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from conductor.cli import campaign_dir_warning
from conductor.swebench.estimate import CAMPAIGN_DIRS
from conductor.swebench.results import CAMPAIGNS, end_reasons, render, time_budget_ceiling

ROOT = Path(__file__).resolve().parents[1]


def _attempt(reason: str, resolved: bool, *, equivalent: str | None = "0.01") -> dict[str, Any]:
    return {"end_reason": reason, "resolved": resolved, "list_price_equivalent_usd": equivalent}


def _model(provider: str, name: str, attempts: list[dict[str, Any]], equivalent: str | None):
    return {
        "provider": provider,
        "model": name,
        "status": "complete",
        "git_sha": "abc123",
        "attempts": attempts,
        "per_seed": {"1": {"pass_at_1": 0.5}},
        "mean_pass_at_1": 0.5,
        "ci_95": (0.0, 1.0),
        "total_cost_usd": "0.10",
        "cost_per_solved_task_usd": "0.05",
        "unreported_cost_ceiling_usd": "0",
        "list_price_equivalent_usd": equivalent,
        "model_calls_mean": 3.0,
        "model_calls_p95": 5,
        "wall_seconds": 7200.0,
    }


def _payload() -> dict[str, Any]:
    gemini = [
        _attempt("finished", True),
        _attempt("time_budget", False, equivalent=None),
        _attempt("time_budget", False),
        _attempt("provider_error", False),
    ]
    haiku = [
        _attempt("finished", True, equivalent=None),
        _attempt("token_budget", False, equivalent=None),
    ]
    return {
        "instance_ids": ["a", "b"],
        "models": {
            "gemini": _model("gemini", "gem", gemini, None),
            "anthropic": _model("anthropic", "hai", haiku, None),
        },
    }


def test_end_reasons_and_the_time_budget_ceiling_come_from_the_attempts() -> None:
    gemini = _payload()["models"]["gemini"]
    assert end_reasons(gemini) == {
        "finished": 1,
        "step_budget": 0,
        "token_budget": 0,
        "time_budget": 2,
        "provider_error": 1,
        "quota_paused": 0,
    }
    assert time_budget_ceiling(gemini) == (2, 3, 4)


def test_render_names_elapsed_time_breakdown_caveats_and_limitations() -> None:
    text = render(_payload())
    assert "Elapsed campaign time" in text and "Wall time" not in text
    assert "includes waits for rate limits" in text
    assert "| gem | 1 | 0 | 0 | 2 | 1 | 0 | 4 |" in text
    assert "| hai | 1 | 0 | 1 | 0 | 0 | 0 | 2 |" in text
    assert "provider_error attempts produce no prediction" in text
    assert "counted as unresolved" in text
    assert "## Caveats" in text and "PR #16" in text and "`abc123`" in text
    assert "gem: 2 time_budget attempts" in text and "at most 3/4 (75.0%)" in text
    assert "hai: no time_budget attempts" in text
    assert "## Limitations" in text and "no pytest" in text and "x86" in text
    assert "2 instances, so the confidence" in text


def test_list_price_equivalent_is_explained_not_dashed() -> None:
    text = render(_payload())
    assert "| same as cost |" in text
    assert "— (see note)" in text
    assert "No list-price equivalent is shown for gem: 1 of its 4 attempts" in text


def test_committed_benchmark_doc_matches_the_committed_json() -> None:
    payload = json.loads((ROOT / "evals" / "swebench-lite-20.json").read_text(encoding="utf-8"))
    text = render(payload)
    doc = (ROOT / "docs" / "benchmarks.md").read_text(encoding="utf-8")
    swebench, _, _ = doc.partition("\n## M7b RL results\n")
    assert swebench == text
    haiku, gemini = payload["models"]["anthropic"], payload["models"]["gemini"]
    assert sum(row["resolved"] for row in haiku["attempts"]) == 32
    assert sum(row["resolved"] for row in gemini["attempts"]) == 3
    assert haiku["total_cost_usd"] == "0.30956090"
    assert "| 32/60 |" in text and "| 3/60 |" in text


def test_readme_swebench_headline_matches_committed_json() -> None:
    payload = json.loads((ROOT / "evals" / "swebench-lite-20.json").read_text(encoding="utf-8"))
    haiku = payload["models"]["anthropic"]
    solved = sum(row["resolved"] for row in haiku["attempts"])
    total = len(haiku["attempts"])
    low, high = haiku["ci_95"]
    (line,) = [
        line
        for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("- **SWE-bench Lite (`claude-haiku-5-5`):**")
    ]
    assert f"{haiku['mean_pass_at_1']:.1%} mean pass@1" in line
    assert f"95% CI [{low:.1%}, {high:.1%}]" in line
    assert f"{solved}/{total} solved" in line
    instances, seeds = len(payload["instance_ids"]), len(payload["seeds"])
    assert f"{instances} pinned instances \N{MULTIPLICATION SIGN} {seeds} seeds" in line
    assert f"${haiku['total_cost_usd']}" in line
    assert "evals/swebench-lite-20.json" in line


def test_campaign_folder_names_have_one_source() -> None:
    assert CAMPAIGNS is CAMPAIGN_DIRS
    assert CAMPAIGN_DIRS == {"gemini": "gemini-3.1-flash-lite", "anthropic": "haiku"}
    for name in CAMPAIGN_DIRS.values():
        assert (ROOT / "evals" / "swebench" / name / "campaign.json").is_file()
    docs = (ROOT / "docs" / "swebench.md").read_text(encoding="utf-8")
    for name in CAMPAIGN_DIRS.values():
        assert f"--output-dir evals/swebench/{name}" in docs


def test_generate_warns_about_a_folder_the_results_script_will_not_read() -> None:
    warning = campaign_dir_warning("anthropic", Path("evals/swebench/haiku-5-5"), smoke=False)
    assert warning is not None and "evals/swebench/haiku" in warning
    assert campaign_dir_warning("anthropic", Path("evals/swebench/haiku"), smoke=False) is None
    assert campaign_dir_warning("gemini", Path("evals/swebench/smoke"), smoke=True) is None
    assert campaign_dir_warning("anthropic", Path("/tmp/elsewhere"), smoke=False) is None
