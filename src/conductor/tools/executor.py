"""Validate arguments, then run the named tool.

JSON Schema is checked here so a model that invents a field gets an error
observation instead of a traceback. The check uses the same schema we send
to the model, so the contract the model was shown is the contract we enforce.
"""

from __future__ import annotations

from typing import Any, Protocol

import jsonschema

from conductor.messages import ToolSpec
from conductor.tools.base import Tool, ToolContext, ToolError, ToolResult, spec_of, truncate
from conductor.tools.files import FileTool
from conductor.tools.http_tool import HttpTool
from conductor.tools.shell import ShellTool


class ToolExecutor(Protocol):
    def specs(self) -> tuple[ToolSpec, ...]: ...

    def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


class LocalExecutor:
    """Run tools in this process, inside the run workspace.

    A Docker-backed executor can implement the same two methods. The event
    log does not record which executor ran, only the tool name, arguments,
    and observation.
    """

    def __init__(self, tools: tuple[Tool, ...] | None = None) -> None:
        chosen = tools if tools is not None else (ShellTool(), FileTool(), HttpTool())
        self._tools = {tool.name: tool for tool in chosen}

    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(spec_of(tool) for tool in self._tools.values())

    def argument_error(self, name: str, arguments: dict[str, Any]) -> str | None:
        tool = self._tools.get(name)
        if tool is None:
            return f"unknown tool {name!r}"
        try:
            jsonschema.validate(instance=arguments, schema=tool.parameters)
        except jsonschema.ValidationError as exc:
            return f"invalid arguments: {exc.message}"
        return None

    def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        error = self.argument_error(name, arguments)
        if error is not None:
            return ToolResult(output=error, is_error=True)
        tool = self._tools[name]
        try:
            result = tool.execute(dict(arguments), ctx)
        except ToolError as exc:
            return ToolResult(output=str(exc), is_error=True)
        return ToolResult(output=truncate(result.output), is_error=result.is_error)
