"""Tool schemas as the provider adapters actually send them.

The fake provider never posts a tool list, so a schema Anthropic rejects
(top-level oneOf, allOf, or anyOf) stayed green until a real run. These
tests build the request bodies.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from conductor.config import load_dotenv
from conductor.messages import Message, ModelRequest
from conductor.models.anthropic import AnthropicProvider, build_anthropic_body
from conductor.models.openai_compat import build_openai_body
from conductor.tools.executor import LocalExecutor

_COMBINATORS = ("oneOf", "allOf", "anyOf")


def _anthropic_key() -> str:
    """The key from the shell, or else from the repo-root .env.

    load_dotenv never overrides a variable that is already set and does
    nothing when .env is missing (CI has none). The environment is put back
    afterwards so nothing else in .env (provider, sandbox, URLs) leaks into
    the rest of the suite; the key lives only in this module. The conftest
    fixture still strips keys from the environment for every test.
    """

    saved = dict(os.environ)
    try:
        load_dotenv(Path(__file__).resolve().parents[1] / ".env")
        return os.environ.get("ANTHROPIC_API_KEY", "").strip()
    finally:
        os.environ.clear()
        os.environ.update(saved)


# Captured at import, before the test env fixture clears the key.
_ANTHROPIC_API_KEY = _anthropic_key()


def _request() -> ModelRequest:
    return ModelRequest(
        provider="anthropic",
        model="claude-haiku-5-5",
        system="You are a test.",
        messages=(Message(role="user", content="Say ok."),),
        tools=LocalExecutor().specs(),
        temperature=0,
        max_output_tokens=32,
        thinking="disabled",
        effort="low",
    )


def _assert_flat_object(schema: object, *, where: str) -> None:
    assert isinstance(schema, dict), where
    assert schema.get("type") == "object", where
    present = [name for name in _COMBINATORS if name in schema]
    assert present == [], f"{where} has top-level {present}"


def test_anthropic_and_openai_payloads_use_flat_object_schemas() -> None:
    request = _request()
    anthropic = build_anthropic_body(request)
    openai = build_openai_body(request)
    anthropic_tools = anthropic["tools"]
    openai_tools = openai["tools"]
    assert [tool["name"] for tool in anthropic_tools] == ["shell", "file", "http"]
    assert len(openai_tools) == len(anthropic_tools)
    for tool in anthropic_tools:
        _assert_flat_object(tool["input_schema"], where=f"anthropic {tool['name']}")
    for tool in openai_tools:
        function = tool["function"]
        _assert_flat_object(
            function["parameters"],
            where=f"openai {function['name']}",
        )


@pytest.mark.skipif(
    not _ANTHROPIC_API_KEY,
    reason="ANTHROPIC_API_KEY is not set; live schema smoke test skipped",
)
def test_live_anthropic_accepts_tool_schemas() -> None:
    """One short Haiku call. Tool schemas are the point; the reply is not.

    Haiku 5.5 is $0.10 / $0.50 per million tokens. This request is a few
    hundred input tokens and at most 32 output tokens, well under a cent.
    CI does not set the key, so this stays skipped there.
    """

    provider = AnthropicProvider(api_key=_ANTHROPIC_API_KEY)
    try:
        response = provider.complete(_request())
    finally:
        provider.close()
    assert response.provider == "anthropic"
    assert response.input_tokens > 0
