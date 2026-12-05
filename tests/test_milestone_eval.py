import json
from pathlib import Path
from uuid import uuid4

from typer.testing import CliRunner

from conductor.cli import app
from conductor.db import connect
from conductor.eval.bootstrap import paired_bootstrap
from conductor.eval.compare import compare_payloads
from conductor.eval.jobs import CLAIM_SQL, claim_job, enqueue, make_job
from conductor.eval.runner import run_eval
from conductor.eval.scripted import scripted_provider
from conductor.eval.tasks import load_tasks
from conductor.store import Store
from conductor.swebench.estimate import estimate_subset
from conductor.swebench.harness import apply_gold_fix, copy_fixture, grade_fixture

runner = CliRunner()


def _scripted(task, _attempt, _settings):  # type: ignore[no-untyped-def]
    return scripted_provider(task)


def test_pinned_subset_estimate_does_not_call_a_model() -> None:
    payload = estimate_subset()
    assert payload["instances"] == 10
    assert payload["model"] == "claude-haiku-5-5"
    assert float(str(payload["usd_ceiling"])) > 0


def test_fixture_fail_to_pass_flips_after_the_gold_fix(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    copy_fixture(workspace)
    before = grade_fixture(workspace)
    assert before["fail_to_pass"] is False
    assert before["pass_to_pass"] is True
    apply_gold_fix(workspace)
    after = grade_fixture(workspace)
    assert after["passed"] is True


def test_tau_and_triage_gold_pass(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    for suite in ("tau", "triage"):
        payload = run_eval(
            tasks=load_tasks(suite=suite),
            settings=settings,
            store=store,
            provider_factory=_scripted,
            k=1,
            concurrency=1,
            eval_max_dollars=settings.eval_max_dollars,
            results_dir=settings.workspace_root / suite,
        )
        failed = [row["id"] for row in payload["tasks"] if row["successes"] != 1]
        assert failed == [], failed
        assert Path(payload["runs_dir"]).is_dir()
        saved = json.loads(Path(payload["json_path"]).read_text(encoding="utf-8"))
        assert saved["runs_dir"] == payload["runs_dir"]


def test_skip_locked_gives_each_worker_a_different_job(store: Store) -> None:
    batch = uuid4()
    enqueue(
        store,
        batch,
        [
            make_job(task_id="write-hello", suite="core"),
            make_job(task_id="tau-refund", suite="tau"),
        ],
    )
    first = connect(store.database_url)
    second = connect(store.database_url)
    try:
        row_a = first.execute(CLAIM_SQL).fetchone()
        row_b = second.execute(CLAIM_SQL).fetchone()
        assert row_a is not None and row_b is not None
        assert row_a["id"] != row_b["id"]
        first.commit()
        second.commit()
    finally:
        first.close()
        second.close()
    assert claim_job(store) is None


def test_significance_ignores_one_failure_in_a_large_suite() -> None:
    tasks = [(f"t{i}", 1, 1) for i in range(20)]
    baseline = _payload(tasks)
    current_tasks = tasks.copy()
    current_tasks[0] = ("t0", 0, 1)
    current = _payload(current_tasks, solved=19)
    strict = compare_payloads(baseline, current)
    assert strict.ok is False
    soft = compare_payloads(baseline, current, significance=True)
    assert soft.pass_ci_high is not None
    assert soft.pass_ci_high >= 0
    assert soft.ok is True


def test_significance_fails_when_every_task_regresses() -> None:
    baseline = _payload([(f"t{i}", 1, 1) for i in range(8)])
    current = _payload([(f"t{i}", 0, 1) for i in range(8)], solved=0)
    report = compare_payloads(baseline, current, significance=True)
    assert report.pass_ci_high is not None and report.pass_ci_high < 0
    assert report.ok is False


def test_bootstrap_interval_contains_zero_when_equal() -> None:
    interval = paired_bootstrap([1.0, 1.0, 0.0], [1.0, 1.0, 0.0], seed=0)
    assert interval.low <= 0 <= interval.high


def test_retrieval_recall_command(store: Store) -> None:  # type: ignore[no-untyped-def]
    del store
    result = runner.invoke(app, ["retrieval", "eval"])
    assert result.exit_code == 0, result.output
    assert "recall@5" in result.stdout


def _payload(tasks: list[tuple[str, int, int]], solved: int | None = None) -> dict:
    rows = []
    for task_id, successes, attempts in tasks:
        rows.append(
            {
                "id": task_id,
                "successes": successes,
                "attempts": attempts,
                "model_cost_usd": "0.00000000",
            }
        )
    counted = solved if solved is not None else sum(1 for _id, successes, _n in tasks if successes)
    return {
        "provider": "fake",
        "sandbox": "local",
        "tasks": rows,
        "summary": {
            "solved": counted,
            "total_billed_cost_usd": "0.00000000",
            "total_model_tokens": 1,
        },
    }
