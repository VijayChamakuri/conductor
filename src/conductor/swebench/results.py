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

from conductor.swebench.estimate import MODELS, SUPPORTED_MODELS, TRIAL_SEEDS
from conductor.swebench.generate import PREDICTION_END_REASONS
from conductor.swebench.subset import DATASET, REVISION, SEED, SPLIT, SUBSET_SIZE, load_pinned

BOOTSTRAP_SEED = 1
BOOTSTRAP_RESAMPLES = 10_000
CAMPAIGNS = {"gemini": MODELS["gemini"], "anthropic": "haiku"}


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


def render(payload: dict[str, Any]) -> str:
    lines = [
        "# SWE-bench Lite benchmark",
        "",
        "Generated from [the machine-readable results](../evals/swebench-lite-20.json).",
        "",
        "The same pinned test instances are scored for both models. The confidence interval",
        "resamples instances with all their seed results together.",
        "",
        "| Model | Per-seed pass@1 | Mean pass@1 (95% CI) | Cost | Cost / solved | "
        "List-price equivalent | Mean / p95 calls | Wall time |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for model in payload["models"].values():
        if model["status"] == "pending":
            lines.append(f"| {model['model']} |" + " pending |" * 7)
            continue
        rates = ", ".join(
            f"{seed} {row['pass_at_1']:.1%}" for seed, row in model["per_seed"].items()
        )
        low, high = model["ci_95"]
        lines.append(
            f"| {model['model']} | {rates} | {model['mean_pass_at_1']:.1%} [{low:.1%}, {high:.1%}] "
            f"| {_price(model['total_cost_usd'])} | {_price(model['cost_per_solved_task_usd'])} "
            f"| {_price(model['list_price_equivalent_usd'])} | "
            f"{model['model_calls_mean']:.2f} / {model['model_calls_p95']} | "
            f"{model['wall_seconds']:.1f} s |"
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
            "Haiku cost uses provider-reported tokens and list rates. Gemini cost assumes a",
            "free-tier project. Cost per solved task uses successful instance-seed attempts.",
            "",
        ]
    )
    return "\n".join(lines)
