"""One real call per provider. These cost money (a fraction of a cent each).

Marked `live` and skipped when the provider's key is absent, so CI (no .env,
no secrets) never runs them. Locally they run when the key is in the shell or
the repo-root .env; exclude them with `uv run pytest -m "not live"`.

Model ids come from configuration, never from this file: Anthropic uses the
configured default model (CONDUCTOR_MODEL's default); the others need
CONDUCTOR_LIVE_OPENAI_MODEL, CONDUCTOR_LIVE_GEMINI_MODEL, or
CONDUCTOR_LIVE_OPENAI_COMPAT_MODEL (plus CONDUCTOR_OPENAI_COMPAT_BASE_URL),
and skip without them. Each test is one request with no tools and at most
16 output tokens, and no retries.
"""

from __future__ import annotations

import pytest

from conductor.config import Settings
from conductor.messages import Message, ModelRequest
from conductor.models.router import build_adapter
from tests.support import keys_from_dotenv

pytestmark = pytest.mark.live

_ENV = keys_from_dotenv(
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "CONDUCTOR_OPENAI_COMPAT_API_KEY",
    "CONDUCTOR_OPENAI_COMPAT_BASE_URL",
    "CONDUCTOR_LIVE_OPENAI_MODEL",
    "CONDUCTOR_LIVE_GEMINI_MODEL",
    "CONDUCTOR_LIVE_OPENAI_COMPAT_MODEL",
)


def _request(provider: str, model: str) -> ModelRequest:
    return ModelRequest(
        provider=provider,
        model=model,
        system="Reply with the single word ok.",
        messages=(Message(role="user", content="Say ok."),),
        tools=(),
        temperature=0,
        max_output_tokens=16,
        thinking="disabled",
        effort="low",
    )


def _call(provider: str, model: str, env: dict[str, str]) -> None:
    settings = Settings.from_env({key: value for key, value in env.items() if value})
    adapter = build_adapter(settings, provider)
    try:
        response = adapter.complete(_request(provider, model))
    finally:
        closer = getattr(adapter, "close", None)
        if callable(closer):
            closer()
    assert response.provider == provider
    assert response.input_tokens > 0
    assert response.tool_calls == ()


@pytest.mark.skipif(not _ENV["ANTHROPIC_API_KEY"], reason="ANTHROPIC_API_KEY is not set")
def test_live_anthropic() -> None:
    model = Settings.from_env({}).model
    _call("anthropic", model, {"ANTHROPIC_API_KEY": _ENV["ANTHROPIC_API_KEY"]})


@pytest.mark.skipif(
    not (_ENV["OPENAI_API_KEY"] and _ENV["CONDUCTOR_LIVE_OPENAI_MODEL"]),
    reason="OPENAI_API_KEY or CONDUCTOR_LIVE_OPENAI_MODEL is not set",
)
def test_live_openai() -> None:
    _call(
        "openai",
        _ENV["CONDUCTOR_LIVE_OPENAI_MODEL"],
        {"OPENAI_API_KEY": _ENV["OPENAI_API_KEY"]},
    )


@pytest.mark.skipif(
    not (_ENV["GEMINI_API_KEY"] and _ENV["CONDUCTOR_LIVE_GEMINI_MODEL"]),
    reason="GEMINI_API_KEY or CONDUCTOR_LIVE_GEMINI_MODEL is not set",
)
def test_live_gemini() -> None:
    _call(
        "gemini",
        _ENV["CONDUCTOR_LIVE_GEMINI_MODEL"],
        {"GEMINI_API_KEY": _ENV["GEMINI_API_KEY"]},
    )


@pytest.mark.skipif(
    not (_ENV["CONDUCTOR_OPENAI_COMPAT_BASE_URL"] and _ENV["CONDUCTOR_LIVE_OPENAI_COMPAT_MODEL"]),
    reason="CONDUCTOR_OPENAI_COMPAT_BASE_URL or CONDUCTOR_LIVE_OPENAI_COMPAT_MODEL is not set",
)
def test_live_openai_compat() -> None:
    _call(
        "openai_compat",
        _ENV["CONDUCTOR_LIVE_OPENAI_COMPAT_MODEL"],
        {
            "CONDUCTOR_OPENAI_COMPAT_BASE_URL": _ENV["CONDUCTOR_OPENAI_COMPAT_BASE_URL"],
            "CONDUCTOR_OPENAI_COMPAT_API_KEY": _ENV["CONDUCTOR_OPENAI_COMPAT_API_KEY"],
        },
    )
