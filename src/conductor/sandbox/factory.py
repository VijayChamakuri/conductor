"""Pick the executor for a run.

`local` is the default. It is what `conductor run` did on Day 1, and it is
what the eval smoke uses in CI. `docker` is the sandbox for untrusted tasks,
under the default runtime or gVisor (`--sandbox-runtime gvisor`), with a
warm pool, an optional egress allowlist, and an optional browser tool
(ADR 0013).
"""

from __future__ import annotations

import json
import subprocess

from conductor.config import ConfigError, Settings
from conductor.sandbox.docker_exec import DockerExecutor
from conductor.sandbox.policy import SandboxPolicy
from conductor.sandbox.pool import remove_orphans
from conductor.tools.executor import LocalExecutor, ToolExecutor


def build_executor(settings: Settings) -> ToolExecutor:
    if settings.sandbox == "local":
        return LocalExecutor()
    if settings.sandbox == "docker":
        if settings.sandbox_runtime == "gvisor":
            require_runtime("runsc")
        allow = tuple(part.strip() for part in settings.sandbox_allow.split(",") if part.strip())
        remove_orphans()
        return DockerExecutor(
            SandboxPolicy(
                image=settings.sandbox_image,
                memory=settings.sandbox_memory,
                cpus=settings.sandbox_cpus,
                pids_limit=settings.sandbox_pids,
                allow_cidrs=() if settings.sandbox_network else allow,
                network=settings.sandbox_network,
                runtime=settings.sandbox_runtime,
                timeout=settings.sandbox_timeout,
            ),
            pool_size=settings.sandbox_pool,
            # A fixture network (eval) is already closed; it takes no proxy.
            allow_hosts=() if settings.sandbox_network else settings.allow_hosts,
            browser=settings.sandbox_browser,
        )
    raise ConfigError(f"unknown sandbox {settings.sandbox!r}")


def docker_runtimes() -> set[str]:
    """Runtimes the Docker daemon has registered (runc, runsc, ...). Empty if unreachable."""

    result = subprocess.run(
        ["docker", "info", "--format", "{{json .Runtimes}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return set()
    try:
        return set(json.loads(result.stdout or "{}"))
    except json.JSONDecodeError:
        return set()


def require_runtime(name: str) -> None:
    if name not in docker_runtimes():
        raise ConfigError(
            "--sandbox-runtime gvisor needs gVisor's runsc registered with Docker, and it is "
            "not. gVisor runs on Linux only: install runsc from https://gvisor.dev, run "
            "`sudo runsc install`, and restart Docker. On a Mac use --sandbox-runtime docker."
        )
