"""HTTP GET and POST.

Redirects are not followed. A 302 is the observation, not an invitation to
visit whatever host it names. Response bodies are capped so a large download
cannot fill the event log.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx

from conductor.tools.base import ToolContext, ToolError, ToolResult, truncate

DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_TIMEOUT_SECONDS = 30.0
MAX_BODY_BYTES = 64 * 1024

HTTP_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "method": {"type": "string", "enum": ["GET", "POST"]},
        "url": {"type": "string", "minLength": 1},
        "headers": {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": "Optional request headers.",
        },
        "body": {"type": "string", "description": "Raw request body. POST only."},
        "timeout_seconds": {
            "type": "number",
            "minimum": 0.1,
            "maximum": MAX_TIMEOUT_SECONDS,
        },
    },
    "required": ["method", "url"],
    "additionalProperties": False,
}


class HttpTool:
    name = "http"
    description = (
        "Send an HTTP GET or POST request and return the status and body. "
        "Only http and https URLs are allowed. Redirects are not followed."
    )
    parameters = HTTP_PARAMETERS

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx  # The HTTP tool does not touch the workspace.
        method = arguments.get("method")
        url = arguments.get("url")
        if method not in {"GET", "POST"}:
            raise ToolError("method must be GET or POST")
        if not isinstance(url, str):
            raise ToolError("url must be a string")
        scheme = urlparse(url).scheme.lower()
        if scheme not in {"http", "https"}:
            raise ToolError("url scheme must be http or https")
        timeout = arguments.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
            raise ToolError("timeout_seconds must be a number")
        timeout = float(timeout)
        if timeout <= 0 or timeout > MAX_TIMEOUT_SECONDS:
            raise ToolError(f"timeout_seconds must be between 0 and {MAX_TIMEOUT_SECONDS}")
        headers = arguments.get("headers") or {}
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            raise ToolError("headers must be an object of strings")
        body = arguments.get("body")
        if body is not None and not isinstance(body, str):
            raise ToolError("body must be a string")
        if method == "GET" and body:
            raise ToolError("GET does not take a body")
        client = self._client or httpx.Client(timeout=timeout, follow_redirects=False)
        owns_client = self._client is None
        try:
            try:
                response = client.request(
                    method,
                    url,
                    headers=headers,
                    content=body if method == "POST" else None,
                    timeout=timeout,
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                return ToolResult(output=f"request failed: {exc}", is_error=True)
            # Read before closing. The body is buffered, but keep the read
            # next to the call so a streaming change later cannot dangle.
            raw = response.content[: MAX_BODY_BYTES + 1]
            status = response.status_code
        finally:
            if owns_client:
                client.close()
        truncated = len(raw) > MAX_BODY_BYTES
        text = raw[:MAX_BODY_BYTES].decode("utf-8", errors="replace")
        lines = [f"HTTP {status}", text]
        if truncated:
            lines.append("...[truncated]")
        return ToolResult(output=truncate("\n".join(lines)), is_error=status >= 400)
