"""Run MCP tools through the same executor interface as local and Docker tools."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from conductor.mcp.stdio import McpStdioClient
from conductor.messages import ToolSpec
from conductor.tools.base import ToolContext, ToolResult
from conductor.tools.executor import ToolExecutor


class McpToolExecutor:
    """Built-in tools first. An MCP tool whose name collides is refused at start."""

    def __init__(self, inner: ToolExecutor, client: McpStdioClient) -> None:
        self._inner = inner
        self._client = client
        builtin = {spec.name for spec in inner.specs()}
        collisions = [spec.name for spec in client.specs() if spec.name in builtin]
        if collisions:
            client.close()
            names = ", ".join(collisions)
            raise ValueError(f"MCP tool name collides with a built-in tool: {names}")
        self._mcp = {spec.name: spec for spec in client.specs()}

    def prepare(self, workspace: Path, environ: Mapping[str, str]) -> None:
        prepare = getattr(self._inner, "prepare", None)
        if callable(prepare):
            prepare(workspace, environ)

    def specs(self) -> tuple[ToolSpec, ...]:
        return self._inner.specs() + tuple(self._mcp.values())

    def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if name in self._mcp:
            del ctx
            return self._client.call(name, arguments)
        return self._inner.execute(name, arguments, ctx)

    def close(self) -> None:
        try:
            self._client.close()
        finally:
            close = getattr(self._inner, "close", None)
            if callable(close):
                close()
