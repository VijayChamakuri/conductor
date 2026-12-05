"""Structured output: make the final answer match a JSON Schema.

Each adapter maps `ModelRequest.response_schema` to its provider's native
mechanism (ADR 0012). This wrapper does the part that does not trust any of
them: a response with no tool calls is the final answer, so its text must
parse as JSON and validate against the schema. If it does not, one repair
call shows the model its answer and the validation error. If that answer
fails too, the step fails with `StructuredOutputError`.

Responses that call tools are not checked; the schema is for the answer the
run ends with. A valid answer is stored as canonical JSON text.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator

from conductor.messages import Message, ModelRequest, ModelResponse
from conductor.models.base import ModelProvider, ProviderError, StructuredOutputError

REPAIR_PROMPT = (
    "Your previous reply was not valid for the required JSON Schema: {error}\n"
    "Reply again with only a JSON value that matches this schema, and nothing else:\n{schema}"
)


def schema_instruction(schema: dict[str, Any]) -> str:
    """Text for providers without a native mechanism (or when tools rule it out)."""

    return (
        "When you give your final answer (a reply without tool calls), reply with only a "
        "JSON value that matches this JSON Schema, with no prose and no code fence:\n"
        + json.dumps(schema, sort_keys=True)
    )


def check_answer(text: str, schema: dict[str, Any]) -> tuple[Any, str | None]:
    """Return (parsed value, None) when valid, else (None, why not)."""

    candidate = _strip_fence(text.strip())
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError as exc:
        return None, f"not JSON ({exc.msg} at position {exc.pos})"
    errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda error: error.path)
    if errors:
        first = errors[0]
        where = "/".join(str(part) for part in first.absolute_path) or "(root)"
        return None, f"{where}: {first.message}"
    return value, None


def validate_schema(schema: dict[str, Any]) -> None:
    """Raise ValueError when the requested schema is not itself a valid JSON Schema."""

    try:
        Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise ValueError(f"response schema is not a valid JSON Schema: {exc.message}") from exc


class StructuredOutputProvider:
    def __init__(self, inner: ModelProvider) -> None:
        self.inner = inner

    def complete(self, request: ModelRequest) -> ModelResponse:
        schema = request.response_schema
        response = self.inner.complete(request)
        if schema is None or response.tool_calls:
            return response
        value, error = check_answer(response.content, schema)
        if error is None:
            return replace(response, content=_canonical(value))
        repair = replace(
            request,
            messages=(
                *request.messages,
                Message(role="assistant", content=response.content),
                Message(
                    role="user",
                    content=REPAIR_PROMPT.format(
                        error=error, schema=json.dumps(schema, sort_keys=True)
                    ),
                ),
            ),
        )
        try:
            second = self.inner.complete(repair)
        except ProviderError as exc:
            exc.attempts += response.attempts
            raise
        attempts = response.attempts + second.attempts
        value, second_error = check_answer(second.content, schema)
        if second.tool_calls or second_error is not None:
            reason = second_error or "the repair answer called a tool"
            raise StructuredOutputError(
                f"final answer did not match the response schema after one repair: {reason}",
                attempts=attempts,
            )
        return replace(
            second,
            content=_canonical(value),
            input_tokens=response.input_tokens + second.input_tokens,
            output_tokens=response.output_tokens + second.output_tokens,
            attempts=attempts,
            repaired=True,
        )

    def close(self) -> None:
        closer = getattr(self.inner, "close", None)
        if callable(closer):
            closer()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _strip_fence(text: str) -> str:
    if text.startswith("```") and text.endswith("```"):
        inner = text[3:-3]
        newline = inner.find("\n")
        if newline != -1 and not inner[:newline].strip().startswith(("{", "[")):
            inner = inner[newline + 1 :]
        return inner.strip()
    return text
