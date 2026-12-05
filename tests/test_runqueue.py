"""The run queue's worker-side SQL: claim, heartbeat, finish, release.

Requeueing an expired lease belongs to the orchestrator (api/), whose tests
cover it against this table. `requeue_expired` here mirrors its outcome.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest

from conductor import runqueue
from conductor.loop import prepare_run
from conductor.store import Store
from tests.support import expire_lease, requeue_expired


def _queued(store: Store, settings, max_attempts: int = 3) -> int:  # type: ignore[no-untyped-def]
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    return runqueue.enqueue_run(store, run_id, max_attempts=max_attempts)


def test_two_workers_never_claim_the_same_job(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    jobs = {_queued(store, settings) for _ in range(12)}
    workers = 8
    barrier = Barrier(workers)

    def drain(index: int) -> list[int]:
        # One Store per thread is what a worker process has; the store's
        # connections are per thread either way.
        mine = Store(store.database_url)
        barrier.wait()
        claimed: list[int] = []
        while True:
            claim = runqueue.claim(mine, f"w{index}", 30)
            if claim is None:
                return claimed
            claimed.append(claim.job_id)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(drain, range(workers)))
    every = [job for claimed in results for job in claimed]
    assert sorted(every) == sorted(jobs)
    assert len(every) == len(set(every))


def test_claim_sets_the_lease_and_counts_the_attempt(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    job_id = _queued(store, settings)
    claim = runqueue.claim(store, "w1#0", 30)
    assert claim is not None
    assert (claim.job_id, claim.attempts, claim.max_attempts) == (job_id, 1, 3)
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert row["state"] == "running"
    assert row["lease_owner"] == "w1#0"
    assert runqueue.claim(store, "w2#0", 30) is None


def test_only_the_owner_renews_or_finishes(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    job_id = _queued(store, settings)
    assert runqueue.claim(store, "w1#0", 30) is not None
    assert not runqueue.heartbeat(store, job_id, "w2#0", 30)
    assert not runqueue.succeed(store, job_id, "w2#0")
    assert runqueue.heartbeat(store, job_id, "w1#0", 30)
    assert runqueue.succeed(store, job_id, "w1#0")
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert (row["state"], row["lease_owner"], row["lease_expires_at"]) == ("succeeded", None, None)
    assert not runqueue.heartbeat(store, job_id, "w1#0", 30)


def test_an_expired_lease_is_requeued_and_its_owner_locked_out(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    job_id = _queued(store, settings)
    assert runqueue.claim(store, "w1#0", 30) is not None
    expire_lease(store.database_url, job_id)
    # A claim never takes a running row, expired or not. Only the orchestrator requeues.
    assert runqueue.claim(store, "w2#0", 30) is None
    assert requeue_expired(store.database_url) == [(job_id, "queued")]
    assert not runqueue.heartbeat(store, job_id, "w1#0", 30)
    again = runqueue.claim(store, "w2#0", 30)
    assert again is not None
    assert (again.job_id, again.attempts) == (job_id, 2)
    assert not runqueue.succeed(store, job_id, "w1#0")
    assert runqueue.succeed(store, job_id, "w2#0")


def test_max_attempts_leads_to_failed(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    job_id = _queued(store, settings, max_attempts=2)
    for attempt in (1, 2):
        claim = runqueue.claim(store, f"w{attempt}#0", 30)
        assert claim is not None
        assert claim.attempts == attempt
        expire_lease(store.database_url, job_id)
        requeue_expired(store.database_url)
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert (row["state"], row["attempts"]) == ("failed", 2)
    assert "lease expired" in str(row["last_error"])
    assert runqueue.claim(store, "w3#0", 30) is None


def test_a_worker_error_retries_then_fails(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    job_id = _queued(store, settings, max_attempts=2)
    assert runqueue.claim(store, "w1#0", 30) is not None
    assert runqueue.retry_or_fail(store, job_id, "w1#0", "boom") == "queued"
    assert runqueue.claim(store, "w1#0", 30) is not None
    assert runqueue.retry_or_fail(store, job_id, "w1#0", "boom again") == "failed"
    assert runqueue.retry_or_fail(store, job_id, "w1#0", "late") is None


def test_release_refunds_the_attempt(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    job_id = _queued(store, settings, max_attempts=1)
    assert runqueue.claim(store, "w1#0", 30) is not None
    assert runqueue.release(store, job_id, "w1#0")
    row = runqueue.get_job(store, job_id)
    assert row is not None
    assert (row["state"], row["attempts"]) == ("queued", 0)
    assert runqueue.claim(store, "w2#0", 30) is not None


def test_the_table_refuses_a_second_live_job_and_attempts_over_max(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    job_id = runqueue.enqueue_run(store, run_id, max_attempts=1)
    with pytest.raises(psycopg.errors.UniqueViolation):
        runqueue.enqueue_run(store, run_id)
    with pytest.raises(psycopg.errors.CheckViolation), store._connection() as conn:
        conn.execute("UPDATE run_jobs SET attempts = 2 WHERE id = %s", (job_id,))
    with pytest.raises(psycopg.errors.CheckViolation), store._connection() as conn:
        conn.execute("UPDATE run_jobs SET state = 'running' WHERE id = %s", (job_id,))
