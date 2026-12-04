import json
from dataclasses import replace
from decimal import Decimal

from typer.testing import CliRunner

from conductor.cli import app
from conductor.eval.report import render_markdown, render_trace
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


def _file_equals(checker: dict) -> list[dict]:  # type: ignore[type-arg]
    kind = checker.get("type")
    if kind == "file_equals":
        return [checker]
    if kind == "all":
        found: list[dict] = []  # type: ignore[type-arg]
        for child in checker.get("checks") or []:
            found.extend(_file_equals(dict(child)))
        return found
    return []


def test_exact_byte_checkers_are_stated_in_the_prompt() -> None:
    """file_equals is byte-exact. The prompt has to say so, including a trailing newline."""

    gaps: list[str] = []
    for task in load_tasks():
        prompt = task.prompt.lower()
        states_exactness = "nothing else" in prompt or "exact" in prompt
        for check in _file_equals(task.checker):
            content = str(check["content"])
            path = str(check["path"])
            if content.endswith("\n") and "newline" not in prompt:
                gaps.append(f"{task.id} {path} ends with a newline the prompt never mentions")
            if not states_exactness:
                gaps.append(f"{task.id} {path} is exact bytes and the prompt does not say so")
    assert gaps == []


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


def test_changed_prompt_or_tool_schema_misses_the_cache(store: Store) -> None:
    from conductor.messages import Message, ModelRequest, ToolSpec
    from conductor.models.router import CachingProvider, request_cache_key
    from conductor.prompts import SYSTEM_PROMPT

    inner = FakeProvider(script=(ScriptStep(answer="done", input_tokens=30, output_tokens=5),))
    caching = CachingProvider(inner, store, enabled=True)
    tools = (
        ToolSpec(
            name="file",
            description="Read and write workspace files.",
            parameters={"type": "object"},
        ),
    )
    other_tools = (
        ToolSpec(
            name="file",
            description="Read and write workspace files.",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        ),
    )

    def ask(task: str, specs: tuple[ToolSpec, ...], salt: str) -> None:
        caching.complete(
            ModelRequest(
                provider="anthropic",
                model="claude-haiku-5-5",
                system=SYSTEM_PROMPT,
                messages=(Message(role="user", content=task),),
                tools=specs,
                temperature=0,
                max_output_tokens=1024,
                thinking="disabled",
                effort="low",
                cache_salt=salt,
            )
        )

    ask("Create hello.txt", tools, "write-hello:0")
    assert inner.calls == 1
    ask("Create hello.txt", tools, "write-hello:0")
    assert inner.calls == 1
    ask("Create hello.txt with a trailing newline.", tools, "write-hello:0")
    assert inner.calls == 2
    ask("Create hello.txt", other_tools, "write-hello:0")
    assert inner.calls == 3
    ask("Create hello.txt", tools, "write-hello:1")
    assert inner.calls == 4

    same = ModelRequest(
        provider="anthropic",
        model="claude-haiku-5-5",
        system=SYSTEM_PROMPT,
        messages=(Message(role="user", content="Create hello.txt"),),
        tools=tools,
        temperature=0,
        max_output_tokens=1024,
        thinking="disabled",
        effort="low",
        cache_salt="write-hello:0",
    )
    changed_model = replace(same, model="claude-haiku-4-5")
    changed_system = replace(same, system=SYSTEM_PROMPT + "\nExtra line.\n")
    assert request_cache_key(same) != request_cache_key(changed_model)
    assert request_cache_key(same) != request_cache_key(changed_system)


def test_cached_rerun_keeps_model_cost_and_no_cache_bills_again(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    priced = replace(settings, provider="anthropic", model="claude-haiku-5-5", cache_enabled=True)
    provider = FakeProvider(script=_script("write-hello"))

    def factory(task, attempt, salted):  # type: ignore[no-untyped-def]
        del task, attempt, salted
        return provider

    first = run_eval(
        tasks=load_tasks(["write-hello"]),
        settings=priced,
        store=store,
        provider_factory=factory,
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-fresh",
    )
    calls_after_first = provider.calls
    model_cost = Decimal(first["summary"]["total_model_cost_usd"])
    assert model_cost > 0
    assert Decimal(first["summary"]["total_billed_cost_usd"]) == model_cost
    assert first["summary"]["cached_attempts"] == 0
    assert first["tasks"][0]["attempts"][0]["cached"] is False
    assert "0E" not in first["summary"]["cost_per_solved_usd"]

    second = run_eval(
        tasks=load_tasks(["write-hello"]),
        settings=priced,
        store=store,
        provider_factory=factory,
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-cached",
    )
    assert provider.calls == calls_after_first
    assert Decimal(second["summary"]["total_billed_cost_usd"]) == 0
    assert Decimal(second["summary"]["total_model_cost_usd"]) == model_cost
    assert second["summary"]["cached_attempts"] == 1
    assert second["tasks"][0]["attempts"][0]["cached"] is True
    assert second["summary"]["total_billed_tokens"] == 0
    assert second["summary"]["total_model_tokens"] == first["summary"]["total_model_tokens"]
    text = render_markdown(second)
    assert "Billed this run USD `0.00000000`" in text
    assert f"Model cost USD `{second['summary']['total_model_cost_usd']}`" in text
    assert "Cached attempts `1` of `1`" in text
    assert "0E-8" not in text
    assert "0E" not in second["summary"]["cost_per_solved_usd"]

    third = run_eval(
        tasks=load_tasks(["write-hello"]),
        settings=replace(priced, cache_enabled=False),
        store=store,
        provider_factory=factory,
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-nocache",
    )
    assert provider.calls > calls_after_first
    assert Decimal(third["summary"]["total_billed_cost_usd"]) == model_cost
    assert third["summary"]["cached_attempts"] == 0


def test_failed_attempt_records_the_tool_error(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    script = (
        ScriptStep(tool_name="shell", arguments={"command": "python -c 'raise SystemExit(3)'"}),
        ScriptStep(answer="gave up"),
    )
    payload = run_eval(
        tasks=load_tasks(["write-hello"]),
        settings=settings,
        store=store,
        provider_factory=lambda task, attempt, salted: FakeProvider(script=script),
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-tool-error",
    )
    detail = payload["tasks"][0]["attempts"][0]["detail"]
    assert "missing hello.txt" in detail
    assert "shell error:" in detail
    assert "exited 3" in detail


def test_eval_show_prints_the_checker_reason_and_observations(tmp_path) -> None:  # type: ignore[no-untyped-def]
    payload = {
        "tasks": [
            {
                "id": "http-health",
                "attempts": [
                    {
                        "index": 0,
                        "run_id": "7a0507f2-1e06-4715-b4e9-9356c1efaafb",
                        "passed": False,
                        "status": "completed",
                        "detail": "health.txt was 'HTTP 200\\nok\\n', expected 'ok\\n'",
                        "fixture_url": "http://172.17.0.2:8080",
                        "observations": [
                            {
                                "name": "http",
                                "arguments": {
                                    "method": "GET",
                                    "url": "http://172.17.0.2:8080/health",
                                },
                                "output": "HTTP 200\nok\n",
                                "is_error": False,
                            }
                        ],
                    }
                ],
            }
        ]
    }
    path = tmp_path / "eval.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    text = render_trace(json.loads(path.read_text(encoding="utf-8")), "http-health")
    assert "run_id 7a0507f2-1e06-4715-b4e9-9356c1efaafb" in text
    assert "health.txt was" in text
    assert "fixture_url http://172.17.0.2:8080" in text
    assert "HTTP 200" in text
    assert "http://172.17.0.2:8080/health" in text
    result = runner.invoke(app, ["eval", "show", str(path), "--task", "http-health"])
    assert result.exit_code == 0, result.output
    assert "health.txt was" in result.stdout
    missing = runner.invoke(app, ["eval", "show", str(path), "--task", "missing-task"])
    assert missing.exit_code == 0
    assert "no task missing-task" in missing.stdout


def test_run_eval_stores_observations(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    payload = run_eval(
        tasks=load_tasks(["write-hello"]),
        settings=settings,
        store=store,
        provider_factory=lambda task, attempt, salted: FakeProvider(script=_script(task.id)),
        k=1,
        concurrency=1,
        eval_max_dollars=Decimal("2"),
        results_dir=settings.workspace_root / "results-trace",
    )
    observations = payload["tasks"][0]["attempts"][0]["observations"]
    assert observations
    assert observations[0]["name"] == "file"
    assert "hello from conductor" in json.dumps(observations[0])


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


def test_report_renders_scientific_decimals_as_fixed_point() -> None:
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
                    "successes": 1,
                    "attempts_recorded": 1,
                    "pass_at_1": 1.0,
                    "pass_at_k": 1.0,
                    "flaky": False,
                    "cost_usd": "0E-8",
                    "model_cost_usd": "5E-4",
                    "tokens": 0,
                    "wall_seconds": 1.0,
                }
            ],
            "summary": {
                "tasks": 1,
                "solved": 1,
                "pass_at_1_mean": 1.0,
                "pass_at_k_mean": 1.0,
                "total_cost_usd": "0E-8",
                "total_billed_cost_usd": "0E-8",
                "total_model_cost_usd": "5E-4",
                "cost_per_solved_usd": "0E-8",
                "total_tokens": 0,
                "total_billed_tokens": 0,
                "total_model_tokens": 40,
                "cached_attempts": 1,
                "attempts": 1,
                "flaky": [],
            },
        }
    )
    assert "0E-8" not in text
    assert "5E-4" not in text
    assert "Billed this run USD `0.00000000`" in text
    assert "Model cost USD `0.00050000`" in text
    assert "Cost per solved task USD `0.00000000`" in text
    assert "| write-hello | 1/1 | 1.000 | 1.000 | 0.00050000 | 0 | 1.000 | no |" in text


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
