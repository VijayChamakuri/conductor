"""Run the eval set.

Each attempt gets its own cache salt, `task id` plus the attempt index.
A rerun of the same attempt is a cache hit and bills nothing. The report
still counts the original model tokens and cost stored with that cached
response, so a replay does not look like a free model. A second attempt is
a different request, so it is an independent sample and pass@k is not one
cached answer counted k times. See ADR 0007.

The whole-eval dollar cap is checked against billed spend, before an
attempt starts. With concurrency greater than 1, attempts already in flight
are allowed to finish, so the cap can be exceeded by those in-flight runs.
The default concurrency is 1, which makes the cap exact.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from conductor.config import Settings
from conductor.eval.check import check_task
from conductor.eval.passk import pass_at_k
from conductor.eval.report import format_usd, render_markdown
from conductor.eval.tasks import Task
from conductor.events import Event, EventType
from conductor.fold import fold
from conductor.loop import continue_run, prepare_run
from conductor.models.base import ModelProvider
from conductor.pricing import estimate_cost_usd
from conductor.sandbox.factory import build_executor
from conductor.sandbox.fixture import DockerFixture
from conductor.store import Store

ProviderFactory = Callable[[Task, int, Settings], ModelProvider]
_READ_ATTEMPTS = 3


class EvalDatabaseError(Exception):
    """Postgres dropped a connection while an eval attempt was in flight."""


@dataclass
class AttemptRecord:
    task_id: str
    index: int
    run_id: str | None
    passed: bool
    status: str
    detail: str
    billed_cost_usd: Decimal
    billed_input_tokens: int
    billed_output_tokens: int
    model_cost_usd: Decimal
    model_input_tokens: int
    model_output_tokens: int
    cached_calls: int
    fresh_calls: int
    wall_seconds: float
    fixture_url: str | None = None
    probe_output: str = ""
    observations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def cached(self) -> bool:
        return self.cached_calls > 0 and self.fresh_calls == 0


def run_eval(
    *,
    tasks: list[Task],
    settings: Settings,
    store: Store,
    provider_factory: ProviderFactory,
    k: int,
    concurrency: int,
    eval_max_dollars: Decimal,
    results_dir: Path,
    rerun_failures: int = 0,
) -> dict[str, Any]:
    if k < 1:
        raise ValueError("k must be >= 1")
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    results_dir.mkdir(parents=True, exist_ok=True)
    started = datetime.now(UTC)
    jobs = [(task, attempt) for task in tasks for attempt in range(k)]
    records: list[AttemptRecord] = []
    spent = Decimal("0")
    stopped: str | None = None
    lock = threading.Lock()

    def _one(job: tuple[Task, int]) -> AttemptRecord | None:
        nonlocal spent, stopped
        task, attempt = job
        with lock:
            if stopped is not None or spent >= eval_max_dollars:
                stopped = stopped or "eval_max_dollars"
                return None
        record = _attempt(task, attempt, settings, store, provider_factory)
        with lock:
            spent += record.billed_cost_usd
            if spent >= eval_max_dollars:
                stopped = "eval_max_dollars"
        return record

    if concurrency == 1:
        for job in jobs:
            record = _one(job)
            if record is None:
                break
            records.append(record)
            if stopped == "eval_max_dollars" and spent >= eval_max_dollars:
                # The attempt that crossed the cap is kept. Later ones are not started.
                # `_one` sets stopped after the attempt, and the next loop checks it.
                continue
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            for record in pool.map(_one, jobs):
                if record is not None:
                    records.append(record)

    if rerun_failures > 0 and stopped is None:
        # A second attempt with a different cache salt. If it passes and the
        # first failed, the task is flaky and the summary says so.
        by_id = {task.id: task for task in tasks}
        for record in list(records):
            if record.passed or record.run_id is None:
                continue
            task = by_id.get(record.task_id)
            if task is None:
                continue
            for _extra in range(rerun_failures):
                records.append(
                    _attempt(task, record.index, settings, store, provider_factory, rerun=True)
                )

    payload = _assemble(
        tasks=tasks,
        records=records,
        settings=settings,
        k=k,
        eval_max_dollars=eval_max_dollars,
        started=started,
        stopped=stopped,
    )
    stamp = started.strftime("%Y%m%dT%H%M%SZ")
    json_path = results_dir / f"eval-{stamp}.json"
    md_path = results_dir / f"eval-{stamp}.md"
    runs_dir = _write_raw_runs(results_dir, stamp, payload)
    payload["json_path"] = str(json_path)
    payload["markdown_path"] = str(md_path)
    payload["runs_dir"] = str(runs_dir)
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    return payload


def _write_raw_runs(results_dir: Path, stamp: str, payload: dict[str, Any]) -> Path:
    """One JSON file per attempt, named by run id.

    The summary file is the table. These files are the raw record a later
    worker can store on the job row without reshaping it.
    """

    runs_dir = results_dir / stamp
    runs_dir.mkdir(parents=True, exist_ok=True)
    for task in payload.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            run_id = attempt.get("run_id") or f"{task.get('id')}-{attempt.get('index')}"
            body = {
                "schema": "conductor.eval.run/v1",
                "task_id": task.get("id"),
                "run_id": attempt.get("run_id"),
                "attempt": attempt,
            }
            (runs_dir / f"{run_id}.json").write_text(
                json.dumps(body, indent=2) + "\n",
                encoding="utf-8",
            )
    return runs_dir


def _attempt(
    task: Task,
    attempt: int,
    settings: Settings,
    store: Store,
    provider_factory: ProviderFactory,
    *,
    rerun: bool = False,
) -> AttemptRecord:
    salt = f"{task.id}:{attempt}:rerun" if rerun else f"{task.id}:{attempt}"
    salted = replace(
        settings,
        cache_salt=salt,
        max_steps=task.max_steps,
        sandbox=settings.sandbox,
    )
    server: _FixtureServer | None = None
    docker_fixture: DockerFixture | None = None
    prompt = task.prompt
    fixture_url: str | None = None
    run_id: UUID | None = None
    try:
        if task.fixture_server is not None and salted.sandbox == "docker":
            # Internal network. Tool containers join it and open
            # http://fixture:8080. No iptables and no NET_ADMIN.
            docker_fixture = DockerFixture(task.fixture_server, image=salted.sandbox_image)
            try:
                fixture_url = docker_fixture.start()
            except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
                return _empty_attempt(
                    task,
                    attempt,
                    detail=f"fixture unreachable: {exc}",
                    probe_output=docker_fixture.probe_output or str(exc),
                )
            salted = replace(salted, sandbox_network=docker_fixture.network)
        elif task.fixture_server is not None:
            server = _FixtureServer(task.fixture_server)
            server.start()
            fixture_url = server.local_url
        if fixture_url is not None:
            prompt = prompt.replace("{{FIXTURE_URL}}", fixture_url)
        started = datetime.now(UTC)
        run_id = prepare_run(store=store, task=prompt, settings=salted)
        workspace = salted.workspace_root / str(run_id)
        _copy_fixtures(task, workspace)
        if fixture_url is not None:
            (workspace / "fixture_url.txt").write_text(fixture_url + "\n", encoding="utf-8")
        provider = provider_factory(task, attempt, salted)
        executor = build_executor(salted)
        try:
            state = continue_run(
                run_id,
                store=store,
                provider=provider,
                executor=executor,
            )
        finally:
            closer = getattr(executor, "close", None)
            if callable(closer):
                closer()
            provider_closer = getattr(provider, "close", None)
            if callable(provider_closer):
                provider_closer()
        wall = (datetime.now(UTC) - started).total_seconds()
        events = _load_events(store, run_id)
        state = fold(events)
        passed = False
        detail = state.status
        if state.status == "completed":
            passed, detail = check_task(task.checker, workspace, state.final_answer)
        elif state.budget_reason:
            detail = state.budget_reason
        elif state.error:
            detail = state.error
        if not passed:
            detail = _with_tool_errors(detail, events)
        usage = _usage(events, provider=salted.provider, model=salted.model)
        return AttemptRecord(
            task_id=task.id,
            index=attempt,
            run_id=str(run_id),
            passed=passed,
            status=state.status,
            detail=detail,
            wall_seconds=wall,
            fixture_url=fixture_url,
            probe_output=docker_fixture.probe_output if docker_fixture is not None else "",
            observations=_observations(events),
            **usage,
        )
    except psycopg.OperationalError as exc:
        raise _database_error(task.id, attempt, run_id, exc) from exc
    finally:
        if server is not None:
            server.stop()
        if docker_fixture is not None:
            docker_fixture.stop()


def _load_events(store: Store, run_id: UUID) -> list[Event]:
    """Read the log, retrying a dropped connection.

    The store already retries a single statement. This is the eval runner's
    own bound: the read after the attempt, which is idempotent.
    """

    last: psycopg.OperationalError | None = None
    for attempt in range(_READ_ATTEMPTS):
        try:
            return store.load_events(run_id)
        except psycopg.OperationalError as exc:
            last = exc
            if attempt + 1 == _READ_ATTEMPTS:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise EvalDatabaseError(f"could not read events for {run_id}") from last


def _database_error(
    task_id: str,
    attempt: int,
    run_id: UUID | None,
    exc: BaseException,
) -> EvalDatabaseError:
    where = f"run {run_id}" if run_id is not None else "before a run id was recorded"
    return EvalDatabaseError(
        f"Postgres closed the connection during eval task {task_id} "
        f"attempt {attempt} ({where}): {exc}"
    )


def _copy_fixtures(task: Task, workspace: Path) -> None:
    for name in task.fixture_files:
        source = task.fixture_path(name)
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _assemble(
    *,
    tasks: list[Task],
    records: list[AttemptRecord],
    settings: Settings,
    k: int,
    eval_max_dollars: Decimal,
    started: datetime,
    stopped: str | None,
) -> dict[str, Any]:
    by_task: dict[str, list[AttemptRecord]] = {task.id: [] for task in tasks}
    for record in records:
        by_task.setdefault(record.task_id, []).append(record)
    task_rows: list[dict[str, Any]] = []
    pass1_values: list[float] = []
    passk_values: list[float] = []
    solved = 0
    total_billed = Decimal("0")
    total_model = Decimal("0")
    total_billed_tokens = 0
    total_model_tokens = 0
    total_cached = 0
    flaky: list[str] = []
    for task in tasks:
        attempts = by_task.get(task.id, [])
        if not attempts:
            continue
        successes = sum(1 for item in attempts if item.passed)
        n = len(attempts)
        billed = sum((item.billed_cost_usd for item in attempts), start=Decimal("0"))
        model_cost = sum((item.model_cost_usd for item in attempts), start=Decimal("0"))
        billed_tokens = sum(
            item.billed_input_tokens + item.billed_output_tokens for item in attempts
        )
        model_tokens = sum(item.model_input_tokens + item.model_output_tokens for item in attempts)
        cached_attempts = sum(1 for item in attempts if item.cached)
        wall = sum(item.wall_seconds for item in attempts)
        p1 = pass_at_k(n, successes, 1) if n >= 1 else None
        pk = pass_at_k(n, successes, k) if n >= k else None
        is_flaky = n > 1 and 0 < successes < n
        if successes:
            solved += 1
        if is_flaky:
            flaky.append(task.id)
        if p1 is not None:
            pass1_values.append(p1)
        if pk is not None:
            passk_values.append(pk)
        total_billed += billed
        total_model += model_cost
        total_billed_tokens += billed_tokens
        total_model_tokens += model_tokens
        total_cached += cached_attempts
        task_rows.append(
            {
                "id": task.id,
                "successes": successes,
                "attempts_recorded": n,
                "pass_at_1": p1,
                "pass_at_k": pk,
                "flaky": is_flaky,
                "cost_usd": format_usd(model_cost),
                "billed_cost_usd": format_usd(billed),
                "model_cost_usd": format_usd(model_cost),
                "tokens": model_tokens,
                "billed_tokens": billed_tokens,
                "model_tokens": model_tokens,
                "cached_attempts": cached_attempts,
                "wall_seconds": wall,
                "attempts": [
                    {
                        "index": item.index,
                        "run_id": item.run_id,
                        "passed": item.passed,
                        "status": item.status,
                        "detail": item.detail,
                        "cached": item.cached,
                        "cached_calls": item.cached_calls,
                        "fresh_calls": item.fresh_calls,
                        "cost_usd": format_usd(item.model_cost_usd),
                        "billed_cost_usd": format_usd(item.billed_cost_usd),
                        "model_cost_usd": format_usd(item.model_cost_usd),
                        "input_tokens": item.model_input_tokens,
                        "output_tokens": item.model_output_tokens,
                        "billed_input_tokens": item.billed_input_tokens,
                        "billed_output_tokens": item.billed_output_tokens,
                        "model_input_tokens": item.model_input_tokens,
                        "model_output_tokens": item.model_output_tokens,
                        "wall_seconds": item.wall_seconds,
                        "fixture_url": item.fixture_url,
                        "probe_output": item.probe_output,
                        "observations": item.observations,
                    }
                    for item in attempts
                ],
            }
        )
    cost_per_solved = format_usd(total_model / Decimal(solved)) if solved else None
    return {
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "stopped_reason": stopped,
        "provider": settings.provider,
        "model": settings.model,
        "sandbox": settings.sandbox,
        "k": k,
        "eval_max_dollars": str(eval_max_dollars),
        "tasks": task_rows,
        "summary": {
            "tasks": len(task_rows),
            "solved": solved,
            "pass_at_1_mean": _mean(pass1_values),
            "pass_at_k_mean": _mean(passk_values),
            "total_cost_usd": format_usd(total_model),
            "total_billed_cost_usd": format_usd(total_billed),
            "total_model_cost_usd": format_usd(total_model),
            "cost_per_solved_usd": cost_per_solved,
            "total_tokens": total_model_tokens,
            "total_billed_tokens": total_billed_tokens,
            "total_model_tokens": total_model_tokens,
            "cached_attempts": total_cached,
            "attempts": sum(row["attempts_recorded"] for row in task_rows),
            "flaky": flaky,
        },
    }


def _empty_attempt(
    task: Task,
    attempt: int,
    *,
    detail: str,
    probe_output: str = "",
) -> AttemptRecord:
    zero = Decimal("0")
    return AttemptRecord(
        task_id=task.id,
        index=attempt,
        run_id=None,
        passed=False,
        status="failed",
        detail=detail,
        billed_cost_usd=zero,
        billed_input_tokens=0,
        billed_output_tokens=0,
        model_cost_usd=zero,
        model_input_tokens=0,
        model_output_tokens=0,
        cached_calls=0,
        fresh_calls=0,
        wall_seconds=0.0,
        probe_output=probe_output,
    )


def _observations(events: list[Event]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for event in events:
        if event.type != EventType.OBSERVATION:
            continue
        payload = event.payload
        arguments = payload.get("arguments")
        rows.append(
            {
                "name": payload.get("name"),
                "arguments": arguments if isinstance(arguments, dict) else {},
                "output": str(payload.get("output") or ""),
                "is_error": bool(payload.get("is_error")),
            }
        )
    return rows


def _with_tool_errors(detail: str, events: list[Event]) -> str:
    chunks: list[str] = []
    for event in events:
        if event.type != EventType.OBSERVATION or not event.payload.get("is_error"):
            continue
        name = str(event.payload.get("name") or "tool")
        output = " ".join(str(event.payload.get("output") or "").split())
        if len(output) > 400:
            output = output[:397] + "..."
        chunks.append(f"{name} error: {output}")
    if not chunks:
        return detail
    extra = " | ".join(chunks)
    if extra in detail:
        return detail
    return f"{detail} | {extra}"


def _usage(events: list[Event], *, provider: str, model: str) -> dict[str, Any]:
    billed_cost = Decimal("0")
    model_cost = Decimal("0")
    billed_in = 0
    billed_out = 0
    model_in = 0
    model_out = 0
    cached_calls = 0
    fresh_calls = 0
    for event in events:
        if event.type != EventType.MODEL_RESPONDED:
            continue
        payload = event.payload
        raw_usage = payload.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        call_provider = str(payload.get("provider") or provider)
        call_model = str(payload.get("model") or model)
        reported_in = int(
            usage.get("model_input_tokens") or usage.get("reported_input_tokens") or 0
        )
        reported_out = int(
            usage.get("model_output_tokens") or usage.get("reported_output_tokens") or 0
        )
        billed_in += int(usage.get("input_tokens") or 0)
        billed_out += int(usage.get("output_tokens") or 0)
        billed_cost += Decimal(str(usage.get("estimated_cost_usd") or "0"))
        raw_model_cost = usage.get("model_cost_usd")
        if raw_model_cost is None:
            model_cost += estimate_cost_usd(call_provider, call_model, reported_in, reported_out)
        else:
            model_cost += Decimal(str(raw_model_cost))
        model_in += reported_in
        model_out += reported_out
        if payload.get("cached"):
            cached_calls += 1
        else:
            fresh_calls += 1
    return {
        "billed_cost_usd": billed_cost,
        "billed_input_tokens": billed_in,
        "billed_output_tokens": billed_out,
        "model_cost_usd": model_cost,
        "model_input_tokens": model_in,
        "model_output_tokens": model_out,
        "cached_calls": cached_calls,
        "fresh_calls": fresh_calls,
    }


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


class _FixtureServer:
    def __init__(self, routes: dict[str, str]) -> None:
        self._routes = {path: body.encode("utf-8") for path, body in routes.items()}
        handler = self._handler_class()
        self._httpd = ThreadingHTTPServer(("0.0.0.0", 0), handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def _handler_class(self) -> type[BaseHTTPRequestHandler]:
        routes = self._routes

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = routes.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("content-type", "text/plain; charset=utf-8")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return None

        return Handler

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"
