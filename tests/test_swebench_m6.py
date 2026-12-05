from __future__ import annotations

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from conductor import runqueue
from conductor.config import Settings
from conductor.events import EventType
from conductor.fold import fold
from conductor.loop import prepare_run
from conductor.messages import ModelRequest
from conductor.models.gemini import GeminiProvider
from conductor.models.quota import (
    GEMINI_FLASH_LITE,
    PACIFIC,
    Bucket,
    DailyQuotaExceeded,
    Quota,
    QuotaLimiter,
    next_reset,
)
from conductor.models.retry import RetryingProvider, RetryPolicy
from conductor.models.stub_server import StubServer
from conductor.store import Store
from conductor.swebench.estimate import HAIKU, check_cap, estimate_subset, format_estimate
from conductor.swebench.generate import Generation, _patch, generate
from conductor.swebench.requests import MeteredProvider, RequestLedger, ReservationExhausted
from conductor.swebench.results import collect, instance_bootstrap, render, summarize
from conductor.swebench.subset import SUBSET_SIZE, load_pinned, sample_ids
from conductor.tools.executor import LocalExecutor
from conductor.worker import Worker, WorkerOptions


def test_token_buckets_and_pacific_reset() -> None:
    before = datetime(2026, 3, 8, 7, 59, tzinfo=UTC)
    quota = Quota(rpm=2, tpm=100, rpd=3)
    initial = Bucket(before, 2, 100, before.astimezone(PACIFIC).date(), 0)
    used, wait = initial.take(quota, before, 90)
    assert used is not None and wait == 0
    assert used.take(quota, before, 60) == (None, 30)
    used, wait = used.take(quota, before, 10)
    assert used is not None and wait == 0
    assert used.take(quota, before, 1) == (None, 30)
    later = before + timedelta(seconds=30)
    used, wait = used.take(quota, later, 1)
    assert used is not None and wait == 0
    reset = next_reset(later)
    assert reset == datetime(2026, 3, 8, 8, tzinfo=UTC)
    with pytest.raises(DailyQuotaExceeded) as blocked:
        used.take(quota, later, 1)
    assert blocked.value.resume_at == reset
    next_day, wait = used.take(quota, reset, 1)
    assert next_day is not None and wait == 0
    assert next_day.requests_today == 1
    assert next_reset(reset) - reset == timedelta(hours=23)


@pytest.mark.parametrize("remote_daily", [True, False])
def test_daily_pause_resumes_committed_tool_work(
    store: Store,
    settings: Settings,
    remote_daily: bool,
) -> None:
    now = datetime(2026, 8, 3, 6, 59, tzinfo=UTC)
    settings = replace(
        settings,
        provider="gemini",
        model=GEMINI_FLASH_LITE,
        price_in=Decimal(0),
        price_out=Decimal(0),
    )
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    job_id = runqueue.enqueue_run(store, run_id, kind="eval")
    owner = "m6-test"
    worker = Worker(store, settings, WorkerOptions(owner), executor=LocalExecutor(), log=False)
    reply = [
        (
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "file",
                                        "args": {
                                            "operation": "write",
                                            "path": "hello.txt",
                                            "content": "hello",
                                        },
                                    }
                                }
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 10},
            },
        ),
    ]
    if remote_daily:
        reply.append(
            (
                429,
                {
                    "error": {
                        "status": "RESOURCE_EXHAUSTED",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                "violations": [
                                    {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}
                                ],
                            },
                        ],
                    }
                },
            )
        )
    reply.append((200, {"candidates": [{"content": {"parts": [{"text": "Done"}]}}]}))
    quota = Quota(rpd=500 if remote_daily else 1)
    ledger = RequestLedger(store, run_id)
    with StubServer(gemini_responses=reply) as stub:

        def provider() -> RetryingProvider:
            limiter = QuotaLimiter(store, "gemini", GEMINI_FLASH_LITE, quota, clock=lambda: now)
            gemini = GeminiProvider(
                api_key="fixture",
                base_url=stub.base_url.removesuffix("/v1"),
                limiter=limiter,
            )
            return RetryingProvider(
                MeteredProvider(gemini, ledger, 12), RetryPolicy(sleep=lambda _: None)
            )

        job = runqueue.claim(store, owner, 30, kind="eval", run_id=run_id, ready_at=now)
        assert job is not None
        worker.run_eval_job(job, provider())
        waiting = runqueue.get_job(store, job_id)
        assert waiting is not None
        reset = next_reset(now)
        assert waiting["state"] == "queued"
        assert waiting["not_before"] == reset
        assert waiting["attempts"] == 0
        events = store.load_events(run_id)
        assert fold(events).status == "running"
        assert sum(event.type is EventType.OBSERVATION for event in events) == 1
        assert runqueue.claim(store, owner, 30, kind="eval", run_id=run_id, ready_at=now) is None
        assert len(stub.requests) == (2 if remote_daily else 1)

        now = reset
        job = runqueue.claim(store, owner, 30, kind="eval", run_id=run_id, ready_at=now)
        assert job is not None
        worker.run_eval_job(job, provider())
        final = store.load_events(run_id)
        assert final[: len(events)] == events
        assert fold(final).status == "completed"
        assert sum(event.type is EventType.OBSERVATION for event in final) == 1
        assert (settings.workspace_root / str(run_id) / "hello.txt").read_text() == "hello"
        assert len(stub.requests) == len(ledger.results()) == (3 if remote_daily else 2)
        assert stub.requests[-1]["contents"][-1]["parts"][0]["functionResponse"]["name"] == "file"


def test_minute_limit_still_retries(store: Store) -> None:
    responses = [
        (
            429,
            {
                "error": {
                    "status": "RESOURCE_EXHAUSTED",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                            "violations": [
                                {"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}
                            ],
                        }
                    ],
                }
            },
        ),
        (200, {"candidates": [{"content": {"parts": [{"text": "Done"}]}}]}),
    ]
    request = ModelRequest(
        provider="gemini",
        model=GEMINI_FLASH_LITE,
        system="test",
        messages=(),
        tools=(),
        temperature=0,
        thinking="disabled",
        effort="low",
        max_output_tokens=1024,
    )
    with StubServer(gemini_responses=responses) as stub:
        limiter = QuotaLimiter(store, "gemini", GEMINI_FLASH_LITE, Quota())
        adapter = GeminiProvider(
            api_key="fixture",
            base_url=stub.base_url.removesuffix("/v1"),
            limiter=limiter,
        )
        provider = RetryingProvider(adapter, RetryPolicy(sleep=lambda _: None))
        try:
            assert provider.complete(request).attempts == 2
        finally:
            provider.close()


def test_budget_precheck_and_request_projection(settings: Settings, tmp_path: Path) -> None:
    haiku = estimate_subset()
    assert haiku["usd_ceiling_decimal"] == Decimal("3.00")
    check_cap(haiku, Decimal("3.00"))
    with pytest.raises(ValueError, match="projected ceiling"):
        check_cap(haiku, Decimal("2.99"))
    with pytest.raises(ValueError, match="between"):
        check_cap(haiku, Decimal("3.01"))
    path = tmp_path / "unused"
    with pytest.raises(ValueError, match="projected ceiling"):
        generate(
            settings,
            Generation("anthropic", 20, 3, Decimal("2.99"), Quota()),
            path,
            wait=False,
            say=print,
        )
    assert not path.exists()
    assert "1440 / 500 RPD" in format_estimate(estimate_subset("gemini"))


def test_attempt_budget_retains_ambiguous_dispatch_reservations(
    store: Store, settings: Settings
) -> None:
    run_id = prepare_run(store=store, task="budget", settings=settings)
    ledger = RequestLedger(store, run_id)
    request = ModelRequest(
        provider="anthropic",
        model=HAIKU,
        system="x" * 40_000,
        messages=(),
        tools=(),
        temperature=0,
        thinking="disabled",
        effort="low",
        max_output_tokens=1024,
    )
    while True:
        try:
            request_id = ledger.reserve(request, 100)
        except ReservationExhausted:
            break
        ledger.finish(request_id, "unreported")
    rows = ledger.results()
    assert rows
    assert sum(row["ceiling_usd"] for row in rows) <= Decimal("0.05")
    with pytest.raises(ReservationExhausted):
        ledger.reserve(request, 100)


def test_sampling_order_and_existing_prefix() -> None:
    ids = [str(value) for value in range(300)]
    assert sample_ids(ids) == sample_ids(list(reversed(ids)))
    assert sample_ids(ids) == random.Random(1).sample(sorted(ids), 20)
    pinned = load_pinned()
    assert len({row.instance_id for row in pinned}) == SUBSET_SIZE
    assert pinned[0].instance_id == "django__django-14017"
    assert pinned[9].instance_id == "django__django-16229"


def test_bootstrap_and_pending_report(tmp_path: Path) -> None:
    assert instance_bootstrap([0, 0.5, 0.5, 1]) == (0.125, 0.875)
    text = render(collect(tmp_path))
    assert text.count("| pending |") >= 2
    assert "$0.000000" not in text
    assert "0.0%" not in text


def test_summary_uses_measured_calls_and_cost() -> None:
    rows = [
        {
            "instance_id": "a" if index < 2 else "b",
            "seed": index % 2 + 1,
            "resolved": index == 0,
            "cost_usd": "0.01",
            "unreported_cost_ceiling_usd": "0",
            "list_price_equivalent_usd": None,
            "model_calls": index + 1,
            "finished_at": "2026-12-05T00:00:10+00:00",
        }
        for index in range(4)
    ]
    result = summarize(rows, [1, 2], ["a", "b"], started_at="2026-12-05T00:00:00+00:00")
    assert result["mean_pass_at_1"] == 0.25
    assert result["per_seed"]["1"]["pass_at_1"] == 0.5
    assert result["per_seed"]["2"]["pass_at_1"] == 0
    assert result["cost_per_solved_task_usd"] == "0.04"
    assert result["model_calls_mean"] == 2.5
    assert result["model_calls_p95"] == 4
    assert result["wall_seconds"] == 10
    rows[0]["resolved"] = False
    result = summarize(rows, [1, 2], ["a", "b"], started_at="2026-12-05T00:00:00+00:00")
    assert result["cost_per_solved_task_usd"] is None


def test_diff_collection_uses_trusted_git_metadata(tmp_path: Path) -> None:
    from conductor.swebench.generate import _git

    workspace = tmp_path / "work"
    workspace.mkdir()
    repo = tmp_path / "trusted.git"
    _git("init", "--bare", str(repo))
    options = (f"--git-dir={repo}", f"--work-tree={workspace}", "-c", "core.bare=false")
    original = workspace / "app.py"
    original.write_text("before\n")
    _git(*options, "add", "--all", cwd=workspace)
    _git(
        *options,
        "-c",
        "user.email=fixture@example.org",
        "-c",
        "user.name=Fixture",
        "commit",
        "-m",
        "Base",
        cwd=workspace,
    )
    base = _git(*options, "rev-parse", "HEAD").strip()
    original.write_text("after\n")
    fake_config = workspace / ".git"
    fake_config.write_text(f"gitdir: /nonexistent/{uuid4()}\n")
    result = _patch(workspace, repo, base)
    assert "-before\n+after\n" in result
