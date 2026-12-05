"""Gemini API adapter (generateContent).

The key goes in the `x-goog-api-key` header, never in the URL, so it cannot
leak through a logged request line. Tools become `functionDeclarations`.
Gemini's schema dialect is an OpenAPI subset, so each schema is reduced to
the keys it accepts; the full schema is still what the executor and the
router validate against.

Gemini may omit ids on function calls. Missing ids are derived from the turn
and the call's position, the same way the fake provider names its calls, so
a resumed run names them the same way.

Model turns can carry `thoughtSignature` parts that must be sent back as
they came. They are stored as `raw_content` and echoed only when they are
Gemini parts (no `type` key); a turn another provider answered is rebuilt
from its text and tool calls.

Structured output is `responseMimeType: application/json` with a
`responseSchema`. Gemini does not combine that with function calling, so
when the request has tools the schema goes into the system instruction
instead and the router's validation does the enforcing (ADR 0012).
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from conductor.messages import Message, ModelRequest, ModelResponse, ToolCall, ToolSpec
from conductor.models.base import ProviderError
from conductor.models.http import post_json
from conductor.models.quota import QuotaLimiter
from conductor.models.structured import schema_instruction

GEMINI_URL = "https://generativelanguage.googleapis.com"

# Keys Gemini's Schema object accepts. Everything else (additionalProperties,
# $schema, const, ...) is dropped before sending.
_SCHEMA_KEYS = frozenset(
    {
        "type",
        "format",
        "title",
        "description",
        "nullable",
        "enum",
        "items",
        "minItems",
        "maxItems",
        "properties",
        "required",
        "minProperties",
        "maxProperties",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "anyOf",
        "propertyOrdering",
        "default",
    }
)


class GeminiProvider:
    def __init__(
        self,
        *,
        api_key: str,
        client: httpx.Client | None = None,
        timeout_seconds: float = 60.0,
        base_url: str = GEMINI_URL,
        seed: int | None = None,
        limiter: QuotaLimiter | None = None,
    ) -> None:
        self._api_key = api_key
        self._seed = seed
        self._limiter = limiter
        self._owns_client = client is None
        self._client = client or httpx.Client(base_url=base_url, timeout=timeout_seconds)

    def __repr__(self) -> str:
        return "GeminiProvider(api_key='***')"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def complete(self, request: ModelRequest) -> ModelResponse:
        body = build_gemini_body(request)
        if self._seed is not None:
            body["generationConfig"]["seed"] = self._seed
        if self._limiter is not None:
            self._limiter.acquire(len(json.dumps(body, ensure_ascii=False).encode("utf-8")))
        payload = post_json(
            self._client,
            f"/v1beta/models/{quote(request.model, safe='')}:generateContent",
            provider="gemini",
            headers={"x-goog-api-key": self._api_key, "content-type": "application/json"},
            body=body,
            secrets=(self._api_key,),
            check_error=self._check_quota,
        )
        turn = sum(1 for message in request.messages if message.role == "assistant")
        return parse_gemini_response(payload, model=request.model, turn=turn)

    def _check_quota(self, response: httpx.Response) -> None:
        if self._limiter is None or response.status_code != 429:
            return
        try:
            error = response.json()["error"]
        except (ValueError, KeyError, TypeError):
            return
        if not isinstance(error, dict) or error.get("status") != "RESOURCE_EXHAUSTED":
            return
        # Use Google QuotaFailure metadata. Minute limits and unspecified 429s
        # stay in the regular Retry-After/jitter path.
        for detail in error.get("details") or []:
            if not isinstance(detail, dict) or detail.get("@type") != (
                "type.googleapis.com/google.rpc.QuotaFailure"
            ):
                continue
            for violation in detail.get("violations") or []:
                if not isinstance(violation, dict):
                    continue
                quota = " ".join(str(violation.get(key, "")) for key in ("quotaId", "quotaMetric"))
                if re.search(r"per[_ -]?day|daily|(?:^|\W)rpd(?:$|\W)", quota, re.I):
                    raise self._limiter.block_day()

        message = error.get("message")
        if isinstance(message, str) and re.search(
            r"daily request (?:limit|quota)|requests per day (?:limit|quota)"
            r"|quota.+requests per day",
            message,
            re.I,
        ):
            raise self._limiter.block_day()


def build_gemini_body(request: ModelRequest) -> dict[str, Any]:
    system = request.system
    generation: dict[str, Any] = {
        "temperature": request.temperature,
        "maxOutputTokens": request.max_output_tokens,
    }
    if request.response_schema is not None:
        if request.tools:
            system = f"{system}\n\n{schema_instruction(request.response_schema)}"
        else:
            generation["responseMimeType"] = "application/json"
            generation["responseSchema"] = gemini_schema(request.response_schema)
    body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": gemini_contents(request.messages),
        "generationConfig": generation,
    }
    if request.tools:
        body["tools"] = [
            {"functionDeclarations": [gemini_function(spec) for spec in request.tools]}
        ]
    return body


def gemini_contents(messages: tuple[Message, ...] | list[Message]) -> list[dict[str, Any]]:
    names: dict[str, str] = {}
    contents: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "user":
            contents.append({"role": "user", "parts": [{"text": message.content}]})
            continue
        if message.role == "assistant":
            for call in message.tool_calls:
                names[call.id] = call.name
            contents.append({"role": "model", "parts": _model_parts(message)})
            continue
        if message.role == "tool":
            name = names.get(message.tool_call_id or "")
            if name is None:
                raise ProviderError("gemini tool result has no matching function call")
            result_key = "error" if message.is_error else "output"
            part = {"functionResponse": {"name": name, "response": {result_key: message.content}}}
            if (
                contents
                and contents[-1]["role"] == "user"
                and _all_function_responses(contents[-1])
            ):
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})
            continue
        raise ProviderError(f"cannot send message role {message.role!r} to gemini")
    return contents


def _all_function_responses(content: dict[str, Any]) -> bool:
    return all("functionResponse" in part for part in content["parts"])


def _model_parts(message: Message) -> list[dict[str, Any]]:
    if message.raw_content and not any("type" in part for part in message.raw_content):
        return [dict(part) for part in message.raw_content]
    parts: list[dict[str, Any]] = []
    if message.content:
        parts.append({"text": message.content})
    for call in message.tool_calls:
        parts.append({"functionCall": {"name": call.name, "args": call.arguments}})
    if not parts:
        parts.append({"text": ""})
    return parts


def gemini_function(spec: ToolSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "parameters": gemini_schema(spec.parameters),
    }


def gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Reduce a JSON Schema to the subset Gemini's Schema object accepts."""

    reduced: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "type" and isinstance(value, list):
            kinds = [kind for kind in value if kind != "null"]
            if kinds:
                reduced["type"] = kinds[0]
            if "null" in value:
                reduced["nullable"] = True
            continue
        if key not in _SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            reduced[key] = {name: gemini_schema(sub) for name, sub in value.items()}
        elif key == "items" and isinstance(value, dict):
            reduced[key] = gemini_schema(value)
        elif key == "anyOf" and isinstance(value, list):
            reduced[key] = [gemini_schema(sub) for sub in value if isinstance(sub, dict)]
        else:
            reduced[key] = value
    return reduced


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def parse_gemini_response(payload: dict[str, Any], *, model: str, turn: int) -> ModelResponse:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        feedback = payload.get("promptFeedback")
        raise ProviderError(f"gemini returned no candidates: {json.dumps(feedback)[:300]}")
    first = candidates[0]
    if not isinstance(first, dict):
        raise ProviderError("gemini candidate was not an object")
    content = first.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        parts = []
    texts: list[str] = []
    calls: list[ToolCall] = []
    raw: list[dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, dict):
            raise ProviderError("gemini part was not an object")
        raw.append(dict(part))
        if part.get("thought"):
            continue
        if isinstance(part.get("text"), str):
            texts.append(part["text"])
        call = part.get("functionCall")
        if isinstance(call, dict):
            name = call.get("name")
            if not isinstance(name, str) or not name:
                raise ProviderError("gemini functionCall was missing a name")
            args = call.get("args")
            call_id = call.get("id")
            calls.append(
                ToolCall(
                    id=call_id
                    if isinstance(call_id, str) and call_id
                    else f"call_{turn}_{len(calls)}",
                    name=name,
                    arguments=dict(args) if isinstance(args, dict) else {},
                )
            )
    raw_usage = payload.get("usageMetadata")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    finish = first.get("finishReason")
    return ModelResponse(
        content="".join(texts),
        tool_calls=tuple(calls),
        input_tokens=_count(usage.get("promptTokenCount")),
        # Thinking tokens are billed as output.
        output_tokens=_count(usage.get("candidatesTokenCount"))
        + _count(usage.get("thoughtsTokenCount")),
        model=str(payload.get("modelVersion") or model),
        provider="gemini",
        raw_content=tuple(raw),
        stop_reason=str(finish) if finish is not None else None,
        cached=False,
    )
