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


def test_fixture_endpoint_uses_the_bridge_and_not_dns() -> None:
    policy = SandboxPolicy(allow_endpoints=("172.17.0.2:8080",))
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
    assert env["CONDUCTOR_ALLOW_ENDPOINTS"] == "172.17.0.2:8080"
    assert "CONDUCTOR_ALLOW_CIDRS" not in env
    assert "host.docker.internal" not in argv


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
