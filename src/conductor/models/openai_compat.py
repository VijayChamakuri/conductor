"""One adapter for OpenAI-style chat completions endpoints.

`openai` is OpenAI itself. `openai_compat` is any server that speaks the
same shape at a base URL you choose: a local vLLM or Ollama, Groq, or the
checkpoint a later milestone trains and serves. Keeping them in one class is
the point: adding a host is a base URL and a key, not a new agent loop.
Tool arguments come back as a JSON string on some servers and as an object
on others; both are accepted.

The two dialects differ only where the APIs do. OpenAI takes
`max_completion_tokens`; most compatible servers still read `max_tokens`.
Structured output is `response_format: json_schema` on both. A compatible
server that rejects that field (HTTP 400 or 422) is asked once more with the
schema in the system prompt instead; the router validates either way.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import httpx

from conductor.messages import Message, ModelRequest, ModelResponse, ToolCall, ToolSpec
from conductor.models.base import ProviderError
from conductor.models.http import post_json
from conductor.models.structured import schema_instruction

DIALECTS = ("openai", "compat")


class OpenAICompatProvider:
    def __init__(
        self,
        *,
        provider_name: str,
        api_key: str,
        base_url: str,
        client: httpx.Client | None = None,
        timeout_seconds: float = 60.0,
        dialect: str = "compat",
    ) -> None:
        if dialect not in DIALECTS:
            raise ValueError(f"dialect must be one of {DIALECTS}")
        self.provider_name = provider_name
        self.dialect = dialect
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
        body = build_openai_body(request, dialect=self.dialect)
        try:
            payload = self._post(body)
        except ProviderError as exc:
            if not (
                self.dialect == "compat" and "response_format" in body and exc.status in {400, 422}
            ):
                raise
            # This server does not take json_schema. Say it in the prompt
            # instead and let the router validate the answer.
            payload = self._post(build_openai_body(request, dialect=self.dialect, prompted=True))
            parsed = parse_openai_response(
                payload, model=request.model, provider=self.provider_name
            )
            return replace(parsed, attempts=2)
        return parse_openai_response(payload, model=request.model, provider=self.provider_name)

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["authorization"] = f"Bearer {self._api_key}"
        return post_json(
            self._client,
            "/chat/completions",
            provider=self.provider_name,
            headers=headers,
            body=body,
            secrets=(self._api_key,),
        )


def build_openai_body(
    request: ModelRequest,
    *,
    dialect: str = "compat",
    prompted: bool = False,
) -> dict[str, Any]:
    system = request.system
    if request.response_schema is not None and prompted:
        system = f"{system}\n\n{schema_instruction(request.response_schema)}"
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for message in request.messages:
        messages.append(openai_message(message))
    body: dict[str, Any] = {
        "model": request.model,
        "temperature": request.temperature,
        "messages": messages,
        "stream": False,
    }
    if dialect == "openai":
        body["max_completion_tokens"] = request.max_output_tokens
    else:
        body["max_tokens"] = request.max_output_tokens
    if request.tools:
        body["tools"] = [openai_tool(spec) for spec in request.tools]
    if request.response_schema is not None and not prompted:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "final_answer",
                "schema": request.response_schema,
                # Strict mode requires every property to be required and
                # additionalProperties false. Callers' schemas need not be;
                # the router validates the answer either way.
                "strict": False,
            },
        }
    return body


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
