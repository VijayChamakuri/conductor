from decimal import Decimal

from conductor.pricing import estimate_cost_usd, lookup_price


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
    for provider in ("fake", "ollama", "groq", "gemini"):
        assert estimate_cost_usd(provider, "anything", 50_000, 50_000) == Decimal("0")
