import httpx
import pytest

from conductor.config import ConfigError, Settings
from conductor.messages import Message, ModelRequest, ToolCall, ToolSpec
from conductor.models.anthropic import (
    build_anthropic_body,
    parse_anthropic_response,
)
from conductor.models.base import ProviderError
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.models.openai_compat import build_openai_body, parse_openai_response
from conductor.models.router import build_provider


def _request() -> ModelRequest:
    return ModelRequest(
        provider="anthropic",
        model="claude-haiku-5-5",
        system="sys",
        messages=(
            Message(role="user", content="do the thing"),
            Message(
                role="assistant",
                content="",
                tool_calls=(ToolCall(id="toolu_1", name="shell", arguments={"command": "ls"}),),
                raw_content=(
                    {"type": "thinking", "thinking": "", "signature": "sig-1"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "shell",
                        "input": {"command": "ls"},
                    },
                ),
            ),
            Message(role="tool", content="a.txt", tool_call_id="toolu_1", is_error=False),
        ),
        tools=(
            ToolSpec(
                name="shell",
                description="run",
                parameters={"type": "object", "properties": {"command": {"type": "string"}}},
            ),
        ),
        temperature=0.7,
        max_output_tokens=256,
        thinking="disabled",
        effort="low",
    )


def test_anthropic_body_omits_sampling_and_echoes_thinking_blocks() -> None:
    body = build_anthropic_body(_request())
    assert "temperature" not in body
    assert "top_p" not in body
    assert body["thinking"] == {"type": "disabled"}
    assert body["output_config"] == {"effort": "low"}
    assert body["model"] == "claude-haiku-5-5"
    assistant = body["messages"][1]
    assert assistant["content"][0]["signature"] == "sig-1"
    assert body["messages"][2]["content"][0]["type"] == "tool_result"
    assert body["tools"][0]["input_schema"]["type"] == "object"


def test_anthropic_parse_and_http_error_redacts_the_key() -> None:
    parsed = parse_anthropic_response(
        {
            "model": "claude-haiku-5-5",
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 12, "output_tokens": 4},
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "id": "toolu_9", "name": "file", "input": {"path": "a"}},
            ],
        },
        model="claude-haiku-5-5",
    )
    assert parsed.tool_calls[0].name == "file"
    assert parsed.input_tokens == 12

    secret = "sk-ant-secret"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"bad key {secret}")

    from conductor.models.anthropic import AnthropicProvider

    provider = AnthropicProvider(
        api_key=secret,
        client=httpx.Client(
            base_url="https://api.anthropic.com",
            transport=httpx.MockTransport(handler),
        ),
    )
    with pytest.raises(ProviderError) as caught:
        provider.complete(_request())
    assert secret not in str(caught.value)
    assert "401" in str(caught.value)


def test_openai_compatible_body_and_string_arguments() -> None:
    request = _request()
    request = ModelRequest(
        provider="groq",
        model="llama-test",
        system=request.system,
        messages=request.messages,
        tools=request.tools,
        temperature=0,
        max_output_tokens=128,
        thinking="disabled",
        effort="low",
    )
    body = build_openai_body(request)
    assert body["messages"][0]["role"] == "system"
    assert body["temperature"] == 0
    assert body["tools"][0]["type"] == "function"
    parsed = parse_openai_response(
        {
            "model": "llama-test",
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "shell",
                                    "arguments": '{"command": "ls"}',
                                },
                            }
                        ],
                    },
                }
            ],
        },
        model="llama-test",
        provider="groq",
    )
    assert parsed.tool_calls[0].arguments == {"command": "ls"}
    assert parsed.provider == "groq"


def test_fake_script_follows_the_transcript_not_a_counter() -> None:
    script = (
        ScriptStep(tool_name="shell", arguments={"command": "echo a"}),
        ScriptStep(answer="done"),
    )
    first = FakeProvider(script=script)
    second = FakeProvider(script=script)
    user_only = ModelRequest(
        provider="fake",
        model="fake-model",
        system="sys",
        messages=(Message(role="user", content="task"),),
        tools=(),
        temperature=0,
        max_output_tokens=32,
        thinking="disabled",
        effort="low",
    )
    assert first.complete(user_only).tool_calls[0].name == "shell"
    assert second.complete(user_only).tool_calls[0].name == "shell"
    with_assistant = ModelRequest(
        provider="fake",
        model="fake-model",
        system="sys",
        messages=(*user_only.messages, Message(role="assistant", content="")),
        tools=(),
        temperature=0,
        max_output_tokens=32,
        thinking="disabled",
        effort="low",
    )
    assert first.complete(with_assistant).content == "done"


def test_build_provider_requires_a_key_and_accepts_fake(settings: Settings) -> None:
    with pytest.raises(ConfigError):
        build_provider(settings, provider="anthropic")
    provider = build_provider(settings, provider="fake")
    assert getattr(provider, "candidates", None) == (("fake", "fake-model"),)
    assert (
        provider.complete(
            ModelRequest(
                provider="fake",
                model="fake-model",
                system="s",
                messages=(Message(role="user", content="t"),),
                tools=(),
                temperature=0,
                max_output_tokens=16,
                thinking="disabled",
                effort="low",
            )
        )
        .tool_calls[0]
        .name
        == "file"
    )
