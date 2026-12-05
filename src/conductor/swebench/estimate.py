"""Upper bound for a real Claude Haiku run of the pinned subset.

This does not call a model. Input size is len(text)/4, which is a rough
character estimate, not a tokenizer count. Output is the product of the
default step cap and the default output-token cap: every step emits the
maximum. The dollar figure uses pricing.py list prices for
claude-haiku-5-5. It is a ceiling to approve before spending, not a bill
and not a measured eval.
"""

from __future__ import annotations

import math
from decimal import Decimal

from conductor.config import Settings
from conductor.pricing import estimate_cost_usd
from conductor.prompts import SYSTEM_PROMPT
from conductor.retrieval.tool import SEARCH_PARAMETERS
from conductor.swebench.subset import SUBSET_SIZE, load_pinned
from conductor.tools.executor import LocalExecutor

_MODEL = "claude-haiku-5-5"
_PROVIDER = "anthropic"


def estimate_subset() -> dict[str, object]:
    pinned = load_pinned()
    if len(pinned) != SUBSET_SIZE:
        raise ValueError(f"expected {SUBSET_SIZE} pinned instances, found {len(pinned)}")
    settings = Settings.from_env({})
    schema_chars = len(str(LocalExecutor().specs())) + len(str(SEARCH_PARAMETERS))
    base_chars = len(SYSTEM_PROMPT) + schema_chars
    calls = settings.max_steps
    per_instance = []
    total_in = 0
    total_out = calls * settings.max_output_tokens * len(pinned)
    for item in pinned:
        per_call = math.ceil((base_chars + item.problem_chars) / 4)
        total_in += per_call * calls
        per_instance.append(
            {
                "instance_id": item.instance_id,
                "problem_chars": item.problem_chars,
                "input_tokens_ceiling": per_call * calls,
                "output_tokens_ceiling": calls * settings.max_output_tokens,
            }
        )
    cost = estimate_cost_usd(_PROVIDER, _MODEL, total_in, total_out)
    return {
        "model": _MODEL,
        "provider": _PROVIDER,
        "instances": len(pinned),
        "max_steps": calls,
        "max_output_tokens": settings.max_output_tokens,
        "input_tokens_ceiling": total_in,
        "output_tokens_ceiling": total_out,
        "usd_ceiling": f"{cost:.8f}",
        "usd_ceiling_decimal": cost,
        "per_instance": per_instance,
        "note": (
            "Upper bound, not a measurement. Each of max_steps calls is assumed "
            "to send the problem once (chars/4) and to emit the full output cap."
        ),
    }


def format_estimate(payload: dict[str, object]) -> str:
    cost = payload["usd_ceiling_decimal"]
    assert isinstance(cost, Decimal)
    lines = [
        f"SWE-bench Lite subset estimate ({payload['instances']} instances)",
        f"model {_MODEL} steps {payload['max_steps']} output cap {payload['max_output_tokens']}",
        f"input tokens ceiling {payload['input_tokens_ceiling']}",
        f"output tokens ceiling {payload['output_tokens_ceiling']}",
        f"USD ceiling {cost:.8f}",
        str(payload["note"]),
    ]
    return "\n".join(lines)
