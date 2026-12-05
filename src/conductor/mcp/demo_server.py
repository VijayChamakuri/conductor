"""A one-tool MCP server for tests and a local smoke check.

Tool `ping` returns the text `pong`. It speaks only the methods
`McpStdioClient` sends. Run it with:

    uv run python -m conductor.mcp.demo_server
"""

from __future__ import annotations

import json
import sys
from typing import IO, Any


def main() -> None:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        message = _read(stdin)
        if message is None:
            return
        method = str(message.get("method") or "")
        if method == "notifications/initialized":
            continue
        message_id = message.get("id")
        if method == "initialize":
            _write(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "conductor-demo", "version": "0.1.0"},
                    },
                },
            )
            continue
        if method == "tools/list":
            _write(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": {
                        "tools": [
                            {
                                "name": "ping",
                                "description": "Return the text pong.",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {},
                                    "additionalProperties": False,
                                },
                            }
                        ]
                    },
                },
            )
            continue
        if method == "tools/call":
            name = str((message.get("params") or {}).get("name") or "")
            text = "pong" if name == "ping" else f"unknown tool {name}"
            _write(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": name != "ping",
                    },
                },
            )
            continue
        if message_id is not None:
            _write(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "error": {"code": -32601, "message": f"method not found: {method}"},
                },
            )


def _write(stream: IO[bytes], payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    stream.flush()


def _read(stream: IO[bytes]) -> dict[str, Any] | None:
    header = b""
    while b"\r\n\r\n" not in header:
        chunk = stream.read(1)
        if not chunk:
            return None
        header += chunk
    text = header.split(b"\r\n\r\n", 1)[0].decode("ascii", errors="replace")
    length = 0
    for line in text.split("\r\n"):
        if line.lower().startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip())
    body = b""
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            return None
        body += chunk
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        return None
    return parsed


if __name__ == "__main__":
    main()
