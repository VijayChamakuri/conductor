"""Plan a campaign without contacting a model."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from conductor.models.quota import GEMINI_31_FLASH_LITE, GEMINI_FLASH_LITE, Quota
from conductor.swebench.subset import SUBSET_SIZE

HAIKU = "claude-haiku-5-5"
SUPPORTED_MODELS = {"anthropic": (HAIKU,), "gemini": (GEMINI_31_FLASH_LITE, GEMINI_FLASH_LITE)}
MODELS = {provider: models[0] for provider, models in SUPPORTED_MODELS.items()}
# The folder under evals/swebench each full campaign is written to and read
# from. `swebench generate --output-dir` must use these names, and
# scripts/swebench-results.py reads only these. One source of truth.
CAMPAIGN_DIRS = {"gemini": MODELS["gemini"], "anthropic": "haiku"}
TRIAL_SEEDS = (1, 2, 3)
RUN_CAP = Decimal("0.05")
HAIKU_EVAL_CAP = Decimal("3.00")
STEPS = 20
TOKENS = 150_000
OUTPUT_TOKENS = 4_096
WALL_SECONDS = 1_200
RETRIES = 3
DEFAULT_QUOTA = Quota()


def estimate_subset(
    provider: str = "anthropic",
    *,
    model: str | None = None,
    instances: int = SUBSET_SIZE,
    seeds: int = len(TRIAL_SEEDS),
    steps: int = STEPS,
    retries: int = RETRIES,
    quota: Quota = DEFAULT_QUOTA,
) -> dict[str, Any]:
    supported = SUPPORTED_MODELS.get(provider)
    if not supported:
        raise ValueError("SWE-bench supports the pinned Gemini and Haiku models")
    model = model or supported[0]
    if model not in supported:
        raise ValueError(f"{model} is not available for SWE-bench provider {provider}")
    if not 1 <= instances <= SUBSET_SIZE or not 1 <= seeds <= len(TRIAL_SEEDS):
        raise ValueError(f"choose 1-{SUBSET_SIZE} instances and 1-{len(TRIAL_SEEDS)} seeds")
    if not 1 <= steps <= STEPS or not 1 <= retries <= RETRIES:
        raise ValueError(f"choose 1-{STEPS} model turns and 1-{RETRIES} tries per turn")
    cap = RUN_CAP if provider == "anthropic" else Decimal(0)
    ceiling = instances * seeds * cap
    return {
        "provider": provider,
        "model": model,
        "instances": instances,
        "seeds": seeds,
        "max_steps": steps,
        "max_tokens": TOKENS,
        "max_output_tokens": OUTPUT_TOKENS,
        "max_wall_seconds": WALL_SECONDS,
        "retry_attempts": retries,
        "requests_per_attempt": steps * retries,
        "projected_requests": steps * retries * instances * seeds,
        "rpd": quota.rpd,
        "usd_ceiling": f"{ceiling:.8f}",
        "usd_ceiling_decimal": ceiling,
    }


def check_cap(plan: dict[str, Any], cap: Decimal) -> None:
    if not cap.is_finite() or cap < 0 or cap > HAIKU_EVAL_CAP:
        raise ValueError("whole-eval cap must be between $0 and $3.00")
    if plan["usd_ceiling_decimal"] > cap:
        raise ValueError(
            f"projected ceiling ${plan['usd_ceiling_decimal']:.2f} "
            f"exceeds whole-eval cap ${cap:.2f}"
        )


def format_estimate(plan: dict[str, Any]) -> str:
    lines = [
        f"SWE-bench Lite estimate · {plan['instances']} instances x {plan['seeds']} seeds",
        f"model {plan['provider']}:{plan['model']}",
        f"budgets: {plan['max_steps']} steps, {plan['max_tokens']:,} tokens, "
        f"{plan['max_output_tokens']:,} output tokens/call, {plan['max_wall_seconds']} s",
        f"USD ceiling {plan['usd_ceiling_decimal']:.8f}",
    ]
    if plan["provider"] == "gemini":
        lines.append(
            f"projected requests: {plan['requests_per_attempt']} per attempt x "
            f"{plan['instances']} instances x {plan['seeds']} seeds = "
            f"{plan['projected_requests']} / {plan['rpd']} RPD"
        )
        if plan["projected_requests"] > plan["rpd"]:
            lines.append("Warning: the request ceiling exceeds one day of quota.")
    else:
        lines.append(f"Each attempt has a hard ${RUN_CAP:.2f} reservation limit.")
    return "\n".join(lines)
