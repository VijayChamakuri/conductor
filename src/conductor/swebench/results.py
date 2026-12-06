"""Join generation with pinned harness reports and render the public benchmark."""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from conductor.swebench.estimate import CAMPAIGN_DIRS, MODELS, SUPPORTED_MODELS, TRIAL_SEEDS
from conductor.swebench.generate import PREDICTION_END_REASONS
from conductor.swebench.subset import DATASET, REVISION, SEED, SPLIT, SUBSET_SIZE, load_pinned

BOOTSTRAP_SEED = 1
BOOTSTRAP_RESAMPLES = 10_000
CAMPAIGNS = CAMPAIGN_DIRS


def instance_bootstrap(
    per_instance: Sequence[float],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float]:
    """Resample instances, carrying all their seed outcomes together."""
    if not per_instance or resamples < 1:
        raise ValueError("bootstrap requires instances and resamples")
    rng = random.Random(seed)
    n = len(per_instance)
    means = sorted(sum(rng.choices(per_instance, k=n)) / n for _ in range(resamples))
    return _quantile(means, 0.025), _quantile(means, 0.975)


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    rank = q * (len(sorted_values) - 1)
    low, high = math.floor(rank), math.ceil(rank)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (rank - low)


def _load(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return payload


def _grade_seed(
    directory: Path, ids: set[str], meta: dict[str, Any], seed: int
) -> list[dict[str, Any]]:
    generation = _load(directory / "generation.json")
    rows = generation["attempts"]
    if {row["instance_id"] for row in rows} != ids or len(rows) != len(ids):
        raise ValueError(f"{directory} must record exactly one generation per pinned instance")
    if (
        generation["seed"] != seed
        or generation["git_sha"] != meta["git_sha"]
        or generation["model"] != meta["model"]
        or generation["dataset_revision"] != REVISION
        or generation["campaign_id"] != meta["campaign_id"]
    ):
        raise ValueError(f"{directory} does not match the pinned dataset or campaign")
    submitted = {
        row["instance_id"]
        for row in rows
        if row.get("end_reason", "finished") in PREDICTION_END_REASONS
    }
    predictions = (directory / "predictions.jsonl").read_bytes()
    predicted_ids = [
        json.loads(line)["instance_id"] for line in predictions.splitlines() if line.strip()
    ]
    if set(predicted_ids) != submitted or len(predicted_ids) != len(submitted):
        raise ValueError(f"{directory} predictions do not match the submission outcomes")

    statuses: dict[str, set[str]] = {}
    if submitted:
        grading = _load(directory / "report/grading.json")
        report = _load(directory / "report/harness-report.json")
        if (
            grading["model"] != meta["model"]
            or grading["dataset_revision"] != REVISION
            or grading["predictions_sha256"] != hashlib.sha256(predictions).hexdigest()
            or set(grading["instance_ids"]) != submitted
            or set(report["submitted_ids"]) != submitted
            or report["total_instances"] != len(submitted)
            or report["error_ids"]
            or report["incomplete_ids"]
        ):
            raise ValueError(f"{directory} has a mismatched grading report")
        statuses = {
            "resolved": set(report["resolved_ids"]),
            "unresolved": set(report["unresolved_ids"]),
            "empty_patch": set(report["empty_patch_ids"]),
        }
        if set().union(*statuses.values()) != submitted or sum(map(len, statuses.values())) != len(
            submitted
        ):
            raise ValueError(f"{directory} has missing or conflicting harness outcomes")
    return [
        {
            **{key: value for key, value in row.items() if key != "model_patch"},
            "resolved": row["instance_id"] in statuses.get("resolved", set()),
            "harness_status": next(
                (key for key, values in statuses.items() if row["instance_id"] in values),
                "not_submitted",
            ),
        }
        for row in rows
    ]


def _seed_ready(directory: Path, count: int) -> bool:
    generation = directory / "generation.json"
    predictions = directory / "predictions.jsonl"
    if not generation.is_file() or not predictions.is_file():
        return False
    rows = _load(generation)["attempts"]
    if len(rows) != count or any(row.get("end_reason") == "quota_paused" for row in rows):
        return False
    return not predictions.stat().st_size or all(
        (directory / "report" / name).is_file() for name in ("grading.json", "harness-report.json")
    )


def summarize(
    attempts: list[dict[str, Any]],
    seed_ids: Sequence[int],
    instance_ids: Sequence[str],
    *,
    started_at: str,
) -> dict[str, Any]:
    by_instance: dict[str, list[bool]] = {instance: [] for instance in instance_ids}
    by_seed: dict[int, list[bool]] = {seed: [] for seed in seed_ids}
    for row in attempts:
        by_instance[row["instance_id"]].append(row["resolved"])
        by_seed[row["seed"]].append(row["resolved"])
    groups = [statistics.mean(values) for values in by_instance.values()]
    solved = sum(bool(row["resolved"]) for row in attempts)
    cost = sum((Decimal(row["cost_usd"]) for row in attempts), Decimal(0))
    unreported = sum((Decimal(row["unreported_cost_ceiling_usd"]) for row in attempts), Decimal(0))
    equivalents = [row["list_price_equivalent_usd"] for row in attempts]
    equivalent = None if None in equivalents else sum(map(Decimal, equivalents), Decimal(0))
    calls = sorted(row["model_calls"] for row in attempts)
    finished = max(datetime.fromisoformat(row["finished_at"]) for row in attempts)
    return {
        "per_seed": {
            str(seed): {
                "solved": sum(values),
                "attempts": len(values),
                "pass_at_1": statistics.mean(values),
            }
            for seed, values in by_seed.items()
        },
        "mean_pass_at_1": statistics.mean(groups),
        "ci_95": instance_bootstrap(groups),
        "total_cost_usd": str(cost),
        "unreported_cost_ceiling_usd": str(unreported),
        "list_price_equivalent_usd": str(equivalent) if equivalent is not None else None,
        "cost_per_solved_task_usd": str(cost / solved) if solved else None,
        "model_calls_mean": statistics.mean(calls),
        "model_calls_p95": calls[math.ceil(len(calls) * 0.95) - 1],
        "wall_seconds": (finished - datetime.fromisoformat(started_at)).total_seconds(),
        "finished_at": finished.isoformat(),
    }


def collect(root: Path) -> dict[str, Any]:
    pinned = [item.instance_id for item in load_pinned()]
    results: dict[str, Any] = {
        "dataset": DATASET,
        "dataset_revision": REVISION,
        "split": SPLIT,
        "sampling_seed": SEED,
        "instance_ids": pinned,
        "seeds": TRIAL_SEEDS,
        "bootstrap": {"resamples": BOOTSTRAP_RESAMPLES, "seed": BOOTSTRAP_SEED},
        "models": {},
    }
    smoke = root / "smoke"
    if (smoke / "seed-1/report/harness-report.json").is_file():
        meta = _load(smoke / "campaign.json")
        if not meta["config"]["smoke"] or meta["model"] not in SUPPORTED_MODELS["gemini"]:
            raise ValueError("wiring smoke must use the pinned Gemini model")
        results["wiring_smoke"] = {
            "model": meta["model"],
            "git_sha": meta["git_sha"],
            "started_at": meta["started_at"],
            "attempts": _grade_seed(smoke / "seed-1", {pinned[0]}, meta, TRIAL_SEEDS[0]),
        }
    for provider, name in CAMPAIGNS.items():
        directory = root / name
        if provider == "gemini" and not directory.exists() and (root / "gemini").exists():
            directory = root / "gemini"
        entry: dict[str, Any] = {
            "provider": provider,
            "model": MODELS[provider],
            "status": "pending",
        }
        results["models"][provider] = entry
        seed_dirs = [directory / f"seed-{seed}" for seed in TRIAL_SEEDS]
        manifest = directory / "campaign.json"
        if not manifest.is_file():
            continue
        meta = _load(manifest)
        entry["model"] = meta["model"]
        if not all(_seed_ready(seed_dir, len(pinned)) for seed_dir in seed_dirs):
            continue
        if (
            meta["dataset_revision"] != REVISION
            or meta["model"] not in SUPPORTED_MODELS[provider]
            or meta["config"]["smoke"]
            or meta["config"]["provider"] != provider
            or meta["config"]["instances"] != SUBSET_SIZE
            or meta["config"]["seeds"] != len(TRIAL_SEEDS)
        ):
            raise ValueError(f"{directory} is not a complete full campaign")
        attempts = [
            row
            for seed, seed_dir in zip(TRIAL_SEEDS, seed_dirs, strict=True)
            for row in _grade_seed(seed_dir, set(pinned), meta, seed)
        ]
        entry.update(
            {
                "status": "complete",
                "git_sha": meta["git_sha"],
                "started_at": meta["started_at"],
                "attempts": attempts,
                **summarize(attempts, TRIAL_SEEDS, pinned, started_at=meta["started_at"]),
            }
        )
    return results


def _price(amount: str | None) -> str:
    return "—" if amount is None else f"${Decimal(amount):.6f}"


END_REASONS = (
    "finished",
    "step_budget",
    "token_budget",
    "time_budget",
    "provider_error",
    "quota_paused",
)
# The change that stopped counting quota and rate-limit waits toward the
# per-attempt active-time budget.
ACTIVE_TIME_FIX_PR = 16


def end_reasons(model: dict[str, Any]) -> dict[str, int]:
    """How each attempt ended, counted from the attempts in the JSON."""

    counts = dict.fromkeys(END_REASONS, 0)
    for row in model["attempts"]:
        reason = row.get("end_reason", "finished")
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def time_budget_ceiling(model: dict[str, Any]) -> tuple[int, int, int]:
    """(time_budget attempts, best-case solved, attempts) if every one of them had solved."""

    attempts = model["attempts"]
    cut = [row for row in attempts if row.get("end_reason") == "time_budget"]
    solved = sum(bool(row["resolved"]) for row in attempts)
    best = solved + sum(not row["resolved"] for row in cut)
    return len(cut), best, len(attempts)


def _list_price(model: dict[str, Any]) -> str:
    if model["list_price_equivalent_usd"] is not None:
        return _price(model["list_price_equivalent_usd"])
    if model["provider"] == "anthropic":
        # Haiku is billed at list rates, so its list-price equivalent is its cost.
        return "same as cost"
    return "— (see note)"


def _hours(seconds: float) -> str:
    return f"{seconds:.1f} s ({seconds / 3600:.1f} h)"


def render(payload: dict[str, Any]) -> str:
    models = list(payload["models"].values())
    complete = [model for model in models if model["status"] != "pending"]
    lines = [
        "# SWE-bench Lite benchmark",
        "",
        "Generated from [the machine-readable results](../evals/swebench-lite-20.json)",
        "by `uv run python scripts/swebench-results.py`. Do not edit by hand.",
        "",
        "The same pinned test instances are scored for both models. The confidence interval",
        "resamples instances with all their seed results together.",
        "",
        "| Model | Per-seed pass@1 | Mean pass@1 (95% CI) | Solved | Cost | Cost / solved | "
        "List-price equivalent | Mean / p95 calls | Elapsed campaign time |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for model in models:
        if model["status"] == "pending":
            lines.append(f"| {model['model']} |" + " pending |" * 8)
            continue
        rates = ", ".join(
            f"{seed} {row['pass_at_1']:.1%}" for seed, row in model["per_seed"].items()
        )
        low, high = model["ci_95"]
        solved = sum(bool(row["resolved"]) for row in model["attempts"])
        lines.append(
            f"| {model['model']} | {rates} | {model['mean_pass_at_1']:.1%} [{low:.1%}, {high:.1%}] "
            f"| {solved}/{len(model['attempts'])} "
            f"| {_price(model['total_cost_usd'])} | {_price(model['cost_per_solved_task_usd'])} "
            f"| {_list_price(model)} | "
            f"{model['model_calls_mean']:.2f} / {model['model_calls_p95']} | "
            f"{_hours(model['wall_seconds'])} |"
        )
        if Decimal(model["unreported_cost_ceiling_usd"]) > 0:
            lines.extend(
                [
                    "",
                    f"{model['model']} has unreported requests with a separate ceiling of "
                    f"{_price(model['unreported_cost_ceiling_usd'])}.",
                    "",
                ]
            )
    lines.extend(
        [
            "",
            "Elapsed campaign time runs from the campaign's start to its last finished attempt.",
            "It is wall-clock time, not compute: it includes waits for rate limits and daily",
            "quota resets, which for a free-tier Gemini campaign span overnight pauses.",
            "",
            "Haiku cost uses provider-reported tokens and list rates, so its list-price",
            "equivalent is the cost itself. Gemini cost assumes a free-tier project; its",
            "list-price equivalent is what the same reported tokens would cost at list rates.",
            "Cost per solved task uses successful instance-seed attempts.",
        ]
    )
    for model in complete:
        if model["list_price_equivalent_usd"] is None and model["provider"] != "anthropic":
            missing = sum(row["list_price_equivalent_usd"] is None for row in model["attempts"])
            lines.append(
                f"No list-price equivalent is shown for {model['model']}: {missing} of its "
                f"{len(model['attempts'])} attempts include a request without reported "
                "token usage."
            )
    lines.extend(["", "## How attempts ended", ""])
    lines.append("| Model | " + " | ".join(END_REASONS) + " | Total |")
    lines.append("| --- |" + " --- |" * (len(END_REASONS) + 1))
    for model in complete:
        counts = end_reasons(model)
        lines.append(
            f"| {model['model']} | "
            + " | ".join(str(counts.get(reason, 0)) for reason in END_REASONS)
            + f" | {len(model['attempts'])} |"
        )
    lines.extend(
        [
            "",
            "provider_error attempts produce no prediction. They are excluded from the",
            "predictions files and counted as unresolved.",
            "",
            "## Caveats",
            "",
        ]
    )
    for model in complete:
        lines.append(
            f"- {model['model']} was generated at git sha `{model['git_sha']}` "
            "(recorded in the JSON)."
        )
    lines.extend(
        [
            "",
            f"These results predate PR #{ACTIVE_TIME_FIX_PR}, which stopped counting rate-limit",
            "and quota waits toward the per-attempt time budget. Attempts that ended at",
            "time_budget may therefore have been cut short by waiting rather than by work.",
            "",
        ]
    )
    for model in complete:
        cut, best, total = time_budget_ceiling(model)
        if cut:
            lines.append(
                f"- {model['model']}: {cut} time_budget attempts. If every one of them had "
                f"been solved, its pass rate would be at most {best}/{total} ({best / total:.1%})."
            )
        else:
            lines.append(f"- {model['model']}: no time_budget attempts.")
    lines.extend(
        [
            "",
            "## Limitations",
            "",
            "- The agent's sandbox has no repository test dependencies (no pytest), so the",
            "  agent writes patches without running the tests.",
            "- Grading runs separately, on GitHub Actions x86 runners, with the official",
            "  SWE-bench harness.",
            f"- The subset is {len(payload['instance_ids'])} instances, so the confidence",
            "  intervals are wide.",
            "",
        ]
    )
    return "\n".join(lines)
