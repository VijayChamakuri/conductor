"""The smallest MCP stdio client this runtime needs.

Framing is `Content-Length`, the same framing MCP inherited from LSP.
Methods used: `initialize`, `notifications/initialized`, `tools/list`,
`tools/call`. Anything else is out of scope.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from typing import IO, Any

from conductor.messages import ToolSpec
from conductor.tools.base import ToolResult


class McpError(RuntimeError):
    pass


class McpStdioClient:
    def __init__(self, argv: list[str]) -> None:
        if not argv:
            raise McpError("MCP command is empty")
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._next_id = 1
        self._specs: tuple[ToolSpec, ...] = ()
        self._start()

    def specs(self) -> tuple[ToolSpec, ...]:
        return self._specs

    def call(self, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        result = self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
        )
        if result.get("isError"):
            text = _content_text(result)
            return ToolResult(output=text or "mcp tool error", is_error=True)
        return ToolResult(output=_content_text(result), is_error=False)

    def close(self) -> None:
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait(timeout=5)

    def _start(self) -> None:
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "conductor", "version": "0.1.0"},
            },
        )
        self._notify("notifications/initialized", {})
        listed = self._request("tools/list", {})
        specs: list[ToolSpec] = []
        for item in listed.get("tools") or []:
            name = str(item.get("name") or "")
            if not name:
                continue
            schema = item.get("inputSchema") or {"type": "object", "properties": {}}
            specs.append(
                ToolSpec(
                    name=name,
                    description=str(item.get("description") or name),
                    parameters=dict(schema),
                )
            )
        self._specs = tuple(specs)

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        message_id = self._next_id
        self._next_id += 1
        self._write({"jsonrpc": "2.0", "id": message_id, "method": method, "params": params})
        while True:
            message = _read(self._proc.stdout)
            if message is None:
                err = ""
                if self._proc.stderr is not None:
                    err = self._proc.stderr.read().decode("utf-8", errors="replace")
                raise McpError(f"MCP server closed during {method}. {err}".strip())
            if message.get("id") != message_id:
                continue
            if "error" in message:
                raise McpError(f"MCP {method} failed: {message['error']}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise McpError(f"MCP {method} returned {result!r}")
            return result

    def _write(self, payload: dict[str, Any]) -> None:
        if self._proc.stdin is None:
            raise McpError("MCP server has no stdin")
        _write(self._proc.stdin, payload)


def _content_text(result: Mapping[str, Any]) -> str:
    chunks: list[str] = []
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            chunks.append(str(block.get("text") or ""))
    return "\n".join(chunks)


def _write(stream: IO[bytes], payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    stream.flush()


def _read(stream: IO[bytes] | None) -> dict[str, Any] | None:
    if stream is None:
        return None
    header = b""
    while b"\r\n\r\n" not in header:
        chunk = stream.read(1)
        if not chunk:
            return None
        header += chunk
        if len(header) > 65536:
            raise McpError("MCP header exceeded 64KiB")
    text = header.split(b"\r\n\r\n", 1)[0].decode("ascii", errors="replace")
    length = 0
    for line in text.split("\r\n"):
        if line.lower().startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip())
    body = b""
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            raise McpError("MCP stream ended before the body")
        body += chunk
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise McpError("MCP message was not an object")
    return parsed
