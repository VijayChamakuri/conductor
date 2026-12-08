"""What a sandbox is allowed to see and do.

The container environment is an allowlist, not a scrubbed copy of the host
environment. A new secret variable added on the host cannot leak in just
because nobody remembered to denylist its name.

Every tool container gets the same limits (ADR 0013): a read-only root with
a size-capped /tmp, the workspace as the only writable mount, all
capabilities dropped (SETUID and SETGID stay only so the entrypoint can drop
to the host uid), no-new-privileges, a pid limit, a memory limit with no
swap (so a memory bomb is OOM-killed instead of thrashing the host), a CPU
quota, a per-file size limit, and a wall-time limit per call. `runtime`
"gvisor" adds `--runtime runsc`.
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
    # docker or gvisor. gvisor runs the container under runsc.
    runtime: str = "docker"
    # RLIMIT_FSIZE in bytes: no single file the tool writes can exceed this.
    max_file_bytes: int = 64 * 1024 * 1024
    # Wall-time ceiling for one tool call, seconds.
    timeout: float = 60.0
    # Set when an egress allowlist is active: the proxy URL the sandbox uses.
    proxy_url: str = ""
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
    if policy.proxy_url:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = policy.proxy_url
    return env


SANDBOX_LABEL = "conductor.sandbox"


def limit_args(policy: SandboxPolicy) -> list[str]:
    """The flags every tool container gets, one-shot or pooled."""

    args = [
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
        # Equal to --memory: no swap, so going over is an OOM kill.
        "--memory-swap",
        policy.memory,
        "--cpus",
        policy.cpus,
        "--ulimit",
        f"fsize={policy.max_file_bytes}",
        "--tmpfs",
        f"/tmp:rw,nosuid,size={policy.tmpfs_size}",
        # iptables writes its lock under /run. A read-only root, which is what
        # tool containers use, makes that fail on Docker Desktop.
        "--tmpfs",
        "/run:rw,nosuid,size=1m",
    ]
    if policy.runtime == "gvisor":
        args.extend(["--runtime", "runsc"])
    if _needs_net_admin(policy):
        args.extend(["--cap-add", "NET_ADMIN"])
    if policy.allow_cidrs and not policy.network:
        # Hostname allowlist: host-gateway is how a listed host on the machine
        # is reached, including Docker Desktop.
        args.extend(["--add-host", "host.docker.internal:host-gateway"])
    return args


def mount_args(workspace: str, mounts: Mapping[str, str]) -> list[str]:
    """The workspace (writable) and read-only files mounted at `mounts` targets."""

    if os.getuid() == 0:
        os.chown(workspace, *container_identity())
    args = [
        "--workdir",
        "/workspace",
        "--mount",
        f"type=bind,src={workspace},dst=/workspace",
    ]
    for target, source in mounts.items():
        args.extend(["--mount", f"type=bind,src={source},dst={target},readonly"])
    return args


def env_args(env: Mapping[str, str]) -> list[str]:
    args: list[str] = []
    for key, value in env.items():
        args.extend(["-e", f"{key}={value}"])
    return args


def pool_run_command(
    *,
    name: str,
    policy: SandboxPolicy,
    workspace: str,
    mounts: Mapping[str, str],
    env: Mapping[str, str],
    labels: Mapping[str, str],
) -> list[str]:
    """Argv for a warm-pool container: started, idle, waiting for one `docker exec`."""

    command = ["docker", "run", "-d", "--name", name]
    for key, value in {SANDBOX_LABEL: "pool", **labels}.items():
        command.extend(["--label", f"{key}={value}"])
    command.extend(limit_args(policy))
    command.extend(mount_args(workspace, mounts))
    command.extend(env_args(env))
    # The entrypoint drops to the host uid and execs this. It does nothing.
    command.extend([policy.image, "sleep", "infinity"])
    return command


def docker_run_command(
    *,
    name: str,
    policy: SandboxPolicy,
    workspace: str,
    guest: str,
    env: Mapping[str, str],
) -> list[str]:
    """Argv for one tool invocation. Pure so tests can inspect it without Docker."""

    command = ["docker", "run", "--rm", "-i", "--name", name, "--label", f"{SANDBOX_LABEL}=call"]
    command.extend(limit_args(policy))
    command.extend(mount_args(workspace, {"/opt/conductor/guest.py": guest}))
    command.extend(env_args(env))
    command.extend([policy.image, "python", "-u", "/opt/conductor/guest.py"])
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
