"""Provider-neutral conversation types.

Every provider adapter translates these types. The event log stores the same
shape, so a later replay mode can rebuild a request without the provider that
originally produced it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class Message:
    """One turn in the conversation the model sees.

    `raw_content` is the provider's original assistant blocks when we have
    them. Anthropic requires thinking blocks to be echoed back unmodified;
    reconstructing a block from the visible text would break the next turn.
    """

    role: str
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    is_error: bool = False
    raw_content: tuple[dict[str, Any], ...] | None = None


@dataclass(frozen=True)
class ModelRequest:
    provider: str
    model: str
    system: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...]
    temperature: float
    max_output_tokens: int
    thinking: str
    effort: str
    # Separates independent samples that would otherwise share a cache entry.
    # Empty for ordinary runs. Eval attempts set this so pass@k is not one
    # cached answer counted k times. See docs/adr/0007-eval-methodology.md.
    cache_salt: str = ""
    # JSON Schema the final answer must match. None: free text. See ADR 0012.
    response_schema: dict[str, Any] | None = None
    # openai_compat endpoint. Part of the cache key: one model id served by
    # two different servers is two different models.
    base_url: str = ""


@dataclass(frozen=True)
class ModelResponse:
    content: str
    tool_calls: tuple[ToolCall, ...]
    input_tokens: int
    output_tokens: int
    model: str
    provider: str
    raw_content: tuple[dict[str, Any], ...]
    stop_reason: str | None
    cached: bool = False
    # Set when a fallback provider produced this response. The event log keeps
    # it so a resume can show who was asked and who answered.
    fallback_from: str | None = None
    # Provider calls this step took: retries, fallbacks, and a structured
    # output repair each count one. Zero on a cache hit.
    attempts: int = 1
    # True when the first answer failed the response schema and a repair
    # call produced this one.
    repaired: bool = False


def message_to_dict(message: Message) -> dict[str, Any]:
    return {
        "role": message.role,
        "content": message.content,
        "tool_calls": [
            {"id": call.id, "name": call.name, "arguments": call.arguments}
            for call in message.tool_calls
        ],
        "tool_call_id": message.tool_call_id,
        "is_error": message.is_error,
        "raw_content": list(message.raw_content) if message.raw_content is not None else None,
    }


def tool_spec_to_dict(spec: ToolSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "parameters": spec.parameters,
    }


def response_to_dict(response: ModelResponse) -> dict[str, Any]:
    return {
        "content": response.content,
        "tool_calls": [
            {"id": call.id, "name": call.name, "arguments": call.arguments}
            for call in response.tool_calls
        ],
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "model": response.model,
        "provider": response.provider,
        "raw_content": list(response.raw_content),
        "stop_reason": response.stop_reason,
        "cached": response.cached,
        "fallback_from": response.fallback_from,
        "attempts": response.attempts,
        "repaired": response.repaired,
    }


def response_from_dict(payload: dict[str, Any]) -> ModelResponse:
    calls = tuple(
        ToolCall(
            id=str(item["id"]),
            name=str(item["name"]),
            arguments=dict(item.get("arguments") or {}),
        )
        for item in payload.get("tool_calls") or []
    )
    raw = payload.get("raw_content") or []
    return ModelResponse(
        content=str(payload.get("content") or ""),
        tool_calls=calls,
        input_tokens=int(payload.get("input_tokens") or 0),
        output_tokens=int(payload.get("output_tokens") or 0),
        model=str(payload.get("model") or ""),
        provider=str(payload.get("provider") or ""),
        raw_content=tuple(dict(block) for block in raw),
        stop_reason=payload.get("stop_reason"),
        cached=bool(payload.get("cached")),
        fallback_from=str(payload["fallback_from"]) if payload.get("fallback_from") else None,
        attempts=int(payload.get("attempts") or 1),
        repaired=bool(payload.get("repaired")),
    )
