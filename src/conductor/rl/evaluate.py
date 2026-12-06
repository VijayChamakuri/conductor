"""Held-out pass@1 for the base model and base + adapter (ADR 0015).

There are two held-out sets: `heldout` (families the model trained on, new
parameters) and `heldout_unseen` (families it never saw). Each is scored on
its own and gets its own comparison; the two are never pooled into one
number, because they answer different questions.

Each task gets k samples per variant. A task's pass@1 is the fraction of
its samples whose answer passes every hidden test (correctness only; the
format reward does not count). The comparison is the existing paired
bootstrap (`conductor.eval.bootstrap`), which resamples tasks with both
variants' scores together: 10,000 resamples, seed 1, the project standard
(the SWE-bench results use the same). Only held-out tasks are scored here.
"""

from __future__ import annotations

import json
import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from conductor.config import Settings
from conductor.eval.bootstrap import paired_bootstrap
from conductor.rl.gym import HELDOUT_SPLITS, Task
from conductor.rl.policy import Policy
from conductor.rl.record import Episode, record
from conductor.rl.reward import score
from conductor.store import Store
from conductor.tools.executor import ToolExecutor

SCHEMA = "conductor.rl.eval/v2"
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 1


def evaluate(
    tasks: list[Task],
    variants: dict[str, Policy],
    executor: ToolExecutor,
    *,
    k: int,
    seed: int,
    git_sha: str,
    store: Store | None = None,
    settings: Settings | None = None,
    say: Any = None,
) -> dict[str, Any]:
    splits = {task.split for task in tasks}
    if not tasks or not splits <= set(HELDOUT_SPLITS) or len(splits) != 1:
        raise ValueError("rl eval scores held-out tasks only, one held-out set at a time")
    if k < 1:
        raise ValueError("k must be >= 1")
    results: dict[str, Any] = {}
    for label, policy in variants.items():
        per_task: dict[str, float] = {}
        rewards: list[float] = []
        tokens = 0
        for index, task in enumerate(tasks):
            completions = policy.generate(task.prompt, k, seed + index)
            correct = 0
            for completion in completions:
                reward = score(task, completion.text, executor)
                correct += reward.correct
                rewards.append(reward.total)
                tokens += completion.completion_tokens
                if store is not None and settings is not None:
                    record(
                        store,
                        settings,
                        Episode(
                            task=task,
                            completion=completion.text,
                            prompt_tokens=completion.prompt_tokens,
                            completion_tokens=completion.completion_tokens,
                            provider=policy.provider,
                            model=policy.model,
                            adapter=policy.adapter,
                            phase="eval",
                            label=label,
                        ),
                        reward,
                        git_sha,
                    )
            per_task[task.id] = correct / len(completions)
            if say:
                say(f"{label} {index + 1}/{len(tasks)} {task.id} pass@1 {per_task[task.id]:.2f}")
        results[label] = {
            "model": policy.model,
            "adapter": policy.adapter,
            "pass_at_1": statistics.mean(per_task.values()),
            "solved_samples": sum(round(value * k) for value in per_task.values()),
            "samples": k * len(tasks),
            "mean_reward": statistics.mean(rewards),
            "completion_tokens": tokens,
            "per_task": per_task,
        }
    document: dict[str, Any] = {
        "schema": SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "git_sha": git_sha,
        "split": next(iter(splits)),
        "tasks": len(tasks),
        "k": k,
        "seed": seed,
        "variants": results,
    }
    if "base" in results and "adapter" in results:
        ids = list(results["base"]["per_task"])
        interval = paired_bootstrap(
            [results["base"]["per_task"][task_id] for task_id in ids],
            [results["adapter"]["per_task"][task_id] for task_id in ids],
            samples=BOOTSTRAP_RESAMPLES,
            seed=BOOTSTRAP_SEED,
        )
        document["adapter_minus_base"] = {
            "mean": interval.mean,
            "ci_95": [interval.low, interval.high],
            "resamples": BOOTSTRAP_RESAMPLES,
            "seed": BOOTSTRAP_SEED,
            "unit": "task",
        }
    return document


def write(document: dict[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return path


def evaluate_splits(
    sets: dict[str, list[Task]],
    variants: dict[str, Policy],
    executor: ToolExecutor,
    **kwargs: Any,
) -> dict[str, Any]:
    """Score each held-out set separately. The result never pools them."""

    scored = {split: evaluate(tasks, variants, executor, **kwargs) for split, tasks in sets.items()}
    first = next(iter(scored.values()))
    return {
        "schema": SCHEMA,
        "created_at": first["created_at"],
        "git_sha": first["git_sha"],
        "k": first["k"],
        "seed": first["seed"],
        "note": (
            "heldout = trained families with new parameters; heldout_unseen = families "
            "never trained on. Reported separately; never pooled."
        ),
        "sets": scored,
    }
