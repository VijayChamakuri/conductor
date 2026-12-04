"""Pick the executor for a run.

`local` is the default. It is what `conductor run` did on Day 1, and it is
what the eval smoke uses in CI. `docker` is the sandbox for untrusted tasks.
"""

from __future__ import annotations

from conductor.config import ConfigError, Settings
from conductor.sandbox.docker_exec import DockerExecutor
from conductor.sandbox.policy import SandboxPolicy
from conductor.tools.executor import LocalExecutor, ToolExecutor


def build_executor(settings: Settings) -> ToolExecutor:
    if settings.sandbox == "local":
        return LocalExecutor()
    if settings.sandbox == "docker":
        allow = tuple(part.strip() for part in settings.sandbox_allow.split(",") if part.strip())
        endpoints = tuple(
            part.strip() for part in settings.sandbox_allow_endpoints.split(",") if part.strip()
        )
        return DockerExecutor(
            SandboxPolicy(
                image=settings.sandbox_image,
                memory=settings.sandbox_memory,
                cpus=settings.sandbox_cpus,
                pids_limit=settings.sandbox_pids,
                allow_cidrs=() if settings.sandbox_network or endpoints else allow,
                allow_endpoints=() if settings.sandbox_network else endpoints,
                network=settings.sandbox_network,
            )
        )
    raise ConfigError(f"unknown sandbox {settings.sandbox!r}")
