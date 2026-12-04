"""Read, write, and patch files inside the run workspace.

`patch` replaces a single exact occurrence of `old_string`. A match that
appears twice is an error, because a silent first-match replace is how an
agent corrupts the wrong function and then believes it succeeded.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conductor.tools.base import ToolContext, ToolError, ToolResult, safe_workspace_path, truncate

MAX_READ_BYTES = 1_000_000

# One object, no top-level oneOf/allOf/anyOf. Anthropic rejects those
# combinators on a tool's input_schema (HTTP 400, tools.N.custom.input_schema)
# before the model is called. Which fields each operation needs is checked
# in FileTool.execute and returned as a tool error the model can read.
FILE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "operation": {
            "type": "string",
            "enum": ["read", "write", "patch"],
            "description": (
                "read needs path. write also needs content. "
                "patch also needs old_string and new_string."
            ),
        },
        "path": {"type": "string", "minLength": 1},
        "content": {
            "type": "string",
            "description": "Full new contents. Required for write.",
        },
        "old_string": {
            "type": "string",
            "minLength": 1,
            "description": "Exact text to replace. Required for patch. Must match once.",
        },
        "new_string": {
            "type": "string",
            "description": "Replacement text. Required for patch.",
        },
    },
    "required": ["operation", "path"],
    "additionalProperties": False,
}


class FileTool:
    name = "file"
    description = (
        "Read, write, or patch a text file inside the workspace. "
        "Paths are relative. patch replaces one exact occurrence of old_string."
    )
    parameters = FILE_PARAMETERS

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        operation = arguments.get("operation")
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str):
            raise ToolError("file requires a path string")
        path = safe_workspace_path(ctx.workspace, raw_path)
        if operation == "read":
            return _read(path)
        if operation == "write":
            content = arguments.get("content")
            if not isinstance(content, str):
                raise ToolError("write requires content")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            return ToolResult(output=f"wrote {raw_path} ({len(content)} bytes)", is_error=False)
        if operation == "patch":
            old = arguments.get("old_string")
            new = arguments.get("new_string")
            if not isinstance(old, str) or not old:
                raise ToolError("patch requires a non-empty old_string")
            if not isinstance(new, str):
                raise ToolError("patch requires new_string")
            return _patch(path, raw_path, old, new)
        raise ToolError("operation must be read, write, or patch")


def _read(path: Path) -> ToolResult:
    if not path.is_file():
        return ToolResult(output=f"no such file: {path.name}", is_error=True)
    data = path.read_bytes()
    if len(data) > MAX_READ_BYTES:
        return ToolResult(output=f"file is larger than {MAX_READ_BYTES} bytes", is_error=True)
    text = data.decode("utf-8", errors="replace")
    return ToolResult(output=truncate(text), is_error=False)


def _patch(path: Path, raw_path: str, old: str, new: str) -> ToolResult:
    if not path.is_file():
        return ToolResult(output=f"no such file: {raw_path}", is_error=True)
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count == 0:
        return ToolResult(output="old_string was not found", is_error=True)
    if count > 1:
        return ToolResult(
            output=f"old_string matched {count} times; patch requires a unique match",
            is_error=True,
        )
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return ToolResult(output=f"patched {raw_path}", is_error=False)
