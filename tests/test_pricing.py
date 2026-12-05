from decimal import Decimal

import pytest

from conductor.pricing import (
    ModelPrice,
    PriceUnknown,
    estimate_cost_usd,
    lookup_price,
    require_price,
)


def test_haiku_is_the_cheap_rate() -> None:
    cost = estimate_cost_usd("anthropic", "claude-haiku-5-5", 1_000, 1_000)
    assert cost == Decimal("0.00060000")


def test_haiku_long_context_uses_the_higher_tier() -> None:
    cost = estimate_cost_usd("anthropic", "claude-haiku-5-5", 100_001, 1)
    assert cost == Decimal("0.05000300")


def test_opus_5_5_does_not_match_the_shorter_opus_5_id() -> None:
    price, known = lookup_price("claude-opus-5-5")
    assert known
    assert price.input_per_million == Decimal("4")
    shorter, _ = lookup_price("claude-opus-5")
    assert shorter.input_per_million == Decimal("5")


def test_unknown_model_uses_the_conservative_fallback() -> None:
    cost = estimate_cost_usd("anthropic", "claude-not-a-model", 1_000, 0)
    assert cost == Decimal("0.01000000")


def test_free_providers_estimate_zero() -> None:
    for provider in ("fake", "ollama", "groq"):
        assert estimate_cost_usd(provider, "anything", 50_000, 50_000) == Decimal("0")
        assert require_price(provider, "anything", None) is None


def test_a_model_without_a_row_needs_an_explicit_price() -> None:
    for provider, model in (
        ("openai", "any-model"),
        ("gemini", "any-model"),
        ("openai_compat", "any-model"),
        ("anthropic", "claude-not-a-model"),
    ):
        with pytest.raises(PriceUnknown) as caught:
            require_price(provider, model, None)
        assert "--price-in" in str(caught.value)
    override = ModelPrice(Decimal("1"), Decimal("2"))
    assert require_price("openai", "any-model", override) == override
    assert estimate_cost_usd("openai", "any-model", 1_000_000, 1_000_000, override=override) == (
        Decimal("3.00000000")
    )


def test_an_override_never_reprices_a_model_the_table_knows() -> None:
    override = ModelPrice(Decimal("0"), Decimal("0"))
    assert require_price("anthropic", "claude-haiku-5-5", override) != override
    cost = estimate_cost_usd("anthropic", "claude-haiku-5-5", 1_000, 1_000, override=override)
    assert cost == Decimal("0.00060000")
