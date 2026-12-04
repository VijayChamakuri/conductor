import json
from dataclasses import replace
from decimal import Decimal

from typer.testing import CliRunner

from conductor.cli import app
from conductor.eval.report import render_markdown
from conductor.eval.runner import run_eval
from conductor.eval.tasks import load_gold, load_tasks
from conductor.messages import ModelResponse
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.store import Store

runner = CliRunner()


def _script(task_id: str, url: str | None = None) -> tuple[ScriptStep, ...]:
    task = next(item for item in load_tasks() if item.id == task_id)
    steps: list[ScriptStep] = []
    for item in load_gold(task):
        if "answer" in item:
            steps.append(ScriptStep(answer=str(item["answer"])))
            continue
        arguments = json.loads(json.dumps(item["arguments"]).replace("{{FIXTURE_URL}}", url or ""))
        steps.append(ScriptStep(tool_name=str(item["tool"]), arguments=arguments))
    return tuple(steps)


def _factory(task, _attempt, _settings):  # type: ignore[no-untyped-def]
    return FakeProvider(script=_script(task.id))


def test_there_are_twenty_tasks() -> None:
    tasks = load_tasks()
    assert len(tasks) == 20
    assert len({task.id for task in tasks}) == 20


def test_gold_solves_every_task(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    payload = run_eval(
        tasks=load_tasks(),
        settings=settings,
        store=store,
        provider_factory=_factory,
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results",
    )
    failed = [row["id"] for row in payload["tasks"] if row["successes"] != 1]
    assert failed == [], payload["tasks"]
    assert payload["summary"]["solved"] == 20
    assert payload["stopped_reason"] is None
    # gold.json is a test oracle, not something the agent is handed.
    for row in payload["tasks"]:
        if not row["attempts"]:
            continue
        run_id = row["attempts"][0]["run_id"]
        workspace = settings.workspace_root / run_id
        assert not (workspace / "gold.json").exists()


def test_attempt_salt_keeps_samples_independent_and_reruns_free(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FakeProvider(script=_script("write-hello"))

    def factory(task, attempt, salted):  # type: ignore[no-untyped-def]
        del task, attempt, salted
        return provider

    task = load_tasks(["write-hello"])
    first = run_eval(
        tasks=task,
        settings=settings,
        store=store,
        provider_factory=factory,
        k=2,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-a",
    )
    assert provider.calls == 4
    assert first["tasks"][0]["flaky"] is False
    calls_after_first = provider.calls
    run_eval(
        tasks=task,
        settings=settings,
        store=store,
        provider_factory=factory,
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-b",
    )
    assert provider.calls == calls_after_first


def test_mixed_attempts_are_flaky(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    class Flip(FakeProvider):
        def complete(self, request):  # type: ignore[no-untyped-def]
            if request.cache_salt.endswith(":1"):
                return ModelResponse(
                    content="did not write the file",
                    tool_calls=(),
                    input_tokens=8,
                    output_tokens=4,
                    model=request.model,
                    provider=request.provider,
                    raw_content=({"type": "text", "text": "did not write the file"},),
                    stop_reason="end_turn",
                )
            return super().complete(request)

    provider = Flip(script=_script("write-hello"))
    payload = run_eval(
        tasks=load_tasks(["write-hello"]),
        settings=settings,
        store=store,
        provider_factory=lambda task, attempt, salted: provider,
        k=2,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-flaky",
    )
    row = payload["tasks"][0]
    assert row["flaky"] is True
    assert row["pass_at_1"] == 0.5
    assert row["pass_at_k"] == 1.0
    markdown = render_markdown(payload)
    assert "write-hello" in markdown
    assert "yes" in markdown


def test_eval_dollar_cap_stops_cleanly(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    priced = replace(settings, provider="anthropic", model="claude-haiku-5-5")
    script = (
        ScriptStep(
            tool_name="file",
            arguments={
                "operation": "write",
                "path": "hello.txt",
                "content": "hello from conductor\n",
            },
            input_tokens=100_000,
            output_tokens=1_000,
        ),
        ScriptStep(answer="done", input_tokens=100, output_tokens=20),
    )
    payload = run_eval(
        tasks=load_tasks(["write-hello", "copy-note"]),
        settings=priced,
        store=store,
        provider_factory=lambda task, attempt, salted: FakeProvider(script=script),
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("0.001"),
        results_dir=settings.workspace_root / "results-cap",
    )
    assert payload["stopped_reason"] == "eval_max_dollars"
    assert len(payload["tasks"]) == 1
    assert Decimal(payload["summary"]["total_cost_usd"]) > Decimal("0.001")


def test_report_names_pass_at_k_even_when_k_is_1() -> None:
    text = render_markdown(
        {
            "k": 1,
            "finished_at": "2026-12-04T00:00:00+00:00",
            "provider": "anthropic",
            "model": "claude-haiku-5-5",
            "sandbox": "docker",
            "stopped_reason": None,
            "tasks": [
                {
                    "id": "write-hello",
                    "successes": 0,
                    "attempts_recorded": 1,
                    "pass_at_1": 0.9,
                    "pass_at_k": 0.4,
                    "flaky": False,
                    "cost_usd": "0.0094",
                    "tokens": 10,
                    "wall_seconds": 1.0,
                }
            ],
            "summary": {
                "tasks": 1,
                "solved": 0,
                "pass_at_1_mean": 0.9,
                "pass_at_k_mean": 0.4,
                "total_cost_usd": "0.0094",
                "cost_per_solved_usd": None,
                "total_tokens": 10,
                "flaky": [],
            },
        }
    )
    assert "Mean pass@1 `0.900`" in text
    assert "Mean pass@k `0.400`" in text
    assert text.count("Mean pass@1") == 1


def test_eval_cli_smoke(store: Store, tmp_path) -> None:  # type: ignore[no-untyped-def]
    del store
    result = runner.invoke(
        app,
        [
            "eval",
            "run",
            "--provider",
            "fake",
            "--sandbox",
            "local",
            "--tasks",
            "write-hello",
            "--k",
            "1",
            "--concurrency",
            "1",
            "--results-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output
    written = list(tmp_path.glob("eval-*.json"))
    assert written
    report = runner.invoke(app, ["eval", "report", str(written[0])])
    assert report.exit_code == 0
    assert "write-hello" in report.stdout
    assert "not a published benchmark" in report.stdout
