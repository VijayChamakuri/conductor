"""`conductor worker`: claim run jobs from Postgres and drive them.

Each slot (`--concurrency N` gives N threads) loops: claim one job with SKIP
LOCKED, drive the run under its advisory lock, record the outcome, claim
again. A heartbeat thread renews the lease every third of its length. If a
renewal finds the job is no longer ours (the orchestrator requeued it after
a stall, or the API canceled it) the loop is told to stop at the next step.

A killed worker renews nothing. Its lease runs out, the orchestrator requeues
the job, and another worker folds the log and continues. Committed tool
observations are found by idempotency key and are not run again; a model
response that reached the cache is not paid for again. That is the same
resume path `conductor resume` has always used.

SIGTERM or SIGINT stops claiming. A run in progress stops at its next step
boundary and the job is released (state `queued`, attempt refunded). A
second signal exits immediately; the lease then expires like a kill.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from dataclasses import dataclass
from types import FrameType

from conductor import runqueue
from conductor.config import Settings
from conductor.loop import LoopHooks
from conductor.models.base import ModelProvider
from conductor.models.quota import DailyQuotaExceeded
from conductor.otel import job_parent
from conductor.session import RunNotStarted, drive_run
from conductor.store import RunNotFound, Store
from conductor.tools.executor import ToolExecutor

DEFAULT_LEASE_SECONDS = 30.0


@dataclass(frozen=True)
class WorkerOptions:
    worker_id: str
    concurrency: int = 1
    lease_seconds: float = DEFAULT_LEASE_SECONDS
    heartbeat_seconds: float | None = None
    poll_seconds: float = 0.5

    @property
    def heartbeat_every(self) -> float:
        # Renew well before expiry: a third of the lease leaves two missed
        # renewals of slack before the orchestrator can requeue the job.
        if self.heartbeat_seconds is not None:
            return self.heartbeat_seconds
        return max(self.lease_seconds / 3, 0.1)


class Worker:
    def __init__(
        self,
        store: Store,
        settings: Settings,
        options: WorkerOptions,
        *,
        stop: threading.Event | None = None,
        log: bool = True,
        executor: ToolExecutor | None = None,
    ) -> None:
        if options.concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if options.heartbeat_every >= options.lease_seconds:
            raise ValueError("heartbeat interval must be shorter than the lease")
        self.store = store
        self.settings = settings
        self.options = options
        self.stop = stop or threading.Event()
        self._log_enabled = log
        # Test seam. Production builds the run's own executor per job.
        self._executor = executor
        self.finished: list[tuple[int, str]] = []
        self._finished_lock = threading.Lock()

    def run(self) -> None:
        """Run every slot until `stop` is set and the in-flight jobs are handed off."""

        self._say(
            f"worker {self.options.worker_id}: {self.options.concurrency} slot(s), "
            f"lease {self.options.lease_seconds:g}s"
        )
        threads = [
            threading.Thread(
                target=self._slot,
                args=(f"{self.options.worker_id}#{index}",),
                name=f"conductor-worker-{index}",
                daemon=True,
            )
            for index in range(self.options.concurrency)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=0.2)
        self._say(f"worker {self.options.worker_id}: stopped")

    def _slot(self, owner: str) -> None:
        while not self.stop.is_set():
            try:
                job = runqueue.claim(self.store, owner, self.options.lease_seconds)
            except Exception as exc:
                self._say(f"{owner}: claim failed: {type(exc).__name__}")
                self.stop.wait(self.options.poll_seconds)
                continue
            if job is None:
                self.stop.wait(self.options.poll_seconds)
                continue
            self._handle(owner, job)

    def _handle(
        self, owner: str, job: runqueue.Claim, *, provider: ModelProvider | None = None
    ) -> None:
        self._say(
            f"{owner}: claimed job {job.job_id} run {job.run_id} "
            f"attempt {job.attempts}/{job.max_attempts}"
        )
        lost = threading.Event()
        done = threading.Event()
        beat = threading.Thread(
            target=self._heartbeat,
            args=(owner, job.job_id, lost, done),
            name=f"conductor-heartbeat-{job.job_id}",
            daemon=True,
        )
        beat.start()
        hooks = LoopHooks(should_stop=lambda: self.stop.is_set() or lost.is_set())
        try:
            with job_parent(job.traceparent):
                state = drive_run(
                    self.store,
                    job.run_id,
                    self.settings,
                    hooks=hooks,
                    executor=self._executor,
                    provider=provider,
                )
        except DailyQuotaExceeded as exc:
            done.set()
            paused = runqueue.defer(self.store, job.job_id, owner, exc.resume_at)
            if paused:
                self._say(f"job {job.job_id}: quota reset at {exc.resume_at.isoformat()}")
            self._record(job.job_id, "deferred" if paused else "lost")
            return
        except (RunNotFound, RunNotStarted) as exc:
            # No other worker can do better with a run that is missing or has
            # no RunStarted. Retrying would only burn the attempts.
            done.set()
            error = f"{type(exc).__name__}: {exc}"[:2000]
            failed = runqueue.fail(self.store, job.job_id, owner, error)
            outcome = "failed" if failed else None
            self._say(
                f"{owner}: job {job.job_id} cannot run ({type(exc).__name__}); "
                f"now {outcome or 'not ours'}"
            )
            self._record(job.job_id, outcome or "lost")
            return
        except Exception as exc:
            done.set()
            error = f"{type(exc).__name__}: {exc}"[:2000]
            outcome = runqueue.retry_or_fail(self.store, job.job_id, owner, error)
            self._say(
                f"{owner}: job {job.job_id} raised ({type(exc).__name__}); "
                f"now {outcome or 'not ours'}"
            )
            self._record(job.job_id, outcome or "lost")
            return
        finally:
            done.set()
            beat.join()
        if state.status == "completed":
            ok = runqueue.succeed(self.store, job.job_id, owner)
            outcome = "succeeded"
        elif state.status in {"failed", "budget_exceeded"}:
            reason = state.error or state.budget_reason or state.status
            ok = runqueue.fail(self.store, job.job_id, owner, f"run {state.status}: {reason}")
            outcome = "failed"
        elif lost.is_set():
            ok = False
            outcome = "lost"
        else:
            ok = runqueue.release(self.store, job.job_id, owner)
            outcome = "released"
        if not ok:
            outcome = "lost"
        self._say(f"{owner}: job {job.job_id} {outcome} (run {state.status})")
        self._record(job.job_id, outcome)

    def run_eval_job(self, job: runqueue.Claim, provider: ModelProvider) -> None:
        """Drive an already claimed, scoped benchmark job with its metered model."""
        self._handle(self.options.worker_id, job, provider=provider)

    def _heartbeat(
        self,
        owner: str,
        job_id: int,
        lost: threading.Event,
        done: threading.Event,
    ) -> None:
        while not done.wait(self.options.heartbeat_every):
            try:
                kept = runqueue.heartbeat(self.store, job_id, owner, self.options.lease_seconds)
            except Exception as exc:
                # A dropped connection is retried on the next beat. If beats
                # keep failing the lease runs out and another worker resumes.
                self._say(f"{owner}: heartbeat for job {job_id} failed: {type(exc).__name__}")
                continue
            if not kept:
                self._say(f"{owner}: lost the lease on job {job_id}")
                lost.set()
                return

    def _record(self, job_id: int, outcome: str) -> None:
        with self._finished_lock:
            self.finished.append((job_id, outcome))

    def _say(self, message: str) -> None:
        if self._log_enabled:
            print(message, flush=True)


def install_signal_handlers(stop: threading.Event) -> None:
    """First SIGTERM or SIGINT drains. The second exits now."""

    def handler(signum: int, _frame: FrameType | None) -> None:
        if stop.is_set():
            print("second signal: exiting without releasing", file=sys.stderr, flush=True)
            os._exit(128 + signum)
        print(
            f"{signal.Signals(signum).name}: finishing the current step, then releasing",
            flush=True,
        )
        stop.set()

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def lease_from_env(environ: dict[str, str] | None = None) -> float:
    env = os.environ if environ is None else environ
    raw = env.get("CONDUCTOR_WORKER_LEASE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_LEASE_SECONDS
    value = float(raw)
    if value <= 0:
        raise ValueError("CONDUCTOR_WORKER_LEASE_SECONDS must be > 0")
    return value
