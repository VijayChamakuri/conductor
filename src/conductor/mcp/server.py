"""`conductor mcp serve`: Conductor as a stdio MCP server.

JSON-RPC 2.0 on stdin and stdout. Two framings are accepted and the first
message decides which one this session uses for its replies:

- newline-delimited JSON, the MCP stdio transport Claude Desktop and Cursor
  speak;
- `Content-Length` headers, which Conductor's own client
  (`conductor.mcp.stdio`) speaks.

Methods: `initialize`, `notifications/initialized`, `ping`, `tools/list`,
and `tools/call`. The tools are in `conductor.mcp.tools` and all go through
the API. A tool that fails (bad input, API refused, API down) answers with
`isError: true` and a message, as MCP asks, instead of a JSON-RPC error.
Nothing but protocol messages is written to stdout; diagnostics go to
stderr. API keys are never accepted as tool input and never echoed.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import IO, Any

from jsonschema import Draft202012Validator

from conductor import __version__
from conductor.api_client import ApiClient, ApiError, api_url
from conductor.config import ConfigError, Settings
from conductor.mcp.tools import TOOLS, McpTool

# Newest first. A client asking for one of these gets it back; otherwise the newest.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


class Framing:
    """Reads one message at a time and writes replies in the framing it saw first."""

    def __init__(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        self.reader = reader
        self.writer = writer
        self.headers: bool | None = None

    def read(self) -> dict[str, Any] | None:
        while True:
            line = self.reader.readline()
            if not line:
                return None
            if not line.strip():
                continue
            if line.lower().startswith(b"content-length:"):
                self.headers = True
                length = int(line.split(b":", 1)[1].strip())
                while True:
                    header = self.reader.readline()
                    if not header or not header.strip():
                        break
                body = self.reader.read(length)
                return _decode(body)
            if self.headers is None:
                self.headers = False
            return _decode(line)

    def write(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if self.headers:
            self.writer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        else:
            self.writer.write(body + b"\n")
        self.writer.flush()


def _decode(raw: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"_parse_error": True}
    return parsed if isinstance(parsed, dict) else {"_parse_error": True}


class McpServer:
    def __init__(
        self,
        *,
        settings: Settings,
        client_factory: Callable[[], ApiClient] | None = None,
        log: IO[str] | None = None,
    ) -> None:
        self.settings = settings
        self.client_factory = client_factory or (lambda: ApiClient(api_url()))
        self.log = log or sys.stderr
        self.tools = {tool.name: tool for tool in TOOLS}

    def serve(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        framing = Framing(reader, writer)
        while True:
            message = framing.read()
            if message is None:
                return
            reply = self.handle(message)
            if reply is not None:
                framing.write(reply)

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if message.get("_parse_error"):
            return _error(None, -32700, "parse error")
        method = message.get("method")
        message_id = message.get("id")
        if not isinstance(method, str):
            return _error(message_id, -32600, "invalid request")
        if message_id is None:
            return None  # A notification. None of them need an answer.
        params = message.get("params") or {}
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return _result(
                message_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "conductor", "version": __version__},
                },
            )
        if method == "ping":
            return _result(message_id, {})
        if method == "tools/list":
            return _result(message_id, {"tools": [_describe(tool) for tool in TOOLS]})
        if method == "tools/call":
            return _result(message_id, self.call(str(params.get("name")), params.get("arguments")))
        return _error(message_id, -32601, f"method not found: {method}")

    def call(self, name: str, arguments: object) -> dict[str, Any]:
        tool = self.tools.get(name)
        if tool is None:
            return _tool_error(f"unknown tool {name!r}")
        if arguments is None:
            arguments = {}
        problem = _first_error(tool.input_schema, arguments)
        if problem is not None:
            return _tool_error(f"invalid arguments for {name}: {problem}")
        assert isinstance(arguments, dict)
        client = self.client_factory()
        try:
            output = tool.handler(client, self.settings, arguments)
        except (ApiError, ConfigError, ValueError) as exc:
            return _tool_error(str(exc))
        finally:
            client.close()
        problem = _first_error(tool.output_schema, output)
        if problem is not None:
            # A bug on our side, not the caller's. Say so rather than return
            # something the declared outputSchema does not allow.
            print(f"conductor mcp: {name} output failed its schema: {problem}", file=self.log)
            return _tool_error(f"{name} produced an invalid result: {problem}")
        return {
            "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}],
            "structuredContent": output,
            "isError": False,
        }


def _describe(tool: McpTool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
        "outputSchema": tool.output_schema,
    }


def _first_error(schema: dict[str, Any], value: object) -> str | None:
    errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda e: list(e.path))
    if not errors:
        return None
    where = "/".join(str(part) for part in errors[0].absolute_path) or "(root)"
    return f"{where}: {errors[0].message}"


def _tool_error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _result(message_id: object, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: object, code: int, text: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}


def main(settings: Settings) -> None:
    McpServer(settings=settings).serve(sys.stdin.buffer, sys.stdout.buffer)
