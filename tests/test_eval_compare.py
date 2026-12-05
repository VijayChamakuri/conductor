"""Regression rules for `conductor eval compare`.

These tests build small JSON documents. They do not run the agent, call a
provider, or read the committed baseline, so a change to the measured
baseline does not rewrite the rules.
"""

import json
from pathlib import Path

from typer.testing import CliRunner

from conductor.cli import app
from conductor.eval.compare import (
    SCHEMA,
    baseline_from_result,
    compare_payloads,
    write_baseline,
)

runner = CliRunner()


def _result(
    tasks: list[tuple[str, int, int]],
    *,
    solved: int | None = None,
    billed: str = "0.00000000",
    tokens: int = 60,
    provider: str = "fake",
    sandbox: str = "docker",
    stopped: str | None = None,
) -> dict:
    rows = []
    for task_id, successes, attempts in tasks:
        rows.append(
            {
                "id": task_id,
                "successes": successes,
                "attempts_recorded": attempts,
                "attempts": [{"index": index} for index in range(attempts)],
            }
        )
    counted = solved if solved is not None else sum(1 for _, successes, _ in tasks if successes)
    return {
        "provider": provider,
        "sandbox": sandbox,
        "k": 1,
        "stopped_reason": stopped,
        "tasks": rows,
        "summary": {
            "tasks": len(rows),
            "solved": counted,
            "total_billed_cost_usd": billed,
            "total_model_cost_usd": billed,
            "total_cost_usd": billed,
            "total_model_tokens": tokens,
            "total_tokens": tokens,
        },
    }


def _baseline_from(
    tasks: list[tuple[str, int, int]],
    *,
    solved: int | None = None,
    billed: str = "0.00000000",
    tokens: int = 60,
) -> dict:
    return baseline_from_result(_result(tasks, solved=solved, billed=billed, tokens=tokens))


def test_matching_run_passes() -> None:
    tasks = [("write-hello", 1, 1), ("make-json", 1, 1)]
    report = compare_payloads(_baseline_from(tasks), _result(tasks))
    assert report.ok
    assert report.render().endswith("result: pass\n")
    assert all(task.verdict == "ok" for task in report.tasks)


def test_previously_passing_task_fails() -> None:
    baseline = _baseline_from([("write-hello", 1, 1), ("make-json", 1, 1)])
    current = _result([("write-hello", 1, 1), ("make-json", 0, 1)])
    report = compare_payloads(baseline, current)
    assert not report.ok
    by_id = {task.task_id: task.verdict for task in report.tasks}
    assert by_id["make-json"] == "regression"
    assert by_id["write-hello"] == "ok"
    assert report.current_solved < report.baseline_solved
    text = report.render()
    assert "make-json" in text
    assert "regression" in text
    assert "result: fail" in text


def test_fewer_successes_regresses_even_when_the_task_is_still_solved() -> None:
    baseline = _baseline_from([("write-hello", 2, 2)], solved=1)
    current = _result([("write-hello", 1, 2)], solved=1)
    report = compare_payloads(baseline, current)
    assert not report.ok
    assert report.tasks[0].verdict == "regression"
    assert report.current_solved == report.baseline_solved


def test_solved_count_drop_fails_on_its_own() -> None:
    tasks = [("write-hello", 1, 1)]
    baseline = _baseline_from(tasks)
    current = _result(tasks, solved=0)
    report = compare_payloads(baseline, current)
    assert not report.ok
    assert report.tasks[0].verdict == "ok"
    assert "regression" in report.render()


def test_token_and_cost_ceilings() -> None:
    baseline = _baseline_from([("write-hello", 1, 1)], billed="0.00000000", tokens=60)
    over_tokens = compare_payloads(baseline, _result([("write-hello", 1, 1)], tokens=61))
    assert not over_tokens.ok
    assert over_tokens.ceilings[1].name == "model tokens"
    assert over_tokens.ceilings[1].exceeded

    over_cost = compare_payloads(baseline, _result([("write-hello", 1, 1)], billed="0.00000001"))
    assert not over_cost.ok
    assert over_cost.ceilings[0].exceeded

    exact = compare_payloads(baseline, _result([("write-hello", 1, 1)], tokens=60))
    assert exact.ok
    assert all(not item.exceeded for item in exact.ceilings)


def test_lower_tokens_are_not_a_regression() -> None:
    baseline = _baseline_from([("write-hello", 1, 1)], tokens=60)
    report = compare_payloads(baseline, _result([("write-hello", 1, 1)], tokens=30))
    assert report.ok


def test_new_failure_and_new_pass_do_not_fail_the_gate() -> None:
    baseline = _baseline_from([("write-hello", 1, 1)])
    current = _result([("write-hello", 1, 1), ("brand-new", 0, 1)])
    report = compare_payloads(baseline, current)
    assert report.ok
    assert report.tasks[-1].verdict == "new"

    improved = compare_payloads(
        _baseline_from([("write-hello", 0, 1)], solved=0),
        _result([("write-hello", 1, 1)]),
    )
    assert improved.ok
    assert improved.tasks[0].verdict == "improved"
    assert any("solved increased" in note for note in improved.notes)


def test_missing_passing_task_regresses_and_missing_failure_does_not() -> None:
    baseline = _baseline_from([("write-hello", 1, 1), ("make-json", 0, 1)], solved=1)
    current = _result([("make-json", 0, 1)], solved=0)
    report = compare_payloads(baseline, current)
    assert not report.ok
    assert report.tasks[0].verdict == "missing"

    only_failure_removed = compare_payloads(
        _baseline_from([("write-hello", 1, 1), ("make-json", 0, 1)], solved=1),
        _result([("write-hello", 1, 1)]),
    )
    assert only_failure_removed.ok
    assert only_failure_removed.tasks[1].verdict == "dropped"


def test_two_full_results_use_the_first_as_the_ceiling() -> None:
    first = _result([("write-hello", 1, 1)], tokens=40, billed="0.00000000")
    second = _result([("write-hello", 1, 1)], tokens=41, billed="0.00000000")
    report = compare_payloads(first, second)
    assert not report.ok
    assert any(item.name == "model tokens" and item.exceeded for item in report.ceilings)


def test_wall_time_is_not_part_of_the_baseline() -> None:
    document = _baseline_from([("write-hello", 1, 1)])
    assert document["schema"] == SCHEMA
    assert "wall" not in json.dumps(document)
    assert document["ceilings"]["billed_cost_usd"] == "0.00000000"
    assert document["ceilings"]["model_tokens"] == 60


def test_duplicate_task_id_is_rejected() -> None:
    payload = _result([("write-hello", 1, 1)])
    payload["tasks"].append(dict(payload["tasks"][0]))
    try:
        compare_payloads(payload, payload)
    except ValueError as exc:
        assert "duplicate" in str(exc)
    else:
        raise AssertionError("duplicate task ids should be rejected")


def test_cli_compare_exit_codes(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    current = tmp_path / "current.json"
    write_baseline(
        _write(tmp_path / "source.json", _result([("write-hello", 1, 1)])),
        baseline,
    )
    _write(current, _result([("write-hello", 1, 1)]))
    ok = runner.invoke(app, ["eval", "compare", str(baseline), str(current)])
    assert ok.exit_code == 0, ok.output
    assert "result: pass" in ok.stdout

    _write(current, _result([("write-hello", 0, 1)], solved=0))
    bad = runner.invoke(app, ["eval", "compare", str(baseline), str(current)])
    assert bad.exit_code == 1
    assert "result: fail" in bad.stdout

    missing = runner.invoke(app, ["eval", "compare", str(baseline), str(tmp_path / "nope.json")])
    assert missing.exit_code == 1
    assert "no eval result" in f"{missing.stdout}{missing.stderr}"


def test_cli_baseline_writes_the_slim_file(tmp_path: Path) -> None:
    source = _write(tmp_path / "eval.json", _result([("make-json", 1, 1), ("write-hello", 1, 1)]))
    output = tmp_path / "nested" / "baseline.json"
    result = runner.invoke(app, ["eval", "baseline", str(source), "--output", str(output)])
    assert result.exit_code == 0, result.output
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["schema"] == SCHEMA
    assert [task["id"] for task in document["tasks"]] == ["make-json", "write-hello"]
    assert "run_id" not in output.read_text(encoding="utf-8")


def test_paid_eval_workflow_cannot_run_on_a_pull_request() -> None:
    """The Anthropic workflow is manual. The gate workflow has no API key."""

    root = Path(__file__).resolve().parents[1]
    gate = (root / ".github/workflows/eval-gate.yml").read_text(encoding="utf-8")
    paid = (root / ".github/workflows/eval-anthropic.yml").read_text(encoding="utf-8")
    assert "pull_request:" in gate
    assert "branches: [main]" in gate
    assert "ANTHROPIC" not in gate
    assert "workflow_dispatch:" in paid
    assert "pull_request" not in paid
    assert "\npush:" not in paid and "\n  push:" not in paid
    assert "--provider fake" in gate
    assert "--provider anthropic" in paid
    assert "--max-eval-dollars 2" in paid


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path
