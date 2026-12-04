"""When to stop spending.

Caps are checked before the next paid or side-effecting action, not during
the action that crossed the line. A model call already in flight is allowed
to finish and is always recorded. The following tool call or model call is
refused. One call can therefore land a little over the dollar cap. That slack
is unavoidable if we only learn the token count from the response, and it is
much smaller than letting the loop continue.
"""

from __future__ import annotations

from decimal import Decimal

from conductor.fold import RunState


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
