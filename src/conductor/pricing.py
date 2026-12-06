"""Token prices used to enforce the per-run dollar cap.

These are list prices, not a bill. Anthropic is the source of truth for what
actually gets charged. The table exists so a run can stop itself before a
loop of tool calls walks off with the account balance.

Only Anthropic models have rows. No OpenAI, Gemini, or OpenAI-compatible
prices are in the table, on purpose: a guessed price is worse than none.
A run on a model without a row must say what it costs with `--price-in`
and `--price-out` (USD per million tokens; 0 for a free local server), or
it refuses to start (`require_price`, ADR 0012). Ollama, Groq, and the fake
provider are priced at zero. Step, token, and wall caps apply everywhere.

`estimate_cost_usd` still prices an unknown model at the highest rate in the
table when asked; that is for reports. Enforcement goes through
`require_price` first.

Anthropic rates were taken from https://platform.claude.com/docs/en/about-claude/pricing
on 2026-12-03. Haiku 5.5 charges more once the prompt exceeds 100_000 input
tokens; `estimate_cost_usd` applies that split.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

# Providers whose Day 1 path is free. Dollar accounting stays at zero so the
# dollar cap does not block a local Ollama run. See the module docstring.
# "hf" is a local transformers model in an RL episode (ADR 0015): no API bill.
ZERO_COST_PROVIDERS: frozenset[str] = frozenset({"fake", "ollama", "groq", "hf"})

_MILLION = Decimal(1_000_000)
_QUANTUM = Decimal("0.00000001")


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input_per_million: Decimal
    output_per_million: Decimal
    # When input tokens exceed `long_context_after`, both rates switch.
    # None means one rate for every prompt length.
    long_context_after: int | None = None
    long_input_per_million: Decimal | None = None
    long_output_per_million: Decimal | None = None

    def rates_for(self, input_tokens: int) -> tuple[Decimal, Decimal]:
        if (
            self.long_context_after is not None
            and input_tokens > self.long_context_after
            and self.long_input_per_million is not None
            and self.long_output_per_million is not None
        ):
            return self.long_input_per_million, self.long_output_per_million
        return self.input_per_million, self.output_per_million


def _usd(value: str) -> Decimal:
    return Decimal(value)


# Longest model id first so `claude-opus-5` does not steal `claude-opus-5-5`.
_PRICES: tuple[tuple[str, ModelPrice], ...] = (
    (
        "claude-haiku-5-5",
        ModelPrice(
            _usd("0.10"),
            _usd("0.50"),
            long_context_after=100_000,
            long_input_per_million=_usd("0.50"),
            long_output_per_million=_usd("2.50"),
        ),
    ),
    ("claude-haiku-4-5", ModelPrice(_usd("1"), _usd("5"))),
    ("claude-sonnet-5-5", ModelPrice(_usd("2"), _usd("10"))),
    ("claude-sonnet-5", ModelPrice(_usd("2"), _usd("10"))),
    ("claude-sonnet-4-6", ModelPrice(_usd("3"), _usd("15"))),
    ("claude-opus-5-5", ModelPrice(_usd("4"), _usd("20"))),
    ("claude-opus-5", ModelPrice(_usd("5"), _usd("25"))),
    ("claude-opus-4-8", ModelPrice(_usd("5"), _usd("25"))),
    ("claude-opus-4-7", ModelPrice(_usd("5"), _usd("25"))),
    ("claude-opus-4-6", ModelPrice(_usd("5"), _usd("25"))),
    ("claude-opus-4-5", ModelPrice(_usd("5"), _usd("25"))),
    ("claude-fable-5-2", ModelPrice(_usd("8"), _usd("40"))),
    ("claude-fable-5-1", ModelPrice(_usd("10"), _usd("50"))),
    ("claude-fable-5", ModelPrice(_usd("10"), _usd("50"))),
)

# Telemetry can group by these fixed public ids without exporting custom model names.
PUBLIC_MODEL_NAMES = frozenset(name for name, _ in _PRICES) | {"fake-model"}


# Highest published rate we know about. Used when the model string is not in
# the table, including a typo that would otherwise be treated as free.
CONSERVATIVE_FALLBACK = ModelPrice(_usd("10"), _usd("50"))


class PriceUnknown(Exception):
    """No price for this model and no override. The run must not start."""

    def __init__(self, provider: str, model: str) -> None:
        super().__init__(
            f"No price is known for {provider}:{model}, so the dollar cap cannot be "
            "enforced. Pass --price-in and --price-out (USD per million input and output "
            "tokens; 0 and 0 for a free local server) or set CONDUCTOR_PRICE_IN and "
            "CONDUCTOR_PRICE_OUT."
        )
        self.provider = provider
        self.model = model


def require_price(provider: str, model: str, override: ModelPrice | None) -> ModelPrice | None:
    """The price to enforce. None means the provider is free. Raises PriceUnknown."""

    if provider in ZERO_COST_PROVIDERS:
        return None
    if provider == "anthropic":
        price, known = lookup_price(model)
        if known:
            return price
    if override is not None:
        return override
    raise PriceUnknown(provider, model)


def override_price(raw: object) -> ModelPrice | None:
    """Read `{"input_per_million": "...", "output_per_million": "..."}` from a RunStarted."""

    if not isinstance(raw, dict):
        return None
    return ModelPrice(
        Decimal(str(raw["input_per_million"])), Decimal(str(raw["output_per_million"]))
    )


def priced_models() -> list[str]:
    """Anthropic model ids with a row. The API reads these via schemas/run_defaults.json."""

    return [model_id for model_id, _price in _PRICES]


def lookup_price(model: str) -> tuple[ModelPrice, bool]:
    """Return `(price, known)`. `known` is False when the fallback was used."""

    normalized = model.strip().lower()
    for model_id, price in _PRICES:
        if normalized == model_id or normalized.startswith(model_id + "-"):
            return price, True
    return CONSERVATIVE_FALLBACK, False


def estimate_cost_usd(
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    override: ModelPrice | None = None,
) -> Decimal:
    if provider in ZERO_COST_PROVIDERS:
        return Decimal("0")
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("token counts must be >= 0")
    price, known = lookup_price(model)
    if (provider != "anthropic" or not known) and override is not None:
        price = override
    input_rate, output_rate = price.rates_for(input_tokens)
    cost = (Decimal(input_tokens) * input_rate + Decimal(output_tokens) * output_rate) / _MILLION
    return cost.quantize(_QUANTUM)
