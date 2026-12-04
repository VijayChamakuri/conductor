"""A fixture HTTP server that only the sandbox can reach.

The server is a container on Docker's default bridge. Tool containers join
that same bridge, and iptables in the tool container accepts TCP only to the
fixture's address and port. Everything else is rejected, so the task can GET
the fixture and cannot open any other host.

The default bridge is the path Docker Desktop (macOS) and a Linux daemon both
use for container-to-container traffic. Sharing a network namespace with
``--network container:`` and dialing ``127.0.0.1`` worked on Linux and failed
on Docker Desktop: Desktop's VM does not give a second container the same
loopback the fixture's own ``docker exec`` sees, and that mode has a history
of being unsupported there. ``docker exec`` into the fixture is therefore not
the readiness check. A second container, using the same bridge and the same
iptables rule the tools will use, must fetch the fixture before the attempt
starts.

The host process is not on that path. The checker only reads files the agent
wrote into the mounted workspace.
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
        self.name = f"conductor-fix-{suffix}"
        self.url = ""
        self.endpoint = ""

    def start(self) -> str:
        ensure_sandbox_image(self.image)
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    self.name,
                    "--network",
                    "bridge",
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
            _wait_until_listening(self.name)
            address = _container_ipv4(self.name)
            self.endpoint = f"{address}:8080"
            self.url = f"http://{address}:8080"
            _probe_as_tool(self.image, self.url, self.endpoint, next(iter(self.routes)))
        except Exception:
            self.stop()
            raise
        return self.url

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)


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


def _container_ipv4(name: str) -> str:
    for _ in range(30):
        result = subprocess.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                name,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        address = (result.stdout or "").strip()
        if address:
            return address
        time.sleep(0.1)
    raise RuntimeError(f"fixture container {name} has no address on the default bridge")


def _probe_as_tool(image: str, base_url: str, endpoint: str, path: str) -> None:
    """GET the fixture the way a tool container will, or raise with the output."""

    target = base_url + path
    script = (
        "import urllib.request\n"
        f"print(urllib.request.urlopen({target!r}, timeout=3).read().decode())\n"
    )
    try:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "bridge",
                "--cap-drop",
                "ALL",
                "--cap-add",
                "SETUID",
                "--cap-add",
                "SETGID",
                "--cap-add",
                "NET_ADMIN",
                "-e",
                "CONDUCTOR_UID=1000",
                "-e",
                "CONDUCTOR_GID=1000",
                "-e",
                f"CONDUCTOR_ALLOW_ENDPOINTS={endpoint}",
                image,
                "python",
                "-c",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"fixture probe of {target} timed out") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"exit {result.returncode}"
        raise RuntimeError(f"fixture unreachable from a tool container at {target}: {detail}")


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
