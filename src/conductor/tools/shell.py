"""Run a shell command in the workspace.

The command is not sanitized. The agent is expected to pass shell syntax
(`|`, redirects, quotes). Day 2's container is what contains the blast
radius. Until then, two limits apply: a timeout that kills the process
group, and an environment with API keys and passwords removed so a command
cannot print `ANTHROPIC_API_KEY` back into the event log.
"""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Mapping
from typing import Any

from conductor.tools.base import ToolContext, ToolError, ToolResult, truncate

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 60.0

_SECRET_FRAGMENTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")
_SECRET_NAMES = {"DATABASE_URL"}

SHELL_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "minLength": 1, "description": "Shell command to run."},
        "timeout_seconds": {
            "type": "number",
            "minimum": 0.1,
            "maximum": MAX_TIMEOUT_SECONDS,
            "description": "Kill the command after this many seconds. Default 30.",
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}


class ShellTool:
    name = "shell"
    description = (
        "Run a shell command in the workspace directory. "
        "stdout and stderr are captured. The command is killed if it exceeds the timeout."
    )
    parameters = SHELL_PARAMETERS

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ToolError("shell requires a command string")
        timeout = arguments.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
            raise ToolError("timeout_seconds must be a number")
        timeout = float(timeout)
        if timeout <= 0 or timeout > MAX_TIMEOUT_SECONDS:
            raise ToolError(f"timeout_seconds must be between 0 and {MAX_TIMEOUT_SECONDS}")
        env = scrub_env(ctx.environ)
        # start_new_session puts the shell in its own process group so the
        # timeout can signal grandchildren (`sh -c` spawning `sleep`) and not
        # only the shell itself.
        process = subprocess.Popen(
            command,
            shell=True,
            cwd=ctx.workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            stdout, stderr = process.communicate()
            detail = _combine(stdout or "", stderr or "")
            message = f"command timed out after {timeout:g}s"
            if detail:
                message = f"{message}\n{detail}"
            return ToolResult(output=truncate(message), is_error=True)
        output = _combine(stdout, stderr)
        if process.returncode != 0:
            rendered = output or f"command exited {process.returncode}"
            if output:
                rendered = f"exit {process.returncode}\n{output}"
            return ToolResult(output=truncate(rendered), is_error=True)
        return ToolResult(output=truncate(output), is_error=False)


def scrub_env(source: Mapping[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for name, value in source.items():
        upper = name.upper()
        if upper in _SECRET_NAMES or any(fragment in upper for fragment in _SECRET_FRAGMENTS):
            continue
        cleaned[name] = value
    cleaned.setdefault("PATH", os.defpath or "/usr/bin:/bin")
    return cleaned


def _combine(stdout: str, stderr: str) -> str:
    parts = [part.rstrip("\n") for part in (stdout, stderr) if part]
    return "\n".join(parts)


def _kill_group(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        process.kill()
