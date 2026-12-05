"""`conductor bench`: measurements that cost nothing, written as raw JSON.

Every file records the exact command, the git sha, and the machine: OS, CPU
model, core count, RAM, the Docker server version, and what Docker itself
was given (on a Mac that is the Docker Desktop VM, not the whole machine).
Numbers quoted in README or AGENTS.md come only from these files.

warm-start: the time `DockerExecutor.execute` takes for a no-op shell
command, cold (`docker run --rm`) and warm (a pooled container, one `docker
exec`). The command does nothing, so the round trip is an upper bound on the
time from the tool call to the command starting. Before each warm sample the
pool is allowed to refill, which is the steady state the pool is for.

load: N fake-provider runs through the API with W worker processes. Latency
is from the run row's creation to its RunCompleted event, both by the
database clock. Every run is checked for lost or duplicated steps.
"""

from __future__ import annotations

import json
import math
import os
import platform
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from conductor.api_client import ApiClient, run_spec
from conductor.config import Settings
from conductor.events import EventType
from conductor.replay import verify_log
from conductor.sandbox.docker_exec import DockerExecutor
from conductor.sandbox.images import ensure_sandbox_image
from conductor.sandbox.policy import SandboxPolicy
from conductor.store import Store
from conductor.tools.base import ToolContext


class BenchError(RuntimeError):
    pass


def _out(argv: list[str]) -> str:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def machine_info() -> dict[str, Any]:
    system = platform.system()
    cpu = ""
    ram = 0
    if system == "Darwin":
        cpu = _out(["sysctl", "-n", "machdep.cpu.brand_string"])
        ram = int(_out(["sysctl", "-n", "hw.memsize"]) or 0)
    elif system == "Linux":
        for line in Path("/proc/cpuinfo").read_text(errors="replace").splitlines():
            if line.lower().startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
        for line in Path("/proc/meminfo").read_text(errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                ram = int(line.split()[1]) * 1024
                break
    docker_ncpu, _, docker_mem = _out(
        ["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"]
    ).partition(" ")
    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu_model": cpu or platform.processor(),
        "cores": os.cpu_count(),
        "ram_bytes": ram,
        "docker_server": _out(
            ["docker", "version", "--format", "{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}"]
        ),
        "docker_ncpu": int(docker_ncpu) if docker_ncpu.isdigit() else None,
        "docker_mem_bytes": int(docker_mem) if docker_mem.isdigit() else None,
        "python": platform.python_version(),
    }


def git_sha() -> str:
    sha = _out(["git", "rev-parse", "HEAD"])
    dirty = _out(["git", "status", "--porcelain", "--untracked-files=no"])
    return f"{sha}{'-dirty' if dirty else ''}" if sha else "unknown"


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile, q in (0, 1]."""

    if not values:
        raise ValueError("no samples")
    ordered = sorted(values)
    return ordered[max(math.ceil(q * len(ordered)) - 1, 0)]


def _summary(samples: list[float]) -> dict[str, Any]:
    return {
        "n": len(samples),
        "p50_ms": round(percentile(samples, 0.5), 1),
        "p95_ms": round(percentile(samples, 0.95), 1),
        "min_ms": round(min(samples), 1),
        "max_ms": round(max(samples), 1),
        "samples_ms": [round(value, 1) for value in samples],
    }


def _write(document: dict[str, Any], output: Path) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return output


def _envelope(schema: str, command: list[str]) -> dict[str, Any]:
    return {
        "schema": schema,
        "created_at": datetime.now(UTC).isoformat(),
        "command": shlex.join(["conductor", *command]),
        "git_sha": git_sha(),
        "machine": machine_info(),
    }


def warm_start(
    *, n: int, runtime: str, output: Path | None, command: list[str], image: str
) -> dict[str, Any]:
    if n < 1:
        raise BenchError("n must be >= 1")
    ensure_sandbox_image(image)
    policy = SandboxPolicy(image=image, runtime=runtime)
    workspace = Path(tempfile.mkdtemp(prefix="conductor-bench-"))
    ctx = ToolContext(workspace=workspace, environ=os.environ)
    noop = {"command": "true", "timeout_seconds": 30}
    cold = DockerExecutor(policy, pool_size=0)
    warm = DockerExecutor(policy, pool_size=2)
    try:
        warm.prepare(workspace, os.environ)
        pool = warm.pools[image]
        for executor in (cold, warm):  # discarded: image and page cache warm-up
            for _ in range(2):
                pool.wait_full(60)
                _check(executor.execute("shell", noop, ctx))
        served_before = pool.served_warm
        cold_ms: list[float] = []
        warm_ms: list[float] = []
        for _ in range(n):
            cold_ms.append(_timed(cold, noop, ctx))
            if not pool.wait_full(60):
                raise BenchError("the warm pool did not refill within 60s")
            warm_ms.append(_timed(warm, noop, ctx))
        served_warm = pool.served_warm - served_before
        if served_warm != n:
            raise BenchError(f"only {served_warm} of {n} warm samples used a pooled container")
    finally:
        cold.close()
        warm.close()
    document = _envelope("conductor.bench.warm_start/v1", command)
    document.update(
        {
            "runtime": runtime,
            "image": image,
            "metric": (
                "DockerExecutor.execute round trip of a no-op shell command, in ms: an upper "
                "bound on time from tool call to command start"
            ),
            "cold": _summary(cold_ms),
            "warm": {**_summary(warm_ms), "served_from_pool": served_warm},
            "p50_speedup": round(percentile(cold_ms, 0.5) / percentile(warm_ms, 0.5), 2),
        }
    )
    if output is not None:
        document["json_path"] = str(_write(document, output))
    return document


def _timed(executor: DockerExecutor, arguments: dict[str, Any], ctx: ToolContext) -> float:
    started = time.perf_counter()
    result = executor.execute("shell", arguments, ctx)
    elapsed = (time.perf_counter() - started) * 1000
    _check(result)
    return elapsed


def _check(result: Any) -> None:
    if result.is_error:
        raise BenchError(f"no-op tool call failed: {result.output}")


def load(
    *,
    runs: int,
    workers: int,
    database_url: str,
    api: str,
    output: Path | None,
    command: list[str],
    timeout: float = 600.0,
) -> dict[str, Any]:
    from conductor.chaos import _ensure_api, _require_empty_queue

    if runs < 1 or workers < 1:
        raise BenchError("runs and workers must be >= 1")
    store = Store(database_url)
    store.migrate()
    _require_empty_queue(store)
    api_process = _ensure_api(api, database_url)
    client = ApiClient(api)
    logs = Path(tempfile.mkdtemp(prefix="conductor-bench-load-"))
    procs: list[subprocess.Popen[bytes]] = []
    tag = uuid.uuid4().hex[:8]
    try:
        env = {
            **os.environ,
            "CONDUCTOR_PROVIDER": "fake",
            "CONDUCTOR_MODEL": "fake-model",
            "CONDUCTOR_SANDBOX": "local",
        }
        for index in range(workers):
            with (logs / f"w{index}.log").open("wb") as log:
                procs.append(
                    subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "conductor",
                            "worker",
                            "--id",
                            f"bench-{tag}-{index}",
                            "--poll-seconds",
                            "0.05",
                        ],
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                )
        settings = Settings.from_env(
            {"CONDUCTOR_PROVIDER": "fake", "CONDUCTOR_MODEL": "fake-model"}
        )
        run_ids = [
            str(
                client.create_run(run_spec(settings, f"Create hello.txt (bench {tag} #{i})"))[
                    "run_id"
                ]
            )
            for i in range(runs)
        ]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _live_jobs(store, run_ids) == 0:
                break
            time.sleep(0.2)
        else:
            raise BenchError(f"runs did not finish within {timeout:g}s")
        rows = [_verify_run(store, run_id) for run_id in run_ids]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
        for proc in procs:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
        client.close()
        if api_process is not None:
            api_process.terminate()
            api_process.wait(timeout=10)
    completed = [row for row in rows if row["status"] == "completed"]
    problems = [problem for row in rows for problem in row["problems"]]
    if problems:
        raise BenchError("lost or duplicated steps: " + "; ".join(problems[:5]))
    latencies = [row["latency_ms"] for row in completed]
    window = (
        max(row["completed_at"] for row in completed) - min(row["created_at"] for row in rows)
    ).total_seconds()
    document = _envelope("conductor.bench.load/v1", command)
    document.update(
        {
            "runs": runs,
            "workers": workers,
            "worker_concurrency": 1,
            "provider": "fake",
            "sandbox": "local",
            "completed": len(completed),
            "failed": runs - len(completed),
            "lost_steps": 0,
            "duplicated_steps": 0,
            "wall_seconds": round(window, 3),
            "throughput_runs_per_s": round(len(completed) / window, 2) if window > 0 else None,
            "latency": _summary(latencies) if latencies else None,
            "metric": "run latency: runs.created_at to the RunCompleted event, database clock",
        }
    )
    if output is not None:
        document["json_path"] = str(_write(document, output))
    return document


def _live_jobs(store: Store, run_ids: list[str]) -> int:
    with store._connection() as conn:
        row = conn.execute(
            "SELECT count(*) AS live FROM run_jobs "
            "WHERE run_id = ANY(%s::uuid[]) AND state IN ('queued', 'running')",
            (run_ids,),
        ).fetchone()
    return int(row["live"]) if row else 0


def _verify_run(store: Store, run_id: str) -> dict[str, Any]:
    with store._connection() as conn:
        header = conn.execute(
            "SELECT status, created_at FROM runs WHERE id = %s", (run_id,)
        ).fetchone()
        jobs = conn.execute(
            "SELECT state, attempts FROM run_jobs WHERE run_id = %s", (run_id,)
        ).fetchall()
    events = store.load_events(uuid.UUID(run_id))
    problems = [f"{run_id}: {problem}" for problem in verify_log(events)]
    calls = sum(
        len(event.payload.get("tool_calls") or [])
        for event in events
        if event.type is EventType.MODEL_RESPONDED
    )
    called = sum(1 for event in events if event.type is EventType.TOOL_CALLED)
    observed = sum(1 for event in events if event.type is EventType.OBSERVATION)
    if not calls == called == observed:
        problems.append(f"{run_id}: {calls} calls, {called} ToolCalled, {observed} observations")
    if [(job["state"], job["attempts"]) for job in jobs] != [("succeeded", 1)]:
        problems.append(f"{run_id}: jobs {[dict(job) for job in jobs]}")
    finished = next((e for e in events if e.type is EventType.RUN_COMPLETED), None)
    status = str(header["status"]) if header else "missing"
    created = header["created_at"] if header else None
    completed_at = finished.created_at if finished else None
    latency = (completed_at - created).total_seconds() * 1000 if completed_at and created else None
    return {
        "run_id": run_id,
        "status": status,
        "created_at": created,
        "completed_at": completed_at,
        "latency_ms": latency,
        "problems": problems,
    }
