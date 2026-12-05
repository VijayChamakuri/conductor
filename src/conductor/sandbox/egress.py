"""The egress gateway: an internal network whose only way out is a proxy.

With no allowlist a sandbox gets `--network none` and has no network at all.
With an allowlist, `EgressGateway.start` creates a Docker network with
`--internal` (no route off it) and a proxy container that is on that network
as `egress-proxy` and also on the default bridge. Sandboxes join only the
internal network and get HTTP_PROXY/HTTPS_PROXY pointing at the proxy. A
direct connection to anything else has no route; the proxy forwards only
allowlisted hostnames (egress_proxy.py). Each decision is logged by the proxy
and returned by `decisions_since`, so the executor can put it on the tool's
Observation.

Sandboxes are given the proxy's IP address on the internal network, not
its DNS alias. Docker's embedded resolver (127.0.0.11) depends on NAT rules
inside the container's network namespace, and gVisor's own network stack
does not apply them, so a name lookup fails under runsc. An address needs no
lookup and opens no new route: the proxy is still the only peer on that
network with a way out.

The proxy is infrastructure, not a tool sandbox, and always runs under the
default runtime. It runs read-only, without capabilities beyond the uid
drop, and as a non-root user.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from conductor.sandbox.fixture import (
    _bridge_name,
    _ensure_same_bridge_forwarding,
    _run_legacy,
    legacy_bridge_forward_command,
)
from conductor.sandbox.policy import SANDBOX_LABEL, container_identity
from conductor.sandbox.pool import owner_labels

PROXY_ALIAS = "egress-proxy"
PROXY_URL = f"http://{PROXY_ALIAS}:3128"
_SCRIPT = Path(__file__).with_name("egress_proxy.py")
_READY_SECONDS = 20.0


class EgressError(RuntimeError):
    pass


class EgressGateway:
    def __init__(self, hosts: tuple[str, ...], *, image: str) -> None:
        if not hosts:
            raise ValueError("an egress gateway needs at least one allowed host")
        self.hosts = hosts
        self.image = image
        suffix = uuid.uuid4().hex[:10]
        self.network = f"conductor-egress-{suffix}"
        self.proxy = f"conductor-proxy-{suffix}"
        self.proxy_url = PROXY_URL
        self._bridge = ""
        self._seen = 0
        self._started = False

    def start(self) -> None:
        self._started = True
        try:
            labels: list[str] = []
            for key, value in {SANDBOX_LABEL: "egress", **owner_labels()}.items():
                labels.extend(["--label", f"{key}={value}"])
            _run(["docker", "network", "create", "--internal", *labels, self.network])
            self._bridge = _bridge_name(self.network)
            _ensure_same_bridge_forwarding(self._bridge)
            uid, gid = container_identity()
            _run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    self.proxy,
                    *labels,
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--cap-add",
                    "SETUID",
                    "--cap-add",
                    "SETGID",
                    "--security-opt",
                    "no-new-privileges",
                    "--memory",
                    "128m",
                    "--pids-limit",
                    "128",
                    "--tmpfs",
                    "/tmp:rw,nosuid,size=4m",
                    "--add-host",
                    "host.docker.internal:host-gateway",
                    "-e",
                    f"CONDUCTOR_UID={uid}",
                    "-e",
                    f"CONDUCTOR_GID={gid}",
                    "-e",
                    "CONDUCTOR_EGRESS_ALLOW=" + ",".join(self.hosts),
                    "--mount",
                    f"type=bind,src={_SCRIPT},dst=/opt/conductor/egress_proxy.py,readonly",
                    self.image,
                    "python",
                    "-u",
                    "/opt/conductor/egress_proxy.py",
                ]
            )
            # Started on the default bridge (its route out), then joined to
            # the internal network under the alias sandboxes dial.
            _run(["docker", "network", "connect", "--alias", PROXY_ALIAS, self.network, self.proxy])
            self.proxy_url = f"http://{self._internal_ip()}:3128"
            self._wait_ready()
        except Exception:
            self.stop()
            raise

    def decisions_since(self) -> list[dict[str, Any]]:
        """Proxy decisions logged since the last call: host, port, method, allowed."""

        lines = _decisions(self.proxy)
        fresh = lines[self._seen :]
        self._seen = len(lines)
        return fresh

    def stop(self) -> None:
        if not self._started:
            return
        subprocess.run(["docker", "rm", "-f", self.proxy], capture_output=True, check=False)
        if self._bridge:
            _run_legacy(legacy_bridge_forward_command(self._bridge, delete=True))
        subprocess.run(["docker", "network", "rm", self.network], capture_output=True, check=False)
        self._started = False

    def _internal_ip(self) -> str:
        template = (
            "{{with index .NetworkSettings.Networks "
            + json.dumps(self.network)
            + "}}{{.IPAddress}}{{end}}"
        )
        address = _run(["docker", "inspect", "-f", template, self.proxy]).strip()
        if not address:
            raise EgressError(f"egress proxy {self.proxy} has no address on {self.network}")
        return address

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + _READY_SECONDS
        while time.monotonic() < deadline:
            logs = subprocess.run(
                ["docker", "logs", self.proxy], capture_output=True, text=True, check=False
            )
            if '"ready": true' in logs.stdout:
                return
            time.sleep(0.1)
        raise EgressError(f"egress proxy {self.proxy} did not start: {logs.stdout}{logs.stderr}")


def _decisions(container: str) -> list[dict[str, Any]]:
    logs = subprocess.run(
        ["docker", "logs", container], capture_output=True, text=True, check=False
    )
    found: list[dict[str, Any]] = []
    for line in logs.stdout.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and "host" in item and "allowed" in item:
            found.append(
                {
                    "host": str(item["host"]),
                    "port": int(item["port"]),
                    "method": str(item["method"]),
                    "allowed": bool(item["allowed"]),
                }
            )
    return found


def _run(argv: list[str]) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise EgressError(f"{' '.join(argv[:3])} failed: {result.stderr.strip()}")
    return result.stdout
