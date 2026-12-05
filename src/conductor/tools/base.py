"""Tool contracts.

Day 2 will run these inside a container. The loop only sees `ToolExecutor`,
so the sandbox can change without changing the event types. `LocalExecutor`
is the Day 1 implementation: it runs on this machine, inside the run's
workspace directory, with no container boundary. Treat that as unsandboxed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from conductor.messages import ToolSpec


@dataclass(frozen=True)
class ToolResult:
    output: str
    is_error: bool
    # Egress decisions the sandbox's proxy made during this call: host, port,
    # method, allowed. Recorded on the Observation. Never paths or bodies.
    egress: tuple[dict[str, Any], ...] = ()


@dataclass
class ToolContext:
    workspace: Path
    environ: Mapping[str, str]


class Tool(Protocol):
    name: str
    description: str
    parameters: dict[str, Any]

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


def spec_of(tool: Tool) -> ToolSpec:
    return ToolSpec(name=tool.name, description=tool.description, parameters=tool.parameters)


class ToolError(Exception):
    """A tool refused its arguments. Recorded as an error observation."""


def safe_workspace_path(workspace: Path, raw: str) -> Path:
    """Resolve `raw` and require it to stay inside `workspace`.

    `Path.resolve` follows symlinks, so a link inside the workspace that
    points outside it is rejected too. The check is on the resolved path,
    not on the spelling of the input.
    """

    if not raw or raw.startswith(("/", "\\")):
        raise ToolError("path must be relative to the workspace")
    parts = Path(raw).parts
    if any(part == ".." for part in parts):
        raise ToolError("path must stay inside the workspace")
    root = workspace.resolve()
    candidate = (root / raw).resolve()
    if candidate != root and root not in candidate.parents:
        raise ToolError("path escapes the workspace")
    return candidate


def truncate(text: str, limit: int = 16_000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated]"
