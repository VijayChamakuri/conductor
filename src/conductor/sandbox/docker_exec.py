"""Run a tool in a fresh container.

Each call gets a new container that is destroyed afterwards. With a warm
pool (`pool_size` > 0) the container was started ahead of time and the call
is one `docker exec`; without one it is `docker run --rm`. Either way no
container serves two calls (ADR 0013). The workspace is a bind mount, so
files survive the container and the host-side checker can read them. A
timeout kills that container; it does not leave the process running on the
host.

The container environment comes from `sandbox_env`. Host secrets are not
copied in. With an egress allowlist the containers sit behind
`EgressGateway`, and the proxy's decisions for each call come back on the
ToolResult.
"""

from __future__ import annotations

import json
import selectors
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Any

from conductor.messages import ToolSpec
from conductor.otel import observe_metric, span, tracing_enabled
from conductor.sandbox.browser import BROWSER_IMAGE, BROWSER_SPEC
from conductor.sandbox.egress import EgressGateway
from conductor.sandbox.images import ensure_sandbox_image
from conductor.sandbox.policy import (
    SandboxPolicy,
    container_identity,
    docker_run_command,
    env_args,
    limit_args,
    mount_args,
    pool_run_command,
    sandbox_env,
)
from conductor.sandbox.pool import WarmPool, destroy, owner_labels
from conductor.tools.base import ToolContext, ToolResult, truncate
from conductor.tools.executor import LocalExecutor

_GUEST = Path(__file__).with_name("guest.py")
_BROWSER_GUEST = Path(__file__).with_name("browser_guest.py")
_GUEST_TARGET = "/opt/conductor/guest.py"
_BROWSER_TARGET = "/opt/conductor/browser_guest.py"


class DockerExecutor:
    def __init__(
        self,
        policy: SandboxPolicy | None = None,
        *,
        pool_size: int = 0,
        allow_hosts: tuple[str, ...] = (),
        browser: bool = False,
        browser_image: str = BROWSER_IMAGE,
    ) -> None:
        self.policy = policy or SandboxPolicy()
        self.pool_size = pool_size
        self.allow_hosts = allow_hosts
        self.browser = browser
        self.browser_image = browser_image
        self._local = LocalExecutor()
        self._gateway: EgressGateway | None = None
        self._pools: dict[str, WarmPool] = {}
        self._prepared: tuple[str, Mapping[str, str]] | None = None
        self._lock = threading.Lock()

    def specs(self) -> tuple[ToolSpec, ...]:
        specs = self._local.specs()
        return (*specs, BROWSER_SPEC) if self.browser else specs

    @property
    def pools(self) -> dict[str, WarmPool]:
        return self._pools

    def prepare(self, workspace: Path, environ: Mapping[str, str]) -> None:
        """Start the gateway and the warm pools for this run's workspace.

        The loop calls this once before the first model call, so the pool
        fills while the model is thinking.
        """

        with self._lock:
            key = str(workspace.resolve())
            if self._prepared is not None and self._prepared[0] == key:
                return
            self._close_pools()
            self._prepared = (key, dict(environ))
            ensure_sandbox_image(self.policy.image)
            self._ensure_gateway()
            if self.pool_size <= 0:
                return
            images = [self.policy.image]
            if self.browser:
                ensure_sandbox_image(self.browser_image, dockerfile="browser.Dockerfile")
                images.append(self.browser_image)
            for image in images:
                policy = self._policy_for(image)
                guest, target = (
                    (_BROWSER_GUEST, _BROWSER_TARGET)
                    if image == self.browser_image
                    else (_GUEST, _GUEST_TARGET)
                )
                env = sandbox_env(environ, policy)
                pool = WarmPool(
                    self.pool_size,
                    _pool_argv(policy, key, {target: str(guest)}, env),
                    prefix="conductor-pool",
                )
                pool.start()
                self._pools[image] = pool

    def close(self) -> None:
        with self._lock:
            self._close_pools()
            self._prepared = None
            if self._gateway is not None:
                self._gateway.stop()
                self._gateway = None

    def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        browser = name == "browser" and self.browser
        if browser:
            error = _browser_argument_error(arguments)
        else:
            error = self._local.argument_error(name, arguments)
        if error is not None:
            return ToolResult(output=error, is_error=True)
        image = self.browser_image if browser else self.policy.image
        try:
            ensure_sandbox_image(
                image, dockerfile="browser.Dockerfile" if browser else "Dockerfile"
            )
            self._ensure_gateway()
        except (OSError, subprocess.CalledProcessError, RuntimeError) as exc:
            return ToolResult(output=f"sandbox is not available: {exc}", is_error=True)
        policy = self._policy_for(image)
        timeout = min(_host_timeout(name, arguments), policy.timeout)
        payload = json.dumps({"tool": name, "arguments": arguments})
        workspace = str(ctx.workspace.resolve())
        pool = self._pools.get(image)
        warm = (
            pool.take()
            if pool is not None and self._prepared and self._prepared[0] == workspace
            else None
        )
        guest, target = (_BROWSER_GUEST, _BROWSER_TARGET) if browser else (_GUEST, _GUEST_TARGET)
        if warm is not None:
            container = warm
            uid, gid = container_identity()
            command = [
                "docker",
                "exec",
                "-i",
                "--user",
                f"{uid}:{gid}",
                "-w",
                "/workspace",
                container,
                "python",
                "-u",
                target,
            ]
        else:
            container = f"conductor-{uuid.uuid4().hex[:12]}"
            env = sandbox_env(ctx.environ, policy)
            if browser:
                command = [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    "--name",
                    container,
                    *limit_args(policy),
                    *mount_args(workspace, {target: str(guest)}),
                    *env_args(env),
                    policy.image,
                    "python",
                    "-u",
                    target,
                ]
            else:
                command = docker_run_command(
                    name=container,
                    policy=policy,
                    workspace=workspace,
                    guest=str(guest),
                    env=env,
                )
        startup = (
            {"runtime": policy.runtime, "warm": "true" if warm is not None else "false"}
            if tracing_enabled()
            else None
        )
        try:
            result = _run_in(container, command, payload, timeout, startup=startup)
        finally:
            if warm is not None:
                # One call per container. Removal is off the call path.
                destroy([container], wait=False)
        if self._gateway is not None:
            result = replace(result, egress=tuple(self._gateway.decisions_since()))
        return result

    def _policy_for(self, image: str) -> SandboxPolicy:
        policy = self.policy
        if self._gateway is not None:
            policy = replace(
                policy, network=self._gateway.network, proxy_url=self._gateway.proxy_url
            )
        if image == self.browser_image:
            # Chromium needs more room than a shell tool.
            policy = replace(
                policy,
                image=image,
                memory="1g",
                pids_limit=max(policy.pids_limit, 512),
                tmpfs_size="256m",
            )
        return policy

    def _ensure_gateway(self) -> None:
        if not self.allow_hosts or self._gateway is not None:
            return
        gateway = EgressGateway(self.allow_hosts, image=self.policy.image)
        gateway.start()
        self._gateway = gateway

    def _close_pools(self) -> None:
        for pool in self._pools.values():
            pool.close()
        self._pools.clear()


def _pool_argv(
    policy: SandboxPolicy, workspace: str, mounts: dict[str, str], env: dict[str, str]
) -> Callable[[str], list[str]]:
    def argv(name: str) -> list[str]:
        return pool_run_command(
            name=name,
            policy=policy,
            workspace=workspace,
            mounts=mounts,
            env=env,
            labels=owner_labels(),
        )

    return argv


def _run_in(
    container: str,
    command: list[str],
    payload: str,
    timeout: float,
    *,
    startup: dict[str, str] | None = None,
) -> ToolResult:
    started = monotonic()
    try:
        if startup is None:
            process = _launch(command)
        else:
            with span("conductor.sandbox.acquire", **startup) as current:
                process = _launch([*command, "--ready"])
                # The guest writes one marker before reading stdin. This measures
                # startup through guest readiness, before any tool code runs.
                stream = process.stdout
                assert stream is not None
                remaining = max(0, timeout - (monotonic() - started))
                with selectors.DefaultSelector() as selector:
                    selector.register(stream, selectors.EVENT_READ)
                    if not selector.select(remaining):
                        raise subprocess.TimeoutExpired(command, timeout)
                if stream.readline() == "conductor-ready\n":
                    observe_metric("sandbox_start", monotonic() - started, startup)
                elif current is not None:
                    from opentelemetry.trace import StatusCode

                    current.set_status(StatusCode.ERROR)
        remaining = timeout if startup is None else max(0, timeout - (monotonic() - started))
        stdout, stderr = process.communicate(payload, timeout=remaining)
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
        if process.returncode == 137:
            detail = f"container was killed (exit 137: out of memory or a limit). {detail}"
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


def _launch(command: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _browser_argument_error(arguments: dict[str, Any]) -> str | None:
    import jsonschema

    try:
        jsonschema.validate(instance=arguments, schema=BROWSER_SPEC.parameters)
    except jsonschema.ValidationError as exc:
        return f"invalid arguments: {exc.message}"
    return None


def _host_timeout(name: str, arguments: dict[str, Any]) -> float:
    if name == "shell":
        raw = arguments.get("timeout_seconds", 30)
    elif name == "http":
        raw = arguments.get("timeout_seconds", 15)
    elif name == "browser":
        # Chromium start plus every step at its own timeout.
        per_step = arguments.get("timeout_seconds", 15)
        steps = arguments.get("steps") or []
        raw = 20 + (per_step if isinstance(per_step, (int, float)) else 15) * max(len(steps), 1)
    else:
        raw = 30
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        timeout = 30.0
    if timeout <= 0:
        timeout = 30.0
    return min(timeout, 600.0)


def _kill(name: str) -> None:
    subprocess.run(["docker", "kill", name], capture_output=True, check=False)
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
