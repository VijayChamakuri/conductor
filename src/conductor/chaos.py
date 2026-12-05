"""Kill a fake-provider run at one commit boundary and resume it.

Process mode: the child is `python -m conductor run --direct`. The parent
sends SIGKILL after the child has reached the boundary and written a
sentinel. That is a real process death, not the in-process `CrashRequested`
the demo flag uses. `conductor resume --direct` then finishes the run.

Worker mode goes through the API. A victim worker claims the job and is
SIGKILLed at the boundary. Its lease runs out, the API's orchestrator
requeues the job, and a rescuer worker claims it and finishes the run. The
check is the same log verification plus the job row: one job, two attempts,
succeeded.

`--cover` walks the four boundaries in order so a short CI run hits each
one. A larger N without `--cover` samples them with `random.Random(seed)`.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from conductor import runqueue
from conductor.api_client import ApiClient, ApiError, run_spec
from conductor.config import Settings
from conductor.events import EventType
from conductor.replay import verify_log
from conductor.store import Store

POINTS = ("model", "model-responded", "tool", "observation")


def maybe_chaos(point: str, run_id: uuid.UUID) -> None:
    """Block until SIGKILL when this process was started as a chaos child."""

    wanted = os.environ.get("CONDUCTOR_CHAOS_AT", "").strip().lower()
    if wanted != point:
        return
    sentinel = os.environ.get("CONDUCTOR_CHAOS_SENTINEL", "")
    if sentinel:
        Path(sentinel).write_text(f"{run_id} {point}\n", encoding="utf-8")
        fd = os.open(sentinel, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    signal.pause()


class ChaosError(RuntimeError):
    pass


def boundaries(n: int, seed: int, *, cover: bool) -> list[str]:
    if n < 1:
        raise ChaosError("n must be >= 1")
    if cover:
        return [POINTS[index % len(POINTS)] for index in range(n)]
    rng = random.Random(seed)
    return [rng.choice(POINTS) for _ in range(n)]


def run_chaos(*, n: int, seed: int, cover: bool, database_url: str) -> list[str]:
    """Return one status line per run. Raise ChaosError if any run is wrong."""

    lines: list[str] = []
    store = Store(database_url)
    store.migrate()
    for index, point in enumerate(boundaries(n, seed, cover=cover)):
        run_id, killed = _kill_at(point)
        if killed not in {-signal.SIGKILL, 137}:
            # Popen.returncode is -SIGKILL. 137 is the shell convention.
            raise ChaosError(f"run {index} at {point} exited {killed}, expected SIGKILL")
        resumed = _run(["resume", run_id, "--direct"])
        if resumed.returncode != 0:
            detail = (resumed.stderr or resumed.stdout).strip()
            raise ChaosError(f"resume {run_id} after {point} failed: {detail}")
        events = store.load_events(uuid.UUID(run_id))
        problems = verify_log(events)
        if problems:
            raise ChaosError(f"replay {run_id} after {point}: " + "; ".join(problems))
        line = f"{index + 1}/{n} {run_id} {point} ok"
        print(line, flush=True)
        lines.append(line)
    print(f"chaos: ok {n}", flush=True)
    return lines


def _kill_at(point: str) -> tuple[str, int]:
    fd, name = tempfile.mkstemp(prefix="conductor-chaos-")
    os.close(fd)
    path = Path(name)
    try:
        proc = _spawn(
            [
                "run",
                "Create hello.txt",
                "--provider",
                "fake",
                "--model",
                "fake-model",
                "--sandbox",
                "local",
                "--direct",
            ],
            point=point,
            sentinel=str(path),
        )
        deadline = time.monotonic() + 20
        run_id = ""
        while time.monotonic() < deadline:
            if path.stat().st_size:
                run_id = path.read_text(encoding="utf-8").split()[0]
                break
            if proc.poll() is not None:
                raise ChaosError(f"child exited {proc.returncode} before {point}")
            time.sleep(0.05)
        if not run_id:
            proc.kill()
            proc.wait(timeout=5)
            raise ChaosError(f"timed out waiting for chaos point {point}")
        os.kill(proc.pid, signal.SIGKILL)
        code = proc.wait(timeout=5)
        return run_id, code
    finally:
        path.unlink(missing_ok=True)


def _env(*, point: str = "", sentinel: str = "") -> dict[str, str]:
    env = os.environ.copy()
    env.pop("CONDUCTOR_CHAOS_AT", None)
    env.pop("CONDUCTOR_CHAOS_SENTINEL", None)
    env["CONDUCTOR_PROVIDER"] = "fake"
    env["CONDUCTOR_MODEL"] = "fake-model"
    env["CONDUCTOR_SANDBOX"] = "local"
    if point:
        env["CONDUCTOR_CHAOS_AT"] = point
        env["CONDUCTOR_CHAOS_SENTINEL"] = sentinel
    return env


_RESUME_TIMEOUT_SECONDS = 60


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [sys.executable, "-m", "conductor", *args],
            env=_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=_RESUME_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        command = " ".join(args)
        raise ChaosError(f"{command} timed out after {_RESUME_TIMEOUT_SECONDS}s") from exc


def _spawn(
    args: list[str],
    *,
    point: str,
    sentinel: str,
    log: Path | None = None,
) -> subprocess.Popen[bytes]:
    out = log.open("ab") if log is not None else subprocess.DEVNULL
    try:
        return subprocess.Popen(
            [sys.executable, "-m", "conductor", *args],
            env=_env(point=point, sentinel=sentinel),
            stdout=out,
            stderr=subprocess.STDOUT if log is not None else subprocess.DEVNULL,
        )
    finally:
        if log is not None and not isinstance(out, int):
            out.close()


# Short so a run of N kills takes minutes, not N x 30s. The orchestrator
# requeues within one sweep interval of expiry.
WORKER_CHAOS_LEASE_SECONDS = 2.0
_WORKER_RUN_TIMEOUT_SECONDS = 60.0
_REPO_ROOT = Path(__file__).resolve().parents[2]


def run_worker_chaos(
    *,
    n: int,
    seed: int,
    cover: bool,
    database_url: str,
    api: str,
    results_dir: Path | None,
) -> list[str]:
    """SIGKILL a worker mid-run through the API path. Raise ChaosError on any wrong run.

    No other worker may be running against this database: the victim has to
    be the one that claims each job.
    """

    store = Store(database_url)
    store.migrate()
    _require_empty_queue(store)
    api_process = _ensure_api(api, database_url)
    client = ApiClient(api)
    lines: list[str] = []
    rows: list[dict[str, Any]] = []
    logs = Path(tempfile.mkdtemp(prefix="conductor-chaos-worker-"))
    try:
        for index, point in enumerate(boundaries(n, seed, cover=cover)):
            row = _kill_worker_at(client, store, index, point, logs)
            rows.append(row)
            line = f"{index + 1}/{n} {row['run_id']} {point} ok attempts={row['attempts']}"
            print(line, flush=True)
            lines.append(line)
    finally:
        client.close()
        if api_process is not None:
            api_process.terminate()
            try:
                api_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                api_process.kill()
    print(f"chaos worker: ok {n}", flush=True)
    if results_dir is not None:
        results_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        path = results_dir / f"chaos-worker-{stamp}.json"
        document = {
            "schema": "conductor.chaos_worker/v1",
            "created_at": datetime.now(UTC).isoformat(),
            "n": n,
            "seed": seed,
            "cover": cover,
            "lease_seconds": WORKER_CHAOS_LEASE_SECONDS,
            "ok": len(rows),
            "lost_steps": 0,
            "duplicated_steps": 0,
            "runs": rows,
        }
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        print(f"json: {path}", flush=True)
    return lines


def _require_empty_queue(store: Store) -> None:
    """The victim claims the oldest queued job, so that job has to be the one we submit."""

    with store._connection() as conn:
        row = conn.execute(
            "SELECT count(*) AS live FROM run_jobs WHERE state IN ('queued', 'running')"
        ).fetchone()
    live = int(row["live"]) if row else 0
    if live:
        raise ChaosError(
            f"{live} job(s) are already queued or running. Worker chaos needs an empty "
            "queue so the victim claims the run it submits. Let a worker finish them, "
            "or cancel each with `conductor cancel RUN_ID`."
        )


def _kill_worker_at(
    client: ApiClient,
    store: Store,
    index: int,
    point: str,
    logs: Path,
) -> dict[str, Any]:
    fd, name = tempfile.mkstemp(prefix="conductor-chaos-")
    os.close(fd)
    sentinel = Path(name)
    victim_id = f"chaos-victim-{index}"
    rescuer_id = f"chaos-rescuer-{index}"
    lease = str(WORKER_CHAOS_LEASE_SECONDS)
    victim = _spawn(
        ["worker", "--id", victim_id, "--lease-seconds", lease, "--poll-seconds", "0.1"],
        point=point,
        sentinel=str(sentinel),
        log=logs / f"{victim_id}.log",
    )
    rescuer: subprocess.Popen[bytes] | None = None
    run_id: uuid.UUID | None = None
    verified = False
    try:
        settings = Settings.from_env(_env())
        created = client.create_run(run_spec(settings, "Create hello.txt"))
        run_id = uuid.UUID(str(created["run_id"]))
        job_id = int(created["job"]["id"])
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not sentinel.stat().st_size:
            if victim.poll() is not None:
                raise ChaosError(f"victim worker exited {victim.returncode} before {point}")
            time.sleep(0.05)
        if not sentinel.stat().st_size:
            job = runqueue.get_job(store, job_id) or {}
            owner = job.get("lease_owner")
            if owner and not str(owner).startswith(victim_id):
                raise ChaosError(
                    f"{owner} claimed run {run_id}, not the victim. Stop other workers first."
                )
            raise ChaosError(f"timed out waiting for chaos point {point} on run {run_id}")
        noted = sentinel.read_text(encoding="utf-8").split()[0]
        if noted != str(run_id):
            raise ChaosError(f"victim stopped on run {noted}, expected {run_id}")
        os.kill(victim.pid, signal.SIGKILL)
        killed = victim.wait(timeout=5)
        if killed not in {-signal.SIGKILL, 137}:
            raise ChaosError(f"victim at {point} exited {killed}, expected SIGKILL")
        rescuer = _spawn(
            ["worker", "--id", rescuer_id, "--lease-seconds", lease, "--poll-seconds", "0.1"],
            point="",
            sentinel="",
            log=logs / f"{rescuer_id}.log",
        )
        detail = _wait_for_job(client, run_id, rescuer, logs / f"{rescuer_id}.log")
        rescuer.send_signal(signal.SIGTERM)
        code = rescuer.wait(timeout=15)
        if code != 0:
            raise ChaosError(f"rescuer exited {code} on SIGTERM, expected a clean 0")
        rescuer = None
        row = _verify_worker_run(store, run_id, point, detail)
        verified = True
        return row
    finally:
        sentinel.unlink(missing_ok=True)
        for proc in (victim, rescuer):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        if run_id is not None and not verified:
            # Leave nothing queued for the next worker to pick up.
            with contextlib.suppress(ApiError):
                client.cancel(run_id)


def _wait_for_job(
    client: ApiClient,
    run_id: uuid.UUID,
    rescuer: subprocess.Popen[bytes],
    log: Path,
) -> dict[str, Any]:
    deadline = time.monotonic() + _WORKER_RUN_TIMEOUT_SECONDS
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            detail = client.get_run(run_id)
        except ApiError as exc:
            raise ChaosError(f"GET /runs/{run_id} failed: {exc}") from exc
        job = detail.get("job") or {}
        if job.get("state") in {"succeeded", "failed", "canceled"}:
            return detail
        if rescuer.poll() is not None:
            raise ChaosError(f"rescuer exited {rescuer.returncode}: {_tail(log)}")
        time.sleep(0.1)
    job = detail.get("job") or {}
    raise ChaosError(
        f"run {run_id} did not finish within {_WORKER_RUN_TIMEOUT_SECONDS:g}s "
        f"(job {job.get('state')}, attempts {job.get('attempts')}): {_tail(log)}"
    )


def _verify_worker_run(
    store: Store,
    run_id: uuid.UUID,
    point: str,
    detail: dict[str, Any],
) -> dict[str, Any]:
    job = detail.get("job") or {}
    if job.get("state") != "succeeded":
        state, error = job.get("state"), job.get("last_error")
        raise ChaosError(f"run {run_id} after {point}: job {state} {error}")
    if job.get("attempts") != 2:
        raise ChaosError(f"run {run_id} after {point}: {job.get('attempts')} attempts, expected 2")
    jobs = runqueue.jobs_for_run(store, run_id)
    if len(jobs) != 1:
        raise ChaosError(f"run {run_id} has {len(jobs)} jobs, expected 1")
    events = store.load_events(run_id)
    problems = verify_log(events)
    if problems:
        raise ChaosError(f"replay {run_id} after {point}: " + "; ".join(problems))
    if detail["run"]["status"] != "completed":
        raise ChaosError(f"run {run_id} after {point} is {detail['run']['status']}")
    calls = sum(
        len(event.payload.get("tool_calls") or [])
        for event in events
        if event.type is EventType.MODEL_RESPONDED
    )
    called = sum(1 for event in events if event.type is EventType.TOOL_CALLED)
    observed = sum(1 for event in events if event.type is EventType.OBSERVATION)
    if not calls == called == observed:
        raise ChaosError(
            f"run {run_id} after {point}: {calls} tool calls, {called} ToolCalled, "
            f"{observed} observations"
        )
    return {
        "run_id": str(run_id),
        "point": point,
        "attempts": job["attempts"],
        "events": len(events),
        "tool_calls": calls,
        "observations": observed,
    }


def _ensure_api(api: str, database_url: str) -> subprocess.Popen[bytes] | None:
    """Use a running API, or start api/dist/server.js for the length of the chaos run."""

    probe = ApiClient(api, timeout=2)
    try:
        probe.health()
        return None
    except ApiError:
        pass
    finally:
        probe.close()
    server = _REPO_ROOT / "api" / "dist" / "server.js"
    if not server.is_file():
        raise ChaosError(
            f"no API at {api} and {server} is not built. Run: cd api && npm ci && npm run build"
        )
    parsed = urlparse(api)
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["PORT"] = str(parsed.port or 8787)
    env["HOST"] = parsed.hostname or "127.0.0.1"
    env.setdefault("CONDUCTOR_ORCHESTRATOR_INTERVAL_MS", "500")
    process = subprocess.Popen(
        ["node", str(server)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        probe = ApiClient(api, timeout=2)
        try:
            probe.health()
            print(f"chaos worker: started the API at {api}", flush=True)
            return process
        except ApiError:
            if process.poll() is not None:
                raise ChaosError(f"the API exited {process.returncode} on start") from None
            time.sleep(0.2)
        finally:
            probe.close()
    process.kill()
    raise ChaosError(f"the API at {api} did not become healthy")


def _tail(path: Path, lines: int = 15) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return " | ".join(text.splitlines()[-lines:])
