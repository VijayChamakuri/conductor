"""The canonical request every adapter contract test sends.

Tools come from schemas/tools/, the same files the executor enforces, so the
fixtures show each provider receiving those schemas in its own format.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from conductor import contracts
from conductor.messages import Message, ModelRequest, ToolCall, ToolSpec

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "providers"

ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "note": {"type": "string"}},
    "required": ["ok"],
    "additionalProperties": False,
}


def tool_from_schemas(name: str) -> ToolSpec:
    schema = contracts.load(f"tools/{name}.json")
    parameters = {
        key: value
        for key, value in schema.items()
        if key not in {"$schema", "title", "description"}
    }
    return ToolSpec(name=name, description=str(schema["description"]), parameters=parameters)


def canonical_request(
    provider: str,
    model: str,
    *,
    tools: bool = True,
    response_schema: dict[str, Any] | None = None,
) -> ModelRequest:
    return ModelRequest(
        provider=provider,
        model=model,
        system="You are a test.",
        messages=(
            Message(role="user", content="Create hello.txt"),
            Message(
                role="assistant",
                content="",
                tool_calls=(
                    ToolCall(
                        id="call_1",
                        name="file",
                        arguments={"operation": "write", "path": "hello.txt", "content": "hi\n"},
                    ),
                ),
            ),
            Message(role="tool", content="wrote hello.txt (3 bytes)", tool_call_id="call_1"),
        ),
        tools=(tool_from_schemas("shell"), tool_from_schemas("file")) if tools else (),
        temperature=0,
        max_output_tokens=256,
        thinking="disabled",
        effort="low",
        response_schema=response_schema,
    )


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))
