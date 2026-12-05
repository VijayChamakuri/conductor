"""Sandbox behavior. Skipped when the Docker daemon is not reachable."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from conductor.config import Settings
from conductor.eval.runner import run_eval
from conductor.eval.tasks import load_tasks
from conductor.events import EventType
from conductor.loop import start_run
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.models.gemini import GeminiProvider
from conductor.models.quota import GEMINI_FLASH_LITE
from conductor.sandbox.docker_exec import DockerExecutor
from conductor.sandbox.fixture import FIXTURE_URL, DockerFixture
from conductor.sandbox.policy import SandboxPolicy
from conductor.session import close_resource, open_executor
from conductor.store import Store
from conductor.swebench.generate import _git, _patch
from conductor.tools.base import ToolContext
from tests.test_eval import _script

pytestmark = pytest.mark.skipif(
    subprocess.run(["docker", "info"], capture_output=True, check=False).returncode != 0,
    reason="Docker daemon is not available",
)


def _executor(**kwargs: object) -> DockerExecutor:
    policy = SandboxPolicy(**kwargs)  # type: ignore[arg-type]
    return DockerExecutor(policy)


def _ctx(workspace: Path, environ: dict[str, str] | None = None) -> ToolContext:
    workspace.mkdir(parents=True, exist_ok=True)
    return ToolContext(workspace=workspace, environ=environ if environ is not None else os.environ)


def test_file_write_lands_on_the_host(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    result = _executor().execute(
        "file",
        {"operation": "write", "path": "hello.txt", "content": "hi\n"},
        _ctx(workspace),
    )
    assert not result.is_error, result.output
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hi\n"


def test_gemini_search_and_patch_from_docker_reaches_swebench_diff(
    store: Store,
    settings: Settings,
    tmp_path: Path,
) -> None:
    run_id = uuid4()
    workspace = settings.workspace_root / str(run_id)
    workspace.mkdir(parents=True)
    source = workspace / "app.py"
    source.write_text("def calculate():\n    return 1\n", encoding="utf-8")
    (workspace / "attachment.txt").write_bytes(b"binary\x00fixture")
    outside = tmp_path / "outside.txt"
    outside.write_text("calculate", encoding="utf-8")
    (workspace / "linked.txt").symlink_to(outside)

    repo = tmp_path / "trusted.git"
    _git("init", "--bare", str(repo))
    git = (f"--git-dir={repo}", f"--work-tree={workspace}", "-c", "core.bare=false")
    _git(*git, "add", "--all", cwd=workspace)
    _git(
        *git,
        "-c",
        "user.email=fixture@example.org",
        "-c",
        "user.name=Fixture",
        "commit",
        "-m",
        "Base",
        cwd=workspace,
    )
    base = _git(*git, "rev-parse", "HEAD").strip()

    search = {
        "functionCall": {"name": "search", "args": {"query": "calculate"}},
        "thoughtSignature": "search-signature",
    }
    patch = {
        "functionCall": {
            "name": "file",
            "args": {
                "operation": "patch",
                "path": "app.py",
                "old_string": "return 1",
                "new_string": "return 2",
            },
        },
        "thoughtSignature": "patch-signature",
    }
    replies = [search, patch, {"text": "Updated calculate."}]
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["contents"])
        content = {"parts": [replies[len(requests) - 1]]}
        return httpx.Response(
            200, json={"candidates": [{"content": content, "finishReason": "STOP"}]}
        )

    settings = replace(
        settings,
        provider="gemini",
        model=GEMINI_FLASH_LITE,
        sandbox="docker",
        price_in=Decimal(0),
        price_out=Decimal(0),
    )
    executor = open_executor(settings, store)
    try:
        with httpx.Client(
            base_url="http://gemini.test", transport=httpx.MockTransport(respond)
        ) as client:
            state = start_run(
                store=store,
                provider=GeminiProvider(api_key="fixture", client=client),
                executor=executor,
                task="Change calculate to return 2.",
                settings=settings,
                run_id=run_id,
            )
    finally:
        close_resource(executor)

    assert state.status == "completed"
    events = store.load_events(run_id)
    observations = [event.payload for event in events if event.type is EventType.OBSERVATION]
    assert [(p["name"], p["output"], p["is_error"]) for p in observations] == [
        ("search", "app.py", False),
        ("file", "patched app.py", False),
    ]
    assert requests[1][-2]["parts"] == [search]
    assert requests[1][-1]["parts"] == [
        {"functionResponse": {"name": "search", "response": {"output": "app.py"}}}
    ]
    assert requests[2][-2]["parts"] == [patch]
    assert requests[2][-1]["parts"][0]["functionResponse"]["name"] == "file"
    assert source.read_text(encoding="utf-8") == "def calculate():\n    return 2\n"
    assert "-    return 1\n+    return 2" in _patch(workspace, repo, base)


def test_egress_is_denied_by_default(tmp_path: Path) -> None:
    result = _executor().execute(
        "shell",
        {
            "command": "python -c 'import socket; socket.create_connection((\"1.1.1.1\", 443), 3)'",
            "timeout_seconds": 15,
        },
        _ctx(tmp_path / "ws"),
    )
    assert result.is_error, result.output


def test_http_tool_is_denied_without_an_allowlist(tmp_path: Path) -> None:
    result = _executor().execute(
        "http",
        {"method": "GET", "url": "http://1.1.1.1/"},
        _ctx(tmp_path / "ws"),
    )
    assert result.is_error, result.output
    assert "request failed: GET http://1.1.1.1/" in result.output


def _conductor_container_ids() -> set[str]:
    running = subprocess.run(
        ["docker", "ps", "-q", "--filter", "name=conductor-"],
        capture_output=True,
        text=True,
        check=False,
    )
    return {line for line in running.stdout.split() if line}


def test_timeout_kills_the_container(tmp_path: Path) -> None:
    # `name=conductor-` is a substring. `docker compose` names the database
    # `conductor-postgres-1`, so "no container at all" fails whenever the
    # documented Postgres is up. The tool container is the new id.
    before = _conductor_container_ids()
    result = _executor().execute(
        "shell",
        {"command": "sleep 30", "timeout_seconds": 2},
        _ctx(tmp_path / "ws"),
    )
    assert result.is_error
    assert "killed" in result.output
    assert _conductor_container_ids() - before == set()


def test_fork_bomb_is_contained(tmp_path: Path) -> None:
    result = _executor(pids_limit=32).execute(
        "shell",
        {
            "command": "python -c 'import os\nwhile True:\n    os.fork()'",
            "timeout_seconds": 8,
        },
        _ctx(tmp_path / "ws"),
    )
    assert result.is_error
    # The pid limit either makes fork raise, or the timeout kills the container.
    contained = "killed" in result.output or "Resource temporarily unavailable" in result.output
    assert contained, result.output
    probe = subprocess.run(["docker", "info"], capture_output=True, check=False)
    assert probe.returncode == 0


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux mkfs.ext4 and loop mounts")
def test_disk_fill_is_contained(tmp_path: Path) -> None:
    image = tmp_path / "ws.img"
    mount = tmp_path / "mnt"
    mount.mkdir()
    subprocess.run(
        ["dd", "if=/dev/zero", f"of={image}", "bs=1M", "count=8"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["mkfs.ext4", "-F", str(image)], check=True, capture_output=True)
    mounted = subprocess.run(
        ["sudo", "mount", "-o", "loop", str(image), str(mount)],
        check=False,
    )
    if mounted.returncode != 0:
        pytest.skip("cannot mount a loop filesystem for the disk-fill test")
    try:
        subprocess.run(["sudo", "chmod", "777", str(mount)], check=True)
        result = _executor().execute(
            "shell",
            {
                "command": "dd if=/dev/zero of=/workspace/big bs=1M count=64",
                "timeout_seconds": 20,
            },
            _ctx(mount),
        )
        assert result.is_error, result.output
        big = mount / "big"
        size = big.stat().st_size if big.exists() else 0
        assert size < 16 * 1024 * 1024
    finally:
        subprocess.run(["sudo", "umount", str(mount)], check=False)


def test_root_is_read_only_and_process_is_not_root(tmp_path: Path) -> None:
    result = _executor().execute(
        "shell",
        {"command": "id -u; touch /etc/owned; echo touched:$?"},
        _ctx(tmp_path / "ws"),
    )
    assert str(os.getuid()) in result.output
    assert "touched:0" not in result.output


def test_secrets_do_not_enter_the_container_or_the_event_log(
    store: Store,
    settings,
    tmp_path: Path,
) -> None:
    secret = "sk-should-not-leak"
    env = {**os.environ, "ANTHROPIC_API_KEY": secret, "RANDOM_TOKEN": secret}
    provider = FakeProvider(
        script=(
            ScriptStep(tool_name="shell", arguments={"command": "printenv"}),
            ScriptStep(answer="done"),
        )
    )
    state = start_run(
        store=store,
        provider=provider,
        executor=DockerExecutor(),
        task="Show the environment, then stop.",
        settings=settings,
        environ=env,
    )
    assert state.status == "completed"
    blob = json.dumps([event.payload for event in store.load_events(_uuid(state.run_id))])
    assert secret not in blob
    direct = _executor().execute("shell", {"command": "printenv"}, _ctx(tmp_path / "ws", env))
    assert secret not in direct.output


def test_write_hello_checker_passes_under_docker(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    payload = run_eval(
        tasks=load_tasks(["write-hello"]),
        settings=replace(settings, sandbox="docker"),
        store=store,
        provider_factory=lambda task, attempt, salted: FakeProvider(script=_script(task.id)),
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-docker-hello",
    )
    assert payload["tasks"][0]["successes"] == 1, payload["tasks"][0]


def test_http_health_reaches_only_the_fixture(store: Store, settings, tmp_path: Path) -> None:
    payload = run_eval(
        tasks=load_tasks(["http-health"]),
        settings=replace(settings, sandbox="docker"),
        store=store,
        provider_factory=lambda task, attempt, salted: FakeProvider(script=_script(task.id)),
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-docker-http",
    )
    assert payload["tasks"][0]["successes"] == 1, payload["tasks"][0]["attempts"]

    fixture = DockerFixture({"/health": "ok\n"}, image="conductor-sandbox:local")
    fixture.start()
    try:
        assert fixture.url == FIXTURE_URL
        executor = DockerExecutor(SandboxPolicy(network=fixture.network))
        allowed = executor.execute(
            "http",
            {"method": "GET", "url": FIXTURE_URL + "/health"},
            _ctx(tmp_path / "allow"),
        )
        assert not allowed.is_error, allowed.output
        assert "ok" in allowed.output
        blocked = executor.execute(
            "shell",
            {
                "command": (
                    "python -c 'import socket; socket.create_connection((\"1.1.1.1\", 443), 3)'"
                ),
                "timeout_seconds": 10,
            },
            _ctx(tmp_path / "block"),
        )
        assert blocked.is_error, blocked.output
    finally:
        fixture.stop()


def test_fixture_network_is_internal_and_removed() -> None:
    fixture = DockerFixture({"/health": "ok\n"}, image="conductor-sandbox:local")
    fixture.start()
    network = fixture.network
    name = fixture.name
    try:
        inspected = subprocess.run(
            ["docker", "network", "inspect", network],
            capture_output=True,
            text=True,
            check=True,
        )
        assert '"Internal": true' in inspected.stdout
    finally:
        fixture.stop()
    assert (
        subprocess.run(["docker", "network", "inspect", network], capture_output=True).returncode
        != 0
    )
    assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0


def test_fixture_cleans_up_when_the_probe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(image: str, network: str, url: str, body: str) -> str:
        del image, network, url, body
        raise RuntimeError("probe failed: connection refused")

    monkeypatch.setattr("conductor.sandbox.fixture._probe_from_network", boom)
    fixture = DockerFixture({"/health": "ok\n"}, image="conductor-sandbox:local")
    network = fixture.network
    name = fixture.name
    with pytest.raises(RuntimeError, match="probe failed"):
        fixture.start()
    assert (
        subprocess.run(["docker", "network", "inspect", network], capture_output=True).returncode
        != 0
    )
    assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0


def _uuid(value: str | None):
    from uuid import UUID

    assert value is not None
    return UUID(value)
