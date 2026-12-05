from pathlib import Path
from uuid import UUID

from typer.testing import CliRunner

from conductor import __version__
from conductor.cli import app
from conductor.loop import prepare_run
from conductor.store import Store

runner = CliRunner()


def test_run_show_and_resume(store: Store, settings, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    del tmp_path
    result = runner.invoke(app, ["run", "Create hello.txt", "--direct"])
    assert result.exit_code == 0, result.output
    assert "status: completed" in result.stdout
    run_id = _run_id(result.stdout)
    workspace = settings.workspace_root / run_id
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello from conductor\n"

    shown = runner.invoke(app, ["show", run_id, "--direct"])
    assert shown.exit_code == 0
    assert "RunCompleted" in shown.stdout
    assert "hello.txt" in shown.stdout

    before = len(store.load_events(UUID(run_id)))
    resumed = runner.invoke(app, ["resume", run_id, "--direct"])
    assert resumed.exit_code == 0
    assert len(store.load_events(UUID(run_id))) == before


def test_resume_finishes_a_prepared_run(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    result = runner.invoke(app, ["resume", str(run_id), "--direct"])
    assert result.exit_code == 0, result.output
    assert "status: completed" in result.stdout


def test_show_unknown_run_fails() -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    result = runner.invoke(app, ["show", missing, "--direct"])
    assert result.exit_code == 1
    assert "no run" in f"{result.stderr or ''}{result.stdout}"


def test_db_init_is_quiet_when_current() -> None:
    result = runner.invoke(app, ["db", "init"])
    assert result.exit_code == 0, result.output
    assert "up to date" in result.stdout or "applied" in result.stdout


def test_version_matches_pyproject() -> None:
    import tomllib

    root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == __version__ == "0.1.0"
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "0.1.0"


def test_crash_after_observation_resumes_without_a_second_write(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    """The demo's crash is a committed observation, not a race with kill."""

    del store
    crashed = runner.invoke(
        app,
        [
            "run",
            "Create hello.txt",
            "--provider",
            "fake",
            "--crash-after",
            "observation",
            "--direct",
        ],
    )
    assert crashed.exit_code == 3, crashed.output
    assert "crashed on purpose" in crashed.stdout
    assert "status: running" in crashed.stdout
    assert "Observation" in crashed.stdout
    assert "RunCompleted" not in crashed.stdout
    run_id = _run_id(crashed.stdout)
    written = settings.workspace_root / run_id / "hello.txt"
    assert written.read_bytes() == b"hello from conductor\n"

    resumed = runner.invoke(app, ["resume", run_id, "--direct"])
    assert resumed.exit_code == 0, resumed.output
    assert "status: completed" in resumed.stdout
    assert resumed.stdout.count("file write") == 1
    assert written.read_bytes() == b"hello from conductor\n"

    unknown = runner.invoke(app, ["run", "Create hello.txt", "--crash-after", "nope", "--direct"])
    assert unknown.exit_code == 1
    assert "observation" in f"{unknown.stdout}{unknown.stderr}"


def test_fake_eval_uses_the_task_script_not_the_hello_demo(store: Store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """make-json does not ask for hello.txt. The demo script would fail it."""

    del store
    result = runner.invoke(
        app,
        [
            "eval",
            "run",
            "--provider",
            "fake",
            "--model",
            "fake-model",
            "--sandbox",
            "local",
            "--tasks",
            "make-json",
            "--k",
            "1",
            "--concurrency",
            "1",
            "--results-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "solved 1/1" in result.stdout


def test_help_lists_the_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for name in ("run", "show", "resume", "db", "eval"):
        assert name in result.stdout


def _run_id(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("run_id: "):
            return line.split("run_id: ", 1)[1].strip()
    raise AssertionError(output)


def test_diff_compares_recorded_turns(store: Store) -> None:
    from dataclasses import replace

    from conductor.config import Settings
    from conductor.loop import start_run
    from conductor.models.fake import FakeProvider, ScriptStep
    from conductor.tools.executor import LocalExecutor

    settings = replace(Settings.from_env(), cache_enabled=False)
    runs = [
        start_run(
            store=store,
            provider=FakeProvider(script=(ScriptStep(answer=answer),)),
            executor=LocalExecutor(),
            task="Answer the question",
            settings=settings,
        ).run_id
        for answer in ("First", "Second")
    ]
    assert all(runs)
    a, b = map(str, runs)
    result = runner.invoke(app, ["diff", a, b])
    assert result.exit_code == 0, result.output
    assert "First divergent step: 1" in result.stdout
    assert "Totals delta (B - A): 0 steps, 0 tokens, 0.00000000 USD" in result.stdout
    assert '"content": "First"' in result.stdout
    assert '"content": "Second"' in result.stdout
    assert "No divergent step." in runner.invoke(app, ["diff", a, a]).stdout
