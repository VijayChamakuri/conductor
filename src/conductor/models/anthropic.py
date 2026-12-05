"""Anthropic Messages API adapter.

Day 1 defaults to Claude Haiku 5.5 with thinking disabled and effort `low`.
Haiku 5.5 rejects `temperature` / `top_p` / `top_k` (and API version
2026-10-21 rejects them on every model), so this adapter does not send
sampling parameters. Determinism comes from the response cache and from the
recorded event log, not from a temperature of zero.

Thinking blocks, when the model emits them, are stored as `raw_content` and
sent back unchanged. Reconstructing them from the visible text would make
the following tool-result turn fail.

Structured output is forced tool use: the response schema becomes a tool
named `structured_output` and `tool_choice` makes the model call some tool,
so its final answer arrives as that tool's input. With adaptive thinking
forced tool choice is not allowed, so the tool is offered with `auto` and
the router's validation and repair do the rest (ADR 0012).
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from conductor.messages import Message, ModelRequest, ModelResponse, ToolCall, ToolSpec
from conductor.models.base import ProviderError
from conductor.models.http import post_json

ANTHROPIC_VERSION = "2026-10-21"
ANTHROPIC_URL = "https://api.anthropic.com"
STRUCTURED_TOOL = "structured_output"


class AnthropicProvider:
    def __init__(
        self,
        *,
        api_key: str,
        client: httpx.Client | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._api_key = api_key
        self._client = client or httpx.Client(base_url=ANTHROPIC_URL, timeout=timeout_seconds)
        self._owns_client = client is None

    def __repr__(self) -> str:
        return "AnthropicProvider(api_key='***')"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def complete(self, request: ModelRequest) -> ModelResponse:
        payload = post_json(
            self._client,
            "/v1/messages",
            provider="anthropic",
            headers={
                "x-api-key": self._api_key,
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
            },
            body=build_anthropic_body(request),
            secrets=(self._api_key,),
        )
        return parse_anthropic_response(payload, model=request.model)


def build_anthropic_body(request: ModelRequest) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": request.model,
        "max_tokens": request.max_output_tokens,
        "system": request.system,
        "messages": anthropic_messages(request.messages),
        "tools": [anthropic_tool(spec) for spec in request.tools],
    }
    if request.response_schema is not None:
        body["tools"].append(
            {
                "name": STRUCTURED_TOOL,
                "description": (
                    "Give your final answer by calling this tool. Its input is the answer."
                ),
                "input_schema": request.response_schema,
            }
        )
        if request.thinking != "disabled":
            body["tool_choice"] = {"type": "auto"}
        elif request.tools:
            body["tool_choice"] = {"type": "any"}
        else:
            body["tool_choice"] = {"type": "tool", "name": STRUCTURED_TOOL}
    # `display` is illegal together with thinking disabled. Effort is the
    # cost dial: low asks for a short answer and fewer tool calls.
    if request.thinking == "disabled":
        body["thinking"] = {"type": "disabled"}
    else:
        body["thinking"] = {"type": "adaptive"}
    body["output_config"] = {"effort": request.effort}
    return body


def anthropic_messages(messages: tuple[Message, ...] | list[Message]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "assistant":
            converted.append({"role": "assistant", "content": assistant_blocks(message)})
            continue
        if message.role == "tool":
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": message.tool_call_id,
                "content": message.content,
            }
            if message.is_error:
                block["is_error"] = True
            if (
                converted
                and converted[-1]["role"] == "user"
                and isinstance(converted[-1]["content"], list)
            ):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
            continue
        if message.role == "user":
            converted.append({"role": "user", "content": message.content})
            continue
        raise ProviderError(f"cannot send message role {message.role!r} to anthropic")
    return converted


def assistant_blocks(message: Message) -> list[dict[str, Any]]:
    # Only echo blocks that are Anthropic's own. A turn answered by another
    # provider (a fallback) has raw parts in that provider's shape.
    if message.raw_content and all("type" in block for block in message.raw_content):
        return [dict(block) for block in message.raw_content]
    blocks: list[dict[str, Any]] = []
    if message.content:
        blocks.append({"type": "text", "text": message.content})
    for call in message.tool_calls:
        blocks.append(
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.name,
                "input": call.arguments,
            }
        )
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    return blocks


def anthropic_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "input_schema": spec.parameters,
    }


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def parse_anthropic_response(payload: dict[str, Any], *, model: str) -> ModelResponse:
    raw_blocks = payload.get("content")
    if not isinstance(raw_blocks, list):
        raise ProviderError("anthropic response did not include a content list")
    texts: list[str] = []
    calls: list[ToolCall] = []
    raw: list[dict[str, Any]] = []
    structured: str | None = None
    for block in raw_blocks:
        if not isinstance(block, dict) or "type" not in block:
            raise ProviderError("anthropic content block was not an object")
        block_type = str(block["type"])
        if block_type == "tool_use" and block.get("name") == STRUCTURED_TOOL:
            # The final answer, not a tool to run. It is kept out of
            # raw_content so a later turn never echoes a tool_use that has
            # no tool_result.
            structured = json.dumps(block.get("input"), ensure_ascii=False, sort_keys=True)
            continue
        raw.append(dict(block))
        if block_type == "text":
            texts.append(str(block.get("text") or ""))
        elif block_type == "tool_use":
            arguments = block.get("input")
            if not isinstance(arguments, dict):
                arguments = {}
            call_id = block.get("id")
            name = block.get("name")
            if not isinstance(call_id, str) or not isinstance(name, str):
                raise ProviderError("anthropic tool_use block was missing id or name")
            calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
    raw_usage = payload.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    input_tokens = (
        _count(usage.get("input_tokens"))
        + _count(usage.get("cache_read_input_tokens"))
        + _count(usage.get("cache_creation_input_tokens"))
    )
    output_tokens = _count(usage.get("output_tokens"))
    stop_reason = payload.get("stop_reason")
    return ModelResponse(
        content=structured if structured is not None else "".join(texts),
        tool_calls=tuple(calls),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        model=str(payload.get("model") or model),
        provider="anthropic",
        raw_content=tuple(raw),
        stop_reason=str(stop_reason) if stop_reason is not None else None,
        cached=False,
    )
