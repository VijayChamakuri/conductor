"""Tool runner that executes inside the sandbox container.

This file is mounted into the container and run with the image's Python.
It must not import the conductor package: the image does not have it installed.
The host sends one JSON object on stdin and reads one JSON object on stdout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

WORKSPACE = Path(os.environ.get("CONDUCTOR_GUEST_WORKSPACE", "/workspace"))
MAX_WRITE_BYTES = 1_000_000
MAX_OUTPUT = 16_000


def main() -> None:
    if "--ready" in sys.argv:
        print("conductor-ready", flush=True)
    try:
        request = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        _emit(f"guest received invalid JSON: {exc}", True)
        return
    if not isinstance(request, dict):
        _emit("guest request was not an object", True)
        return
    name = request.get("tool")
    arguments = request.get("arguments") or {}
    if not isinstance(arguments, dict):
        _emit("arguments were not an object", True)
        return
    try:
        if name == "shell":
            output, is_error = _shell(arguments)
        elif name == "file":
            output, is_error = _file(arguments)
        elif name == "http":
            output, is_error = _http(arguments)
        else:
            output, is_error = (f"unknown tool {name!r}", True)
    except Exception as exc:  # the host turns this into a tool error, not a crash
        output, is_error = (f"{type(exc).__name__}: {exc}", True)
    _emit(output, is_error)


def _emit(output: str, is_error: bool) -> None:
    json.dump({"output": _truncate(output), "is_error": is_error}, sys.stdout)
    sys.stdout.write("\n")


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return text[:MAX_OUTPUT] + "\n...[truncated]"


def _shell(arguments: dict[str, Any]) -> tuple[str, bool]:
    command = arguments.get("command")
    if not isinstance(command, str) or not command.strip():
        return "shell requires a command string", True
    process = subprocess.Popen(
        command,
        shell=True,
        cwd=WORKSPACE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    stdout, stderr = process.communicate()
    parts = [part.rstrip("\n") for part in (stdout, stderr) if part]
    output = "\n".join(parts)
    if process.returncode != 0:
        rendered = (
            f"exit {process.returncode}\n{output}"
            if output
            else f"command exited {process.returncode}"
        )
        return rendered, True
    return output, False


def _file(arguments: dict[str, Any]) -> tuple[str, bool]:
    operation = arguments.get("operation")
    raw_path = arguments.get("path")
    if not isinstance(raw_path, str):
        return "file requires a path string", True
    try:
        path = _safe_path(raw_path)
    except ValueError as exc:
        return str(exc), True
    if operation == "read":
        if not path.is_file():
            return f"no such file: {raw_path}", True
        data = path.read_bytes()
        if len(data) > MAX_WRITE_BYTES:
            return f"file is larger than {MAX_WRITE_BYTES} bytes", True
        return data.decode("utf-8", errors="replace"), False
    if operation == "write":
        content = arguments.get("content")
        if not isinstance(content, str):
            return "write requires content", True
        if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
            return f"write refuses content larger than {MAX_WRITE_BYTES} bytes", True
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return f"wrote {raw_path} ({len(content)} bytes)", False
    if operation == "patch":
        old = arguments.get("old_string")
        new = arguments.get("new_string")
        if not isinstance(old, str) or not old:
            return "patch requires a non-empty old_string", True
        if not isinstance(new, str):
            return "patch requires new_string", True
        if not path.is_file():
            return f"no such file: {raw_path}", True
        text = path.read_text(encoding="utf-8")
        count = text.count(old)
        if count == 0:
            return "old_string was not found", True
        if count > 1:
            return f"old_string matched {count} times; patch requires a unique match", True
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
        return f"patched {raw_path}", False
    return "operation must be read, write, or patch", True


def _safe_path(raw: str) -> Path:
    if not raw or raw.startswith(("/", "\\")):
        raise ValueError("path must be relative to the workspace")
    if any(part == ".." for part in Path(raw).parts):
        raise ValueError("path must stay inside the workspace")
    root = WORKSPACE.resolve()
    candidate = (root / raw).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError("path escapes the workspace")
    return candidate


def _http(arguments: dict[str, Any]) -> tuple[str, bool]:
    method = arguments.get("method")
    url = arguments.get("url")
    if method not in {"GET", "POST"}:
        return "method must be GET or POST", True
    if not isinstance(url, str):
        return "url must be a string", True
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return "url scheme must be http or https", True
    if not parsed.hostname:
        return "url is missing a host", True
    body = arguments.get("body")
    if body is not None and not isinstance(body, str):
        return "body must be a string", True
    if method == "GET" and body:
        return "GET does not take a body", True
    headers = arguments.get("headers") or {}
    if not isinstance(headers, dict):
        return "headers must be an object of strings", True
    timeout = arguments.get("timeout_seconds", 15)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        return "timeout_seconds must be a number", True
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    proxy = os.environ.get("HTTPS_PROXY" if parsed.scheme == "https" else "HTTP_PROXY")
    connection: HTTPConnection
    if proxy:
        # The egress allowlist: the proxy is the only route out (ADR 0013).
        hop = urlparse(proxy)
        if parsed.scheme == "https":
            connection = HTTPSConnection(
                hop.hostname or "", hop.port or 3128, timeout=float(timeout)
            )
            connection.set_tunnel(parsed.hostname, port)
        else:
            connection = HTTPConnection(
                hop.hostname or "", hop.port or 3128, timeout=float(timeout)
            )
            path = url
    else:
        connection_cls = HTTPSConnection if parsed.scheme == "https" else HTTPConnection
        connection = connection_cls(parsed.hostname, port, timeout=float(timeout))
    try:
        payload = body.encode("utf-8") if isinstance(body, str) else None
        connection.request(
            method, path, body=payload, headers={str(k): str(v) for k, v in headers.items()}
        )
        response = connection.getresponse()
        raw = response.read(65_536)
        text = raw.decode("utf-8", errors="replace")
        rendered = f"HTTP {response.status}\n{text}"
        return rendered, response.status >= 400
    except OSError as exc:
        return f"request failed: {method} {url}: {exc}", True
    finally:
        connection.close()


if __name__ == "__main__":
    main()
