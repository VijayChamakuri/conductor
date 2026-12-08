import os
from pathlib import Path

import pytest

from conductor.sandbox.policy import SandboxPolicy, docker_run_command, sandbox_env


def test_sandbox_env_drops_secrets() -> None:
    secret = "super-secret-value"
    env = sandbox_env(
        {
            "PATH": "/usr/bin",
            "LANG": "C.UTF-8",
            "ANTHROPIC_API_KEY": secret,
            "DATABASE_URL": "postgresql://conductor:conductor@localhost/conductor",
            "RANDOM_TOKEN": secret,
        },
        SandboxPolicy(),
    )
    blob = " ".join(f"{key}={value}" for key, value in env.items())
    assert secret not in blob
    assert "ANTHROPIC_API_KEY" not in env
    assert "DATABASE_URL" not in env
    assert "RANDOM_TOKEN" not in env
    assert env["HOME"] == "/tmp"


def test_docker_argv_is_closed_by_default() -> None:
    policy = SandboxPolicy(pids_limit=32, memory="128m", tmpfs_size="4m")
    argv = docker_run_command(
        name="conductor-test",
        policy=policy,
        workspace="/tmp/ws",
        guest="/tmp/guest.py",
        env=sandbox_env({"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-live"}, policy),
    )
    text = " ".join(argv)
    assert "--network" in argv
    assert argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv
    assert "/run:rw,nosuid,size=1m" in argv
    assert "--pids-limit" in argv
    assert "32" in argv
    assert "sk-live" not in text
    assert "ANTHROPIC_API_KEY" not in text
    assert "NET_ADMIN" not in argv


def test_allowlist_opens_bridge_and_records_cidrs() -> None:
    policy = SandboxPolicy(allow_cidrs=("10.0.0.1",))
    env = sandbox_env({}, policy)
    argv = docker_run_command(
        name="conductor-test",
        policy=policy,
        workspace="/tmp/ws",
        guest="/tmp/guest.py",
        env=env,
    )
    assert argv[argv.index("--network") + 1] == "bridge"
    assert "NET_ADMIN" in argv
    assert env["CONDUCTOR_ALLOW_CIDRS"] == "10.0.0.1"


def test_fixture_network_does_not_add_a_firewall() -> None:
    from conductor.sandbox.fixture import legacy_bridge_forward_command, network_create_command

    assert network_create_command("conductor-net-abc") == [
        "docker",
        "network",
        "create",
        "--internal",
        "conductor-net-abc",
    ]
    assert legacy_bridge_forward_command("br-abc") == [
        "iptables-legacy",
        "-I",
        "FORWARD",
        "1",
        "-i",
        "br-abc",
        "-o",
        "br-abc",
        "-j",
        "ACCEPT",
    ]
    policy = SandboxPolicy(network="conductor-net-abc")
    env = sandbox_env({}, policy)
    argv = docker_run_command(
        name="conductor-test",
        policy=policy,
        workspace="/tmp/ws",
        guest="/tmp/guest.py",
        env=env,
    )
    text = " ".join(argv)
    assert argv[argv.index("--network") + 1] == "conductor-net-abc"
    added = [argv[index + 1] for index, arg in enumerate(argv) if arg == "--cap-add"]
    # SETUID and SETGID let the entrypoint drop to the host uid. NET_ADMIN
    # is the firewall capability, and this path does not take it.
    assert added == ["SETUID", "SETGID"]
    assert "NET_ADMIN" not in argv
    assert "iptables" not in text
    assert "nft" not in text
    assert "CONDUCTOR_ALLOW_CIDRS" not in env
    assert "CONDUCTOR_ALLOW_ENDPOINTS" not in env


def test_fixture_namespace_is_not_the_bridge() -> None:
    policy = SandboxPolicy(network="container:conductor-fix-abc")
    argv = docker_run_command(
        name="conductor-test",
        policy=policy,
        workspace="/tmp/ws",
        guest="/tmp/guest.py",
        env=sandbox_env({}, policy),
    )
    assert argv[argv.index("--network") + 1] == "container:conductor-fix-abc"
    assert "NET_ADMIN" not in argv
    assert "host.docker.internal" not in argv


def test_root_worker_gives_the_workspace_to_the_tool_user(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chowned: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: chowned.append((path, uid, gid)))
    docker_run_command(
        name="conductor-test",
        policy=SandboxPolicy(),
        workspace=str(tmp_path),
        guest="/tmp/guest.py",
        env={},
    )
    assert chowned == [(str(tmp_path), 1000, 1000)]
