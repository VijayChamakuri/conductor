"""What a sandbox is allowed to see and do.

The container environment is an allowlist, not a scrubbed copy of the host
environment. A new secret variable added on the host cannot leak in just
because nobody remembered to denylist its name.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

_COPIED_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM")


@dataclass(frozen=True)
class SandboxPolicy:
    image: str = "conductor-sandbox:local"
    memory: str = "512m"
    cpus: str = "1"
    pids_limit: int = 128
    tmpfs_size: str = "16m"
    allow_cidrs: tuple[str, ...] = ()
    # A `docker run --network` value. Eval fixtures pass the name of an
    # internal network here. Empty means `none`, or `bridge` when an
    # operator allowlist is set. A fixture network does not add NET_ADMIN.
    network: str = ""

    @property
    def allow_csv(self) -> str:
        return ",".join(self.allow_cidrs)


def container_identity() -> tuple[int, int]:
    """Uid/gid for processes inside the container.

    Matching the host user keeps the mounted workspace writable. Root on the
    host is rewritten to 1000 so a tool never runs as uid 0.
    """

    uid = os.getuid()
    gid = os.getgid()
    if uid == 0:
        return 1000, 1000
    return uid, gid


def sandbox_env(host: Mapping[str, str], policy: SandboxPolicy) -> dict[str, str]:
    uid, gid = container_identity()
    env = {
        "HOME": "/tmp",
        "PATH": host.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "LANG": host.get("LANG") or "C.UTF-8",
        "CONDUCTOR_UID": str(uid),
        "CONDUCTOR_GID": str(gid),
    }
    for key in _COPIED_KEYS:
        value = host.get(key)
        if key in {"PATH", "LANG"}:
            continue
        if value:
            env[key] = value
    if policy.allow_csv:
        env["CONDUCTOR_ALLOW_CIDRS"] = policy.allow_csv
    return env


def docker_run_command(
    *,
    name: str,
    policy: SandboxPolicy,
    workspace: str,
    guest: str,
    env: Mapping[str, str],
) -> list[str]:
    """Argv for one tool invocation. Pure so tests can inspect it without Docker."""

    command = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--name",
        name,
        "--init",
        "--read-only",
        "--network",
        _network_name(policy),
        "--cap-drop",
        "ALL",
        "--cap-add",
        "SETUID",
        "--cap-add",
        "SETGID",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        str(policy.pids_limit),
        "--memory",
        policy.memory,
        "--cpus",
        policy.cpus,
        "--tmpfs",
        f"/tmp:rw,nosuid,size={policy.tmpfs_size}",
        # iptables writes its lock under /run. A read-only root, which is what
        # tool containers use, makes that fail on Docker Desktop.
        "--tmpfs",
        "/run:rw,nosuid,size=1m",
        "--workdir",
        "/workspace",
        "--mount",
        f"type=bind,src={workspace},dst=/workspace",
        "--mount",
        f"type=bind,src={guest},dst=/opt/conductor/guest.py,readonly",
    ]
    if _needs_net_admin(policy):
        command.extend(["--cap-add", "NET_ADMIN"])
    if policy.allow_cidrs and not policy.network:
        # Hostname allowlist: host-gateway is how a listed host on the machine
        # is reached, including Docker Desktop.
        command.extend(["--add-host", "host.docker.internal:host-gateway"])
    for key, value in env.items():
        command.extend(["-e", f"{key}={value}"])
    command.extend(
        [
            policy.image,
            "python",
            "-u",
            "/opt/conductor/guest.py",
        ]
    )
    return command


def _network_name(policy: SandboxPolicy) -> str:
    if policy.network:
        return policy.network
    if policy.allow_cidrs:
        return "bridge"
    return "none"


def _needs_net_admin(policy: SandboxPolicy) -> bool:
    if policy.network and policy.network != "bridge":
        return False
    return bool(policy.allow_cidrs)
