"""Egress proxy that runs inside the proxy container (ADR 0013).

Sandboxes sit on an internal Docker network whose only other member is this
proxy, so it is their only way out. It speaks HTTP proxy protocol: CONNECT
for https and absolute-form requests for plain http. A request is forwarded
only when its hostname is on CONDUCTOR_EGRESS_ALLOW (exact, or `*.suffix`).
Anything else gets 403 and is never resolved or dialed.

Every decision is one JSON line on stdout: host, port, method, allowed. No
path, no headers, no body. The host side reads these lines and records them
on the tool's Observation.

Like guest.py this file is mounted into the container and must not import
the conductor package.
"""

from __future__ import annotations

import json
import os
import select
import socket
import socketserver
import sys
import time
from urllib.parse import urlsplit

PORT = 3128
_MAX_HEAD = 65_536
_DIAL_TIMEOUT = 10.0
_IDLE_TIMEOUT = 60.0


def allowed(host: str, rules: list[str]) -> bool:
    name = host.lower().rstrip(".")
    for rule in rules:
        if rule.startswith("*."):
            if name.endswith(rule[1:]) and name != rule[2:]:
                return True
        elif name == rule:
            return True
    return False


def _rules() -> list[str]:
    raw = os.environ.get("CONDUCTOR_EGRESS_ALLOW", "")
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


def _log(host: str, port: int, method: str, ok: bool) -> None:
    line = {"host": host, "port": port, "method": method, "allowed": ok, "ts": time.time()}
    sys.stdout.write(json.dumps(line) + "\n")
    sys.stdout.flush()


def _read_head(conn: socket.socket) -> tuple[bytes, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
        if len(data) > _MAX_HEAD:
            break
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def _pipe(a: socket.socket, b: socket.socket) -> None:
    sockets = [a, b]
    while True:
        ready, _, broken = select.select(sockets, [], sockets, _IDLE_TIMEOUT)
        if broken or not ready:
            return
        for source in ready:
            chunk = source.recv(65_536)
            if not chunk:
                return
            (b if source is a else a).sendall(chunk)


class Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        conn: socket.socket = self.request
        conn.settimeout(_IDLE_TIMEOUT)
        head, rest = _read_head(conn)
        if not head:
            return
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3:
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            return
        method, target, version = parts
        if method == "CONNECT":
            host, _, port_text = target.rpartition(":")
            port = int(port_text) if port_text.isdigit() else 443
        else:
            url = urlsplit(target)
            if url.scheme != "http" or not url.hostname:
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            host, port = url.hostname, url.port or 80
        host = host.strip("[]")
        ok = allowed(host, _rules())
        _log(host, port, method, ok)
        if not ok:
            body = f"egress to {host} is not on the allowlist\n".encode()
            conn.sendall(
                b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            return
        try:
            upstream = socket.create_connection((host, port), timeout=_DIAL_TIMEOUT)
        except OSError as exc:
            body = f"could not reach {host}:{port}: {exc}\n".encode()
            conn.sendall(
                b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            return
        with upstream:
            if method == "CONNECT":
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                url = urlsplit(target)
                path = url.path or "/"
                if url.query:
                    path += "?" + url.query
                headers = [
                    line
                    for line in lines[1:]
                    if not line.lower().startswith(("proxy-", "connection:", "keep-alive:"))
                ]
                request = "\r\n".join(
                    [f"{method} {path} {version}", *headers, "Connection: close", "", ""]
                )
                upstream.sendall(request.encode("latin-1") + rest)
            _pipe(conn, upstream)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    sys.stdout.write(json.dumps({"ready": True, "port": PORT}) + "\n")
    sys.stdout.flush()
    Server(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
