"""Sandbox security, per runtime (ADR 0013).

Parametrized over every runtime this Docker daemon has: `docker` (runc)
always, `gvisor` when runsc is registered (the sandbox-gvisor CI job).
CONDUCTOR_TEST_RUNTIMES=gvisor (or docker,gvisor) pins the list, and a
pinned runtime that is missing fails instead of skipping.

No test reaches the internet. The allowlisted host is an HTTP server on
this machine, reached from the egress proxy as host.docker.internal.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from conductor.config import ConfigError, Settings
from conductor.events import EventType
from conductor.loop import start_run
from conductor.messages import ModelRequest, ModelResponse
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.sandbox import factory
from conductor.sandbox.docker_exec import DockerExecutor
from conductor.sandbox.policy import SANDBOX_LABEL, SandboxPolicy
from conductor.sandbox.pool import OWNER_HOST, OWNER_PID, remove_orphans
from conductor.store import Store
from conductor.tools.base import ToolContext, ToolResult

_DOCKER = subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0
pytestmark = pytest.mark.skipif(not _DOCKER, reason="Docker daemon is not available")

SECRET = "conductor-test-secret-7f3a9c"
BYPASS = (
    "python -c \"import socket; socket.create_connection(('1.1.1.1', 80), 3)\" && echo BYPASSED"
)


def _runtimes() -> list[str]:
    pinned = os.environ.get("CONDUCTOR_TEST_RUNTIMES", "").strip()
    if pinned:
        return [part.strip() for part in pinned.split(",") if part.strip()]
    found = ["docker"]
    if _DOCKER and "runsc" in factory.docker_runtimes():
        found.append("gvisor")
    return found


@pytest.fixture(params=_runtimes())
def runtime(request: pytest.FixtureRequest) -> str:
    name = str(request.param)
    if name == "gvisor":
        # Pinned in CI: a missing runsc is a failure, not a skip.
        factory.require_runtime("runsc")
    return name


def _ctx(workspace: Path, environ: dict[str, str] | None = None) -> ToolContext:
    workspace.mkdir(parents=True, exist_ok=True)
    return ToolContext(workspace=workspace, environ=environ if environ is not None else os.environ)


@pytest.fixture
def target() -> Iterator[int]:
    """An HTTP server on this machine, bound for the proxy to reach."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"hello from the allowlisted host\n"
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


# --- network -----------------------------------------------------------------


def test_egress_is_denied_by_default(runtime: str, tmp_path: Path) -> None:
    executor = DockerExecutor(SandboxPolicy(runtime=runtime))
    ctx = _ctx(tmp_path / "ws")
    direct = executor.execute("shell", {"command": BYPASS, "timeout_seconds": 15}, ctx)
    assert direct.is_error
    assert "BYPASSED" not in direct.output
    via_tool = executor.execute("http", {"method": "GET", "url": "http://1.1.1.1/"}, ctx)
    assert via_tool.is_error
    assert via_tool.egress == ()


def test_allowlisted_host_is_reachable_and_nothing_else_is(
    runtime: str, tmp_path: Path, target: int
) -> None:
    executor = DockerExecutor(
        SandboxPolicy(runtime=runtime), pool_size=1, allow_hosts=("host.docker.internal",)
    )
    ctx = _ctx(tmp_path / "ws")
    try:
        executor.prepare(ctx.workspace, os.environ)
        # Sandboxes reach the proxy by address: no DNS lookup on the sandbox
        # side, which gVisor's network stack cannot do through Docker's
        # embedded resolver.
        gateway = executor._gateway
        assert gateway is not None
        assert re.fullmatch(r"http://\d+\.\d+\.\d+\.\d+:3128", gateway.proxy_url)
        allowed = executor.execute(
            "http", {"method": "GET", "url": f"http://host.docker.internal:{target}/"}, ctx
        )
        assert not allowed.is_error, allowed.output
        assert "hello from the allowlisted host" in allowed.output
        assert allowed.egress == (
            {"host": "host.docker.internal", "port": target, "method": "GET", "allowed": True},
        )
        blocked = executor.execute(
            "http", {"method": "GET", "url": "http://not-allowed.example/secret-path"}, ctx
        )
        assert blocked.is_error
        assert "HTTP 403" in blocked.output
        assert blocked.egress == (
            {"host": "not-allowed.example", "port": 80, "method": "GET", "allowed": False},
        )
        # The proxy is the only route: a direct connection, even to the allowed
        # host's port, has nowhere to go.
        direct = executor.execute(
            "shell",
            {
                "command": (
                    'python -c "import socket; socket.create_connection('
                    f"('host.docker.internal', {target}), 3)\" && echo BYPASSED; " + BYPASS
                ),
                "timeout_seconds": 20,
            },
            ctx,
        )
        assert "BYPASSED" not in direct.output
    finally:
        executor.close()


def _docker_chown(path: str, uid: int, gid: int) -> None:
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            "0",
            "--entrypoint",
            "chown",
            "--mount",
            f"type=bind,src={path},dst=/w",
            SandboxPolicy().image,
            "-R",
            f"{uid}:{gid}",
            "/w",
        ],
        check=True,
        capture_output=True,
    )


def test_git_clone_goes_through_the_github_allowlist(
    runtime: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_uid, host_gid = os.getuid(), os.getgid()
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setattr(os, "chown", _docker_chown)
    executor = DockerExecutor(
        SandboxPolicy(runtime=runtime), allow_hosts=("github.com", "codeload.github.com")
    )
    ctx = _ctx(tmp_path / "ws")
    try:
        cloned = executor.execute(
            "shell",
            {
                "command": "git clone --depth 1 https://github.com/octocat/Hello-World.git repo",
                "timeout_seconds": 60,
            },
            ctx,
        )
        assert not cloned.is_error, cloned.output
        assert (ctx.workspace / "repo" / "README").is_file()
        blocked = executor.execute(
            "shell",
            {
                "command": "git ls-remote https://gitlab.com/gitlab-org/gitlab-test.git",
                "timeout_seconds": 30,
            },
            ctx,
        )
        assert blocked.is_error
        assert {"host": "gitlab.com", "port": 443, "method": "CONNECT", "allowed": False} in (
            blocked.egress
        )
    finally:
        executor.close()
        _docker_chown(str(ctx.workspace), host_uid, host_gid)


def test_egress_decisions_are_recorded_on_the_observation(
    runtime: str, store: Store, settings: Settings, target: int
) -> None:
    script = (
        ScriptStep(
            tool_name="http",
            arguments={"method": "GET", "url": f"http://host.docker.internal:{target}/a"},
        ),
        ScriptStep(
            tool_name="http",
            arguments={"method": "POST", "url": "http://blocked.example/path", "body": "payload"},
        ),
        ScriptStep(answer="done"),
    )
    executor = DockerExecutor(SandboxPolicy(runtime=runtime), allow_hosts=("host.docker.internal",))
    try:
        state = start_run(
            store=store,
            provider=FakeProvider(script=script),
            executor=executor,
            task="fetch",
            settings=settings,
        )
    finally:
        executor.close()
    observations = [
        event.payload
        for event in store.load_events(UUID(str(state.run_id)))
        if event.type is EventType.OBSERVATION
    ]
    assert [item["egress"] for item in observations] == [
        [{"host": "host.docker.internal", "port": target, "method": "GET", "allowed": True}],
        [{"host": "blocked.example", "port": 80, "method": "POST", "allowed": False}],
    ]
    # Decisions carry no path and no body.
    recorded = json.dumps([item["egress"] for item in observations])
    assert "/path" not in recorded and "payload" not in recorded


# --- resource limits -----------------------------------------------------------


def test_fork_bomb_is_contained(runtime: str, tmp_path: Path) -> None:
    result = DockerExecutor(SandboxPolicy(runtime=runtime, pids_limit=32)).execute(
        "shell",
        {"command": "python -c 'import os\nwhile True:\n    os.fork()'", "timeout_seconds": 8},
        _ctx(tmp_path / "ws"),
    )
    assert result.is_error
    assert subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def test_memory_bomb_is_oom_killed_and_the_worker_lives(runtime: str, tmp_path: Path) -> None:
    executor = DockerExecutor(SandboxPolicy(runtime=runtime, memory="64m"))
    ctx = _ctx(tmp_path / "ws")
    bomb = executor.execute(
        "shell",
        {"command": "python -c 'b = bytearray(512 * 1024 * 1024); print(len(b))'"},
        ctx,
    )
    assert bomb.is_error
    assert "536870912" not in bomb.output
    assert any(word in bomb.output for word in ("137", "Killed", "killed", "MemoryError"))
    # This process (the worker) is fine and the next call works.
    after = executor.execute("shell", {"command": "echo alive"}, ctx)
    assert not after.is_error and "alive" in after.output


def test_a_file_cannot_outgrow_the_size_limit(runtime: str, tmp_path: Path) -> None:
    """Portable disk-fill containment. tests/test_docker.py also fills a real
    filesystem, which needs a Linux loop mount and is the known Mac failure."""

    workspace = tmp_path / "ws"
    result = DockerExecutor(SandboxPolicy(runtime=runtime, max_file_bytes=8 * 1024 * 1024)).execute(
        "shell",
        {"command": "dd if=/dev/zero of=big bs=1M count=64", "timeout_seconds": 30},
        _ctx(workspace),
    )
    assert result.is_error, result.output
    assert (workspace / "big").stat().st_size <= 8 * 1024 * 1024


def test_runs_as_non_root_on_a_read_only_root(runtime: str, tmp_path: Path) -> None:
    result = DockerExecutor(SandboxPolicy(runtime=runtime)).execute(
        "shell",
        {
            "command": (
                "id -u; touch /etc/owned 2>/dev/null; echo touched:$?; "
                "grep CapEff /proc/self/status"
            )
        },
        _ctx(tmp_path / "ws"),
    )
    lines = result.output.splitlines()
    assert lines[0] == str(os.getuid() or 1000)
    assert lines[0] != "0"
    assert "touched:0" not in result.output
    assert "CapEff:\t0000000000000000" in result.output


# --- warm pool ---------------------------------------------------------------------


def test_pooled_calls_get_fresh_containers_with_the_same_limits(
    runtime: str, tmp_path: Path
) -> None:
    executor = DockerExecutor(SandboxPolicy(runtime=runtime), pool_size=2)
    ctx = _ctx(tmp_path / "ws")
    try:
        executor.prepare(ctx.workspace, os.environ)
        pool = executor.pools[executor.policy.image]
        assert pool.wait_full(60)
        first = executor.execute(
            "shell", {"command": "echo seen > /tmp/marker; hostname; id -u"}, ctx
        )
        assert pool.wait_full(60)
        second = executor.execute(
            "shell", {"command": "cat /tmp/marker 2>&1 || echo fresh; hostname; id -u"}, ctx
        )
        assert pool.served_warm == 2
        assert not first.is_error and not second.is_error
        assert "fresh" in second.output
        assert first.output.splitlines()[0] != second.output.splitlines()[1]
        assert second.output.splitlines()[-1] != "0"
        egress = executor.execute("shell", {"command": BYPASS, "timeout_seconds": 15}, ctx)
        assert "BYPASSED" not in egress.output
    finally:
        executor.close()
    left = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label={OWNER_PID}={os.getpid()}"],
        capture_output=True,
        text=True,
    )
    assert left.stdout.strip() == ""


def test_orphans_from_a_dead_owner_are_removed() -> None:
    dead_pid = "2147480000"
    name = f"conductor-orphan-{os.getpid()}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--label",
            f"{SANDBOX_LABEL}=pool",
            "--label",
            f"{OWNER_HOST}={socket.gethostname()}",
            "--label",
            f"{OWNER_PID}={dead_pid}",
            "conductor-sandbox:local",
            "sleep",
            "infinity",
        ],
        capture_output=True,
        check=True,
    )
    assert remove_orphans() >= 1
    assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0


# --- secrets --------------------------------------------------------------------


class Recording:
    def __init__(self, inner: FakeProvider) -> None:
        self.inner = inner
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self.inner.complete(request)


def test_host_secrets_reach_no_sandbox_prompt_event_or_span(
    runtime: str,
    store: Store,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from conductor import otel

    monkeypatch.setenv("CONDUCTOR_TEST_SECRET", SECRET)
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    spans = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(spans))

    reader = InMemoryMetricReader()
    metric_provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(otel, "_METRICS", {})
    otel._build_metrics(metric_provider.get_meter("conductor"))

    model = Recording(
        FakeProvider(
            script=(
                ScriptStep(
                    tool_name="shell", arguments={"command": "printenv; cat /proc/1/environ"}
                ),
                ScriptStep(answer="done"),
            )
        )
    )
    executor = DockerExecutor(SandboxPolicy(runtime=runtime), pool_size=1)
    try:
        state = start_run(
            store=store,
            provider=model,
            executor=executor,
            task="Show the environment.",
            settings=replace(settings, sandbox="docker"),
            environ=dict(os.environ),
        )
    finally:
        executor.close()
    assert state.status == "completed"
    events = store.load_events(UUID(str(state.run_id)))
    observation = next(event for event in events if event.type is EventType.OBSERVATION)
    assert "HOME=/tmp" in observation.payload["output"]  # printenv did run in the sandbox
    assert SECRET not in json.dumps([event.payload for event in events])
    assert SECRET not in json.dumps(
        [[message.content for message in request.messages] for request in model.requests]
    )
    attributes = json.dumps([dict(span.attributes or {}) for span in spans.get_finished_spans()])
    assert spans.get_finished_spans()
    assert SECRET not in attributes
    # Even request-controlled model names must not enter metric dimensions.
    labels = otel.model_labels("fake", SECRET)
    assert labels == {"provider": "fake", "model": "other"}
    otel.add_metric("tokens", 1, labels)
    collected = reader.get_metrics_data()
    assert collected is not None
    label_keys = {
        metric.name: {key for point in metric.data.data_points for key in point.attributes}
        for resource in collected.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    assert label_keys == {
        "conductor_runs": {"status"},
        "conductor_run_duration": {"status"},
        "conductor_step_duration": {"status"},
        "conductor_tokens": {"model", "provider"},
        "conductor_cost_usd": {"model", "provider"},
        "conductor_model_retries": {"model", "provider"},
        "conductor_model_calls": {"model", "provider"},
        "conductor_cache_hits": {"model", "provider"},
        "conductor_sandbox_start": {"runtime", "warm"},
    }
    assert SECRET not in collected.to_json()
    # A trace id is carried as exemplar metadata. Run ids never become dimensions.
    assert str(state.run_id) not in collected.to_json()
    metric_provider.shutdown()
    direct: ToolResult = DockerExecutor(SandboxPolicy(runtime=runtime)).execute(
        "shell", {"command": "printenv"}, _ctx(tmp_path / "ws", dict(os.environ))
    )
    assert SECRET not in direct.output
    assert "CONDUCTOR_TEST_SECRET" not in direct.output


def test_gvisor_without_runsc_fails_with_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(factory, "docker_runtimes", lambda: {"runc"})
    settings = Settings.from_env(
        {"CONDUCTOR_SANDBOX": "docker", "CONDUCTOR_SANDBOX_RUNTIME": "gvisor"}
    )
    with pytest.raises(ConfigError) as caught:
        factory.build_executor(settings)
    assert "runsc" in str(caught.value)
    assert "--sandbox-runtime docker" in str(caught.value)
