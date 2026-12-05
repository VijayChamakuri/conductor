"""A fixture HTTP server that only the sandbox can reach.

The server is a container on a Docker network created with ``--internal``.
That network has no route off itself. The container has the network alias
``fixture``. Tool containers for the attempt join the same network as peers
and open ``http://fixture:8080``. They do not share a network namespace, and
they do not run iptables. Isolation is the Docker network, not a firewall
inside the container.

``--network container:`` plus ``127.0.0.1`` worked on a Linux daemon and
failed on Docker Desktop for Mac. An iptables allowlist needs ``NET_ADMIN``,
which the tool process is not supposed to keep, and Desktop's VM does not
apply those rules the way Linux CI does. A user-defined internal network
with a DNS alias is the path both of those environments use for one
container to reach another, and it has no route anywhere else.

Before the attempt starts, a probe container on that network retries the
GET for about ten seconds. The probe's output is the attempt detail when
it never succeeds. ``stop`` removes the container and the network, including
when start fails.

The host is not attached to the network. The checker reads files the agent
wrote into the mounted workspace.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid

from conductor.sandbox.images import ensure_sandbox_image

FIXTURE_URL = "http://fixture:8080"
_PROBE_SECONDS = 10.0


def network_create_command(name: str) -> list[str]:
    return ["docker", "network", "create", "--internal", name]


def legacy_bridge_forward_command(bridge: str, *, delete: bool = False) -> list[str]:
    """Accept packets that enter and leave the same bridge.

    Docker 29 installs that accept with iptables-nft. A host that still has
    iptables-legacy, with FORWARD DROP, drops the packets before they are
    delivered. The rule does not add a route off an internal network.
    """

    flag = "-D" if delete else "-I"
    command = ["iptables-legacy", flag, "FORWARD"]
    if not delete:
        command.append("1")
    command.extend(["-i", bridge, "-o", bridge, "-j", "ACCEPT"])
    return command


class DockerFixture:
    def __init__(self, routes: dict[str, str], *, image: str) -> None:
        self.routes = routes
        self.image = image
        suffix = uuid.uuid4().hex[:10]
        self.network = f"conductor-net-{suffix}"
        self.name = f"conductor-fix-{suffix}"
        self.url = FIXTURE_URL
        self.probe_output = ""
        self._started = False
        self._bridge = ""

    def start(self) -> str:
        ensure_sandbox_image(self.image)
        self._started = True
        try:
            subprocess.run(
                network_create_command(self.network),
                check=True,
                capture_output=True,
                text=True,
            )
            self._bridge = _bridge_name(self.network)
            _ensure_same_bridge_forwarding(self._bridge)
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    self.name,
                    "--network",
                    self.network,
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
            path = next(iter(self.routes))
            self.probe_output = _probe_from_network(
                self.image,
                self.network,
                self.url + path,
                self.routes[path],
            )
        except Exception:
            self.stop()
            raise
        return self.url

    def stop(self) -> None:
        if not self._started and not self.name:
            return
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)
        if self._bridge:
            _run_legacy(legacy_bridge_forward_command(self._bridge, delete=True))
        subprocess.run(
            ["docker", "network", "rm", self.network],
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
        kind = "text/html" if self.path.endswith(".html") else "text/plain"
        self.send_header("content-type", kind + "; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return

ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
"""


def _bridge_name(network: str) -> str:
    result = subprocess.run(
        ["docker", "network", "inspect", "-f", "{{.Id}}", network],
        capture_output=True,
        text=True,
        check=True,
    )
    return "br-" + result.stdout.strip()[:12]


def _legacy_bin() -> str | None:
    found = shutil.which("iptables-legacy")
    if found:
        return found
    if os.path.exists("/usr/sbin/iptables-legacy"):
        return "/usr/sbin/iptables-legacy"
    return None


def _run_legacy(argv: list[str]) -> str | None:
    binary = _legacy_bin()
    if binary is None:
        return None
    argv = [binary, *argv[1:]]
    attempts = [argv]
    if hasattr(os, "geteuid") and os.geteuid() != 0 and shutil.which("sudo"):
        attempts.append(["sudo", "-n", *argv])
    for command in attempts:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode == 0:
            return result.stdout
    return None


def _ensure_same_bridge_forwarding(bridge: str) -> None:
    listed = _run_legacy(["iptables-legacy", "-S", "FORWARD"])
    if listed is None:
        return
    needle = f"-i {bridge} -o {bridge} -j ACCEPT"
    if needle in listed:
        return
    _run_legacy(legacy_bridge_forward_command(bridge))


def _probe_from_network(image: str, network: str, url: str, body: str) -> str:
    """Retry the GET from a peer on the fixture network. Raise with the output."""

    script = f"""
import time
import urllib.request
url = {url!r}
body = {body!r}
deadline = time.time() + {_PROBE_SECONDS}
last = "no attempt"
while time.time() < deadline:
    try:
        data = urllib.request.urlopen(url, timeout=2).read().decode()
        if body in data:
            print(data, end="")
            raise SystemExit(0)
        last = "unexpected body " + repr(data)
    except SystemExit:
        raise
    except Exception as exc:
        last = type(exc).__name__ + ": " + str(exc)
    print(last, flush=True)
    time.sleep(0.4)
print(last)
raise SystemExit(1)
"""
    try:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                "--entrypoint",
                "python",
                image,
                "-c",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=_PROBE_SECONDS + 8,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"fixture probe of {url} on {network} timed out") from exc
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    if result.returncode != 0 or body not in (result.stdout or ""):
        raise RuntimeError(f"fixture unreachable at {url} on {network}: {output}")
    return output
