"""One adapter for OpenAI-compatible chat completions endpoints.

OpenAI, Groq, Ollama, and Gemini's OpenAI-compat endpoint all speak this
shape. Keeping them in one class is the point: adding a host is a base URL
and a key, not a new agent loop. Tool arguments come back as a JSON string
on some servers and as an object on others; both are accepted.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from conductor.messages import Message, ModelRequest, ModelResponse, ToolCall, ToolSpec
from conductor.models.base import ProviderError


class OpenAICompatProvider:
    def __init__(
        self,
        *,
        provider_name: str,
        api_key: str,
        base_url: str,
        client: httpx.Client | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.provider_name = provider_name
        self._api_key = api_key
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout_seconds,
        )

    def __repr__(self) -> str:
        return f"OpenAICompatProvider(provider={self.provider_name!r}, api_key='***')"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def complete(self, request: ModelRequest) -> ModelResponse:
        body = build_openai_body(request)
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["authorization"] = f"Bearer {self._api_key}"
        try:
            response = self._client.post("/chat/completions", headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.provider_name} request failed: {exc}") from exc
        if response.status_code >= 400:
            detail = response.text[:500]
            if self._api_key:
                detail = detail.replace(self._api_key, "***")
            raise ProviderError(f"{self.provider_name} HTTP {response.status_code}: {detail}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError(f"{self.provider_name} returned a non-JSON body") from exc
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider_name} returned a JSON value that was not an object"
            )
        return parse_openai_response(payload, model=request.model, provider=self.provider_name)


def build_openai_body(request: ModelRequest) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": request.system}]
    for message in request.messages:
        messages.append(openai_message(message))
    return {
        "model": request.model,
        "temperature": request.temperature,
        "max_tokens": request.max_output_tokens,
        "messages": messages,
        "tools": [openai_tool(spec) for spec in request.tools],
        "stream": False,
    }


def openai_message(message: Message) -> dict[str, Any]:
    if message.role == "tool":
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id,
            "content": message.content,
        }
    if message.role == "assistant" and message.tool_calls:
        payload: dict[str, Any] = {
            "role": "assistant",
            "content": message.content or None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in message.tool_calls
            ],
        }
        return payload
    if message.role not in {"user", "assistant", "system"}:
        raise ProviderError(
            f"cannot send message role {message.role!r} to an OpenAI-compatible API"
        )
    return {"role": message.role, "content": message.content}


def openai_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        },
    }


def parse_openai_response(payload: dict[str, Any], *, model: str, provider: str) -> ModelResponse:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ProviderError(f"{provider} response did not include choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise ProviderError(f"{provider} choice was not an object")
    message = first.get("message")
    if not isinstance(message, dict):
        raise ProviderError(f"{provider} choice did not include a message")
    content = message.get("content")
    text = content if isinstance(content, str) else ""
    calls: list[ToolCall] = []
    for index, raw_call in enumerate(message.get("tool_calls") or []):
        if not isinstance(raw_call, dict):
            raise ProviderError(f"{provider} tool call was not an object")
        function = raw_call.get("function")
        if not isinstance(function, dict):
            raise ProviderError(f"{provider} tool call was missing a function object")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise ProviderError(f"{provider} tool call was missing a name")
        arguments = _parse_arguments(function.get("arguments"), provider)
        call_id = raw_call.get("id")
        calls.append(
            ToolCall(
                id=call_id if isinstance(call_id, str) and call_id else f"call_{index}",
                name=name,
                arguments=arguments,
            )
        )
    raw_usage = payload.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    finish = first.get("finish_reason")
    return ModelResponse(
        content=text,
        tool_calls=tuple(calls),
        input_tokens=_count(usage.get("prompt_tokens")),
        output_tokens=_count(usage.get("completion_tokens")),
        model=str(payload.get("model") or model),
        provider=provider,
        raw_content=(),
        stop_reason=str(finish) if finish is not None else None,
        cached=False,
    )


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _parse_arguments(raw: object, provider: str) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"{provider} tool arguments were not valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ProviderError(f"{provider} tool arguments were not a JSON object")
        return parsed
    raise ProviderError(f"{provider} tool arguments had an unexpected type")
