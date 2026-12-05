"""A scripted model.

The script is indexed by how many assistant turns are already in the
request, not by an in-memory counter. A new process resuming the same run
rebuilds the same messages from the log and therefore takes the same next
step. Tests and CI use this so they do not need an API key. The CLI uses it
when `--provider fake` is set, and writes `hello.txt` as a stand-in task.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any

from conductor.messages import ModelRequest, ModelResponse, ToolCall


@dataclass(frozen=True)
class ScriptStep:
    tool_name: str | None = None
    arguments: dict[str, Any] | None = None
    answer: str | None = None
    input_tokens: int = 20
    output_tokens: int = 10

    def __post_init__(self) -> None:
        has_tool = self.tool_name is not None
        has_answer = self.answer is not None
        if has_tool == has_answer:
            raise ValueError("a script step needs a tool call or a final answer, not both")


DEFAULT_SCRIPT: tuple[ScriptStep, ...] = (
    ScriptStep(
        tool_name="file",
        arguments={
            "operation": "write",
            "path": "hello.txt",
            "content": "hello from conductor\n",
        },
    ),
    ScriptStep(answer="Wrote hello.txt in the workspace."),
)


def load_script(path: Path) -> tuple[ScriptStep, ...]:
    """A script file in the eval gold.json format: [{"tool", "arguments"} | {"answer"}].

    `CONDUCTOR_FAKE_SCRIPT` points the fake provider at one, for a
    deterministic demo of a tool the built-in script does not call.
    """

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{path} must be a non-empty JSON list")
    steps: list[ScriptStep] = []
    for item in raw:
        if "answer" in item:
            steps.append(ScriptStep(answer=str(item["answer"])))
        else:
            steps.append(
                ScriptStep(tool_name=str(item["tool"]), arguments=dict(item.get("arguments") or {}))
            )
    return tuple(steps)


@dataclass
class FakeProvider:
    script: tuple[ScriptStep, ...] = DEFAULT_SCRIPT
    calls: int = 0
    _lock: Lock = field(default_factory=Lock)

    def complete(self, request: ModelRequest) -> ModelResponse:
        turn = sum(1 for message in request.messages if message.role == "assistant")
        step = self.script[turn] if turn < len(self.script) else ScriptStep(answer="Done.")
        with self._lock:
            self.calls += 1
        calls: tuple[ToolCall, ...]
        if step.tool_name is not None:
            calls = (
                ToolCall(
                    id=f"call_{turn}_0",
                    name=step.tool_name,
                    arguments=dict(step.arguments or {}),
                ),
            )
            content = ""
            stop_reason = "tool_use"
        else:
            calls = ()
            content = step.answer or "Done."
            stop_reason = "end_turn"
        raw = _raw_blocks(content, calls)
        return ModelResponse(
            content=content,
            tool_calls=calls,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
            model=request.model,
            provider=request.provider,
            raw_content=raw,
            stop_reason=stop_reason,
            cached=False,
        )


def _raw_blocks(content: str, calls: tuple[ToolCall, ...]) -> tuple[dict[str, Any], ...]:
    blocks: list[dict[str, Any]] = []
    if content:
        blocks.append({"type": "text", "text": content})
    for call in calls:
        blocks.append(
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.name,
                "input": call.arguments,
            }
        )
    return tuple(blocks)
