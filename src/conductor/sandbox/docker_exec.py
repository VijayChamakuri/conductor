"""Run a tool in a one-shot container.

Each call is a new container. The workspace is a bind mount, so files survive
the container and the host-side checker can read them. A timeout kills that
container; it does not leave the process running on the host.

The container environment comes from `sandbox_env`. Host secrets are not
copied in.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from typing import Any

from conductor.messages import ToolSpec
from conductor.sandbox.policy import (
    SandboxPolicy,
    docker_run_command,
    sandbox_env,
)
from conductor.tools.base import ToolContext, ToolResult, truncate
from conductor.tools.executor import LocalExecutor

_GUEST = Path(__file__).with_name("guest.py")


class DockerExecutor:
    def __init__(self, policy: SandboxPolicy | None = None) -> None:
        self.policy = policy or SandboxPolicy()
        self._local = LocalExecutor()

    def specs(self) -> tuple[ToolSpec, ...]:
        return self._local.specs()

    def close(self) -> None:
        return None

    def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        error = self._local.argument_error(name, arguments)
        if error is not None:
            return ToolResult(output=error, is_error=True)
        try:
            ensure_sandbox_image(self.policy.image)
        except (OSError, subprocess.CalledProcessError) as exc:
            return ToolResult(output=f"sandbox image is not available: {exc}", is_error=True)
        container = f"conductor-{uuid.uuid4().hex[:12]}"
        env = sandbox_env(ctx.environ, self.policy)
        command = docker_run_command(
            name=container,
            policy=self.policy,
            workspace=str(ctx.workspace.resolve()),
            guest=str(_GUEST),
            env=env,
        )
        timeout = _host_timeout(name, arguments)
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        payload = json.dumps({"tool": name, "arguments": arguments})
        try:
            stdout, stderr = process.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(container)
            process.kill()
            process.communicate()
            return ToolResult(
                output=f"command timed out after {timeout:g}s; container killed",
                is_error=True,
            )
        if process.returncode != 0 and not stdout.strip():
            detail = (stderr or "").strip() or f"docker exited {process.returncode}"
            return ToolResult(output=truncate(f"sandbox failed: {detail}"), is_error=True)
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            detail = stdout.strip() or (stderr or "").strip() or "sandbox returned no JSON"
            return ToolResult(output=truncate(detail), is_error=True)
        if not isinstance(parsed, dict):
            return ToolResult(output="sandbox returned a non-object result", is_error=True)
        output = str(parsed.get("output") or "")
        return ToolResult(output=truncate(output), is_error=bool(parsed.get("is_error")))


def ensure_sandbox_image(image: str) -> None:
    inspect = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    )
    if inspect.returncode == 0:
        return
    context = _docker_context()
    subprocess.run(["docker", "build", "-t", image, str(context)], check=True)


def _docker_context() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "docker" / "Dockerfile"
        if candidate.is_file():
            return candidate.parent
    raise FileNotFoundError("docker/Dockerfile was not found. Run from a Conductor checkout.")


def _host_timeout(name: str, arguments: dict[str, Any]) -> float:
    if name == "shell":
        raw = arguments.get("timeout_seconds", 30)
    elif name == "http":
        raw = arguments.get("timeout_seconds", 15)
    else:
        raw = 30
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        timeout = 30.0
    if timeout <= 0:
        timeout = 30.0
    return min(timeout, 60.0)


def _kill(name: str) -> None:
    subprocess.run(["docker", "kill", name], capture_output=True, check=False)
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
