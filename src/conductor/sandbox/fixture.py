"""A fixture HTTP server that only the sandbox can reach.

The server is a container on a Docker network created with ``--internal``.
That network has no route off itself. Tool containers do not join it as
peers (bridge forwarding between containers is not reliable: Docker 29
writes the accept rule with iptables-nft, and a leftover iptables-legacy
FORWARD DROP swallows the packets). They use ``--network container:<fixture>``
instead, so they share the fixture's network namespace and open
``http://127.0.0.1:8080``. Loopback does not depend on the bridge, and the
shared namespace still has no route to any other host.

The host process is not in that namespace. The checker only reads files
the agent wrote into the mounted workspace.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid

from conductor.sandbox.docker_exec import ensure_sandbox_image


class DockerFixture:
    def __init__(self, routes: dict[str, str], *, image: str) -> None:
        self.routes = routes
        self.image = image
        suffix = uuid.uuid4().hex[:10]
        self.docker_network = f"conductor-net-{suffix}"
        self.name = f"conductor-fix-{suffix}"
        # Value for `docker run --network`. Sharing the fixture namespace
        # reaches the server on loopback and inherits the internal network.
        self.network = f"container:{self.name}"
        self.url = "http://127.0.0.1:8080"

    def start(self) -> str:
        ensure_sandbox_image(self.image)
        subprocess.run(
            ["docker", "network", "create", "--internal", self.docker_network],
            check=True,
            capture_output=True,
            text=True,
        )
        try:
            completed = subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    self.name,
                    "--network",
                    self.docker_network,
                    "--network-alias",
                    "fixture",
                    "--entrypoint",
                    "python",
                    self.image,
                    "-c",
                    _server_source(self.routes),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            del completed
            _wait_until_listening(self.name)
        except Exception:
            self.stop()
            raise
        return self.url

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)
        subprocess.run(
            ["docker", "network", "rm", self.docker_network],
            capture_output=True,
            check=False,
        )


def _server_source(routes: dict[str, str]) -> str:
    encoded = json.dumps(json.dumps(routes))
    return f"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROUTES = json.loads({encoded})

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ROUTES:
            self.send_response(404)
            self.end_headers()
            return
        body = ROUTES[self.path].encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return

ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
"""


def _wait_until_listening(name: str) -> None:
    probe = "import socket; socket.create_connection(('127.0.0.1', 8080), 1)"
    for _ in range(30):
        result = subprocess.run(
            ["docker", "exec", name, "python", "-c", probe],
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return
        time.sleep(0.1)
    raise RuntimeError(f"fixture container {name} did not listen on port 8080")
