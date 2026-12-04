"""Run the eval set.

Each attempt gets its own cache salt, `task id` plus the attempt index.
A rerun of the same attempt is a cache hit and costs nothing. A second
attempt is a different request, so it is an independent sample and pass@k
is not one cached answer counted k times. See ADR 0007.

The whole-eval dollar cap is checked before an attempt starts. With
concurrency greater than 1, attempts already in flight are allowed to
finish, so the cap can be exceeded by those in-flight runs. The default
concurrency is 1, which makes the cap exact.
"""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from conductor.config import Settings
from conductor.eval.check import check_task
from conductor.eval.passk import pass_at_k
from conductor.eval.report import render_markdown
from conductor.eval.tasks import Task
from conductor.fold import fold
from conductor.loop import continue_run, prepare_run
from conductor.models.base import ModelProvider
from conductor.sandbox.factory import build_executor
from conductor.sandbox.fixture import DockerFixture
from conductor.store import Store

ProviderFactory = Callable[[Task, int, Settings], ModelProvider]


@dataclass
class AttemptRecord:
    task_id: str
    index: int
    run_id: str | None
    passed: bool
    status: str
    detail: str
    cost_usd: Decimal
    input_tokens: int
    output_tokens: int
    wall_seconds: float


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
            spent += record.cost_usd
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
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    payload["json_path"] = str(json_path)
    payload["markdown_path"] = str(md_path)
    return payload


def _attempt(
    task: Task,
    attempt: int,
    settings: Settings,
    store: Store,
    provider_factory: ProviderFactory,
) -> AttemptRecord:
    salted = replace(
        settings,
        cache_salt=f"{task.id}:{attempt}",
        max_steps=task.max_steps,
        sandbox=settings.sandbox,
    )
    server: _FixtureServer | None = None
    docker_fixture: DockerFixture | None = None
    prompt = task.prompt
    fixture_url: str | None = None
    try:
        if task.fixture_server is not None and salted.sandbox == "docker":
            # The fixture listens on loopback inside an internal-network
            # namespace. Tool containers share that namespace, so they can
            # open the fixture and cannot open any other host.
            docker_fixture = DockerFixture(task.fixture_server, image=salted.sandbox_image)
            fixture_url = docker_fixture.start()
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
        events = store.load_events(run_id)
        state = fold(events)
        passed = False
        detail = state.status
        if state.status == "completed":
            passed, detail = check_task(task.checker, workspace, state.final_answer)
        elif state.budget_reason:
            detail = state.budget_reason
        elif state.error:
            detail = state.error
        return AttemptRecord(
            task_id=task.id,
            index=attempt,
            run_id=str(run_id),
            passed=passed,
            status=state.status,
            detail=detail,
            cost_usd=state.usage.estimated_cost_usd,
            input_tokens=state.usage.input_tokens,
            output_tokens=state.usage.output_tokens,
            wall_seconds=wall,
        )
    finally:
        if server is not None:
            server.stop()
        if docker_fixture is not None:
            docker_fixture.stop()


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
    total_cost = Decimal("0")
    total_tokens = 0
    flaky: list[str] = []
    for task in tasks:
        attempts = by_task.get(task.id, [])
        if not attempts:
            continue
        successes = sum(1 for item in attempts if item.passed)
        n = len(attempts)
        cost = sum((item.cost_usd for item in attempts), start=Decimal("0"))
        tokens = sum(item.input_tokens + item.output_tokens for item in attempts)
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
        total_cost += cost
        total_tokens += tokens
        task_rows.append(
            {
                "id": task.id,
                "successes": successes,
                "attempts_recorded": n,
                "pass_at_1": p1,
                "pass_at_k": pk,
                "flaky": is_flaky,
                "cost_usd": str(cost),
                "tokens": tokens,
                "wall_seconds": wall,
                "attempts": [
                    {
                        "index": item.index,
                        "run_id": item.run_id,
                        "passed": item.passed,
                        "status": item.status,
                        "detail": item.detail,
                        "cost_usd": str(item.cost_usd),
                        "input_tokens": item.input_tokens,
                        "output_tokens": item.output_tokens,
                        "wall_seconds": item.wall_seconds,
                    }
                    for item in attempts
                ],
            }
        )
    cost_per_solved: str | None
    if solved:
        cost_per_solved = str((total_cost / Decimal(solved)).quantize(Decimal("0.00000001")))
    else:
        cost_per_solved = None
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
            "total_cost_usd": str(total_cost),
            "cost_per_solved_usd": cost_per_solved,
            "total_tokens": total_tokens,
            "flaky": flaky,
        },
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
