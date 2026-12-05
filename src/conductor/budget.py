"""When to stop spending.

Two checks guard every model call:

1. `budget_block_reason`: a cap is already reached by what has been spent.
2. `projected_block_reason`: the call about to be made could cross a cap in
   the worst case. `worst_case` bounds it: input tokens are at most the
   request's UTF-8 byte count (a byte-level BPE token is at least one byte),
   output tokens at most `max_output_tokens`, priced at the most expensive
   model the run may fall back to. A call that could overspend is refused
   with BudgetExceeded instead of being made (ADR 0012).

A model call already in flight is always recorded. Because the projection is
a true upper bound on tokens, the dollar and token caps are not crossed by a
model call whose provider reports honest usage. Tool calls are checked
against what has been spent.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from conductor.canonical import canonical_json
from conductor.fold import RunState
from conductor.messages import ModelRequest
from conductor.models.router import request_to_dict
from conductor.pricing import ModelPrice, estimate_cost_usd, require_price


def budget_block_reason(state: RunState, *, about_to: str) -> str | None:
    """Return the cap that already forbids `about_to`, or None.

    `about_to` is `"model"` or `"tool"`. `max_steps` counts model calls, so it
    does not cancel the tool calls that belong to the step already paid for.
    """

    limits = state.budget
    if limits is None:
        return None
    usage = state.usage
    if about_to == "model" and usage.model_calls >= limits.max_steps:
        return "max_steps"
    if usage.estimated_cost_usd >= limits.max_dollars:
        return "max_dollars"
    if usage.input_tokens + usage.output_tokens >= limits.max_tokens:
        return "max_tokens"
    if Decimal(usage.active_ms) / Decimal(1000) >= Decimal(str(limits.max_wall_seconds)):
        return "max_wall_seconds"
    return None


def worst_case(
    request: ModelRequest,
    candidates: Iterable[tuple[str, str]],
    override: ModelPrice | None,
) -> tuple[int, Decimal]:
    """(tokens, dollars) the next call could cost at most. Raises PriceUnknown."""

    input_bound = len(canonical_json(request_to_dict(request)).encode("utf-8"))
    output_bound = request.max_output_tokens
    cost = Decimal("0")
    for provider, model in candidates:
        price = require_price(provider, model, override)
        if price is None:
            continue
        cost = max(
            cost,
            estimate_cost_usd(provider, model, input_bound, output_bound, override=price),
        )
    return input_bound + output_bound, cost


def projected_block_reason(state: RunState, *, tokens: int, cost_usd: Decimal) -> str | None:
    """The cap the next call could cross in the worst case, or None."""

    limits = state.budget
    if limits is None:
        return None
    usage = state.usage
    if usage.estimated_cost_usd + cost_usd > limits.max_dollars:
        return "max_dollars"
    if usage.input_tokens + usage.output_tokens + tokens > limits.max_tokens:
        return "max_tokens"
    return None
