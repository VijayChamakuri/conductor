"""Command line.

`run` submits a task to the API and waits for a worker to finish it.
`resume` requeues a run. `show` prints the log. `cancel` stops a run.
`worker` claims queued runs and drives them. `db init` (and `db migrate`)
apply the SQL files.

`run`, `resume`, and `show` talk to the TypeScript API at CONDUCTOR_API_URL.
`--direct` skips the API and drives the loop in this process against
Postgres. Tests, the eval runner, chaos, and the demo use it. See ADR 0011.

Exit codes: 0 when the run completed, 2 when a budget cap stopped it, 3 when
`--crash-after` stopped the process on purpose (the run is still resumable),
4 when the CLI stopped waiting and the run is still going, 1 for a failed run
or a usage error. `eval compare` uses 1 for a regression
and 0 when the current result still meets the baseline. The distinction is
so a shell script can tell "the agent finished" from "the cap saved the
account" and from "stop here and resume".
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import psycopg
import typer

from conductor import __version__
from conductor.api_client import (
    ApiClient,
    ApiError,
    ApiUnreachable,
    api_url,
    events_from_detail,
    run_spec,
)
from conductor.chaos import ChaosError, run_chaos, run_worker_chaos
from conductor.config import PROVIDERS, ConfigError, Settings, load_dotenv, parse_hosts
from conductor.eval.compare import compare_files, write_baseline
from conductor.eval.report import load_result, render_markdown, render_trace
from conductor.eval.runner import EvalDatabaseError, run_eval
from conductor.eval.scripted import scripted_provider
from conductor.eval.tasks import Task, load_tasks
from conductor.events import Event, EventType
from conductor.fold import RunState, fold
from conductor.loop import CrashRequested, LoopHooks, start_run
from conductor.mcp.stdio import McpError
from conductor.models.base import ModelProvider
from conductor.models.quota import Quota
from conductor.models.router import build_provider, check_runnable, split_model
from conductor.models.structured import validate_schema
from conductor.otel import init_tracing
from conductor.replay import verify_log
from conductor.replay_suite import run_replay_suite
from conductor.retrieval.index import index_paths, search
from conductor.session import RunNotStarted, close_resource, drive_run, open_executor
from conductor.store import RunNotFound, Store
from conductor.swebench.estimate import CAMPAIGN_DIRS, check_cap, estimate_subset, format_estimate
from conductor.swebench.harness import (
    apply_gold_fix,
    arm64_host,
    copy_fixture,
    grade_fixture,
)
from conductor.tools.executor import LocalExecutor, ToolExecutor
from conductor.worker import Worker, WorkerOptions, install_signal_handlers, lease_from_env

app = typer.Typer(add_completion=False, no_args_is_help=True)
db_app = typer.Typer(add_completion=False, no_args_is_help=True, help="Apply SQL migrations.")
eval_app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="Run the task set and report it."
)
swe_app = typer.Typer(add_completion=False, no_args_is_help=True, help="SWE-bench Lite subset.")
retrieval_app = typer.Typer(add_completion=False, no_args_is_help=True, help="Local hybrid search.")
app.add_typer(db_app, name="db")
app.add_typer(eval_app, name="eval")
app.add_typer(swe_app, name="swebench")
app.add_typer(retrieval_app, name="retrieval")
mcp_app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="Conductor as an MCP server."
)
app.add_typer(mcp_app, name="mcp")
bench_app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="$0 measurements, written as raw JSON."
)
app.add_typer(bench_app, name="bench")
rl_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="RL gym: tasks, GRPO + LoRA training, held-out eval, export (ADR 0015).",
)
app.add_typer(rl_app, name="rl")
deploy_app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="Single-node deploy tooling (ADR 0018)."
)
app.add_typer(deploy_app, name="deploy")


def main() -> None:
    # Shell variables win over .env so a one-off command can override a file.
    load_dotenv(Path.cwd() / ".env")
    init_tracing()
    app()


@app.callback()
def _root() -> None:
    """Durable runtime for LLM agents."""


@app.command()
def version() -> None:
    """Print the Conductor version."""

    typer.echo(__version__)


_DIRECT_HELP = (
    "Skip the API and drive the loop in this process against Postgres. "
    "For tests, eval internals, chaos, and the demo."
)
_WAIT_HELP = "Seconds to wait for the run to stop. 0 returns right after submitting."


@app.command()
def run(
    task: Annotated[str, typer.Argument(help="What the agent should do.")],
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="anthropic, openai, gemini, openai_compat, groq, ollama, or fake.",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Model id, or PROVIDER:MODEL to name both."),
    ] = None,
    max_steps: Annotated[int | None, typer.Option("--max-steps")] = None,
    max_dollars: Annotated[float | None, typer.Option("--max-dollars")] = None,
    max_tokens: Annotated[int | None, typer.Option("--max-tokens")] = None,
    max_wall_seconds: Annotated[float | None, typer.Option("--max-wall-seconds")] = None,
    sandbox: Annotated[
        str | None,
        typer.Option("--sandbox", help="local (default) or docker."),
    ] = None,
    fallback: Annotated[
        str | None,
        typer.Option(
            "--fallback",
            help="Comma-separated PROVIDER[:MODEL] list tried in order if the primary fails.",
        ),
    ] = None,
    mcp: Annotated[
        str | None,
        typer.Option("--mcp", help="Stdio MCP server command. Tools join the executor."),
    ] = None,
    crash_after: Annotated[
        str | None,
        typer.Option(
            "--crash-after",
            help=(
                "Needs --direct. Stop on purpose at a commit boundary so resume can continue. "
                "model: provider returned, model events not committed. "
                "model-responded: ModelRequested and ModelResponded are committed. "
                "tool: the tool ran, ToolCalled and Observation are not committed. "
                "observation: the observation is committed and is not run again."
            ),
        ),
    ] = None,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="openai_compat endpoint, e.g. http://127.0.0.1:8000/v1."),
    ] = None,
    retries: Annotated[
        int | None, typer.Option("--retries", help="Provider calls per step (default 3).")
    ] = None,
    price_in: Annotated[
        float | None,
        typer.Option("--price-in", help="USD per million input tokens, for unpriced models."),
    ] = None,
    price_out: Annotated[
        float | None,
        typer.Option("--price-out", help="USD per million output tokens, for unpriced models."),
    ] = None,
    response_schema: Annotated[
        str | None,
        typer.Option("--response-schema", help="JSON Schema file the final answer must match."),
    ] = None,
    sandbox_runtime: Annotated[
        str | None,
        typer.Option("--sandbox-runtime", help="docker (default) or gvisor (Linux, runsc)."),
    ] = None,
    allow_host: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-host",
            help="Hostname the sandbox may reach through the egress proxy. Repeatable.",
        ),
    ] = None,
    browser: Annotated[
        bool | None,
        typer.Option("--browser/--no-browser", help="Offer the Playwright browser tool."),
    ] = None,
    direct: Annotated[bool, typer.Option("--direct", help=_DIRECT_HELP)] = False,
    wait: Annotated[float, typer.Option("--wait", help=_WAIT_HELP)] = 600.0,
) -> None:
    """Submit a run to the API and wait for a worker to finish it."""

    settings = _settings(
        provider=provider,
        model=model,
        max_steps=max_steps,
        max_dollars=max_dollars,
        max_tokens=max_tokens,
        max_wall_seconds=max_wall_seconds,
        sandbox=sandbox,
        fallback=fallback,
        mcp=mcp,
        base_url=base_url,
        retries=retries,
        price_in=price_in,
        price_out=price_out,
        response_schema=response_schema,
        sandbox_runtime=sandbox_runtime,
        allow_hosts=allow_host,
        browser=browser,
    )
    _check_runnable(settings)
    if not direct:
        if crash_after is not None:
            raise _fail("--crash-after stops this process, so it needs --direct")
        with _api() as client:
            created = _call(lambda: client.create_run(run_spec(settings, task)))
            run_id = UUID(str(created["run_id"]))
            typer.echo(f"run_id: {run_id}")
            typer.echo(f"job: {created['job']['id']} {created['job']['state']}")
            _follow(client, run_id, wait)
        return
    hooks = _crash_hooks(crash_after)
    store = _open_store(settings)
    try:
        built = build_provider(settings)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    try:
        executor = open_executor(settings, store)
    except (McpError, ValueError, OSError) as exc:
        close_resource(built)
        raise _fail(str(exc)) from exc
    try:
        try:
            state = start_run(
                store=store,
                provider=built,
                executor=executor,
                task=task,
                settings=settings,
                hooks=hooks,
            )
        except CrashRequested as exc:
            _emit_crash(store, exc)
            raise typer.Exit(code=3) from None
        except psycopg.OperationalError as exc:
            raise _fail(f"could not reach Postgres: {exc}") from exc
    finally:
        close_resource(built)
        close_resource(executor)
    _emit(store, state)
    raise typer.Exit(_exit_code(state))


@app.command()
def resume(
    run_id: Annotated[
        str, typer.Argument(help="Run UUID from `conductor run` or `conductor show`.")
    ],
    direct: Annotated[bool, typer.Option("--direct", help=_DIRECT_HELP)] = False,
    wait: Annotated[float, typer.Option("--wait", help=_WAIT_HELP)] = 600.0,
) -> None:
    """Requeue a run so a worker continues it from the last committed event."""

    parsed = _parse_run_id(run_id)
    if not direct:
        with _api() as client:
            resumed = _call(lambda: client.resume(parsed))
            verb = "requeued" if resumed["requeued"] else "already queued or running"
            typer.echo(f"run_id: {parsed}")
            typer.echo(f"job: {resumed['job']['id']} {resumed['job']['state']} ({verb})")
            _follow(client, parsed, wait)
        return
    settings = _settings()
    store = _open_store(settings)
    try:
        finished = drive_run(store, parsed, settings)
    except psycopg.OperationalError as exc:
        raise _fail(f"could not reach Postgres: {exc}") from exc
    except RunNotFound as exc:
        raise _fail(f"no run with id {exc}") from exc
    except (RunNotStarted, ConfigError, McpError, ValueError, OSError) as exc:
        raise _fail(str(exc)) from exc
    _emit(store, finished)
    raise typer.Exit(_exit_code(finished))


@app.command()
def cancel(
    run_id: Annotated[str, typer.Argument(help="Run UUID.")],
) -> None:
    """Stop a run. Appends RunFailed and cancels its queued or running job."""

    parsed = _parse_run_id(run_id)
    with _api() as client:
        canceled = _call(lambda: client.cancel(parsed))
    job = canceled.get("job")
    typer.echo(f"run_id: {parsed}")
    typer.echo(f"status: {canceled['status']}")
    if job:
        typer.echo(f"job: {job['id']} {job['state']}")


@app.command()
def worker(
    worker_id: Annotated[str, typer.Option("--id", help="Name for this worker in run_jobs.")],
    concurrency: Annotated[int, typer.Option("--concurrency", help="Jobs at once.")] = 1,
    lease_seconds: Annotated[
        float | None,
        typer.Option(
            "--lease-seconds",
            help=(
                "Lease per claim, renewed every third of it. "
                "Default CONDUCTOR_WORKER_LEASE_SECONDS or 30."
            ),
        ),
    ] = None,
    poll_seconds: Annotated[
        float, typer.Option("--poll-seconds", help="Sleep when the queue is empty.")
    ] = 0.5,
) -> None:
    """Claim queued runs from Postgres and drive them. SIGTERM drains and releases."""

    settings = _settings()
    store = _open_store(settings)
    try:
        lease = lease_seconds if lease_seconds is not None else lease_from_env()
        options = WorkerOptions(
            worker_id=worker_id,
            concurrency=concurrency,
            lease_seconds=lease,
            poll_seconds=poll_seconds,
        )
        stop = threading.Event()
        runner = Worker(store, settings, options, stop=stop)
    except ValueError as exc:
        raise _fail(str(exc)) from exc
    install_signal_handlers(stop)
    runner.run()


@app.command()
def replay(
    run_id: Annotated[str, typer.Argument(help="Run UUID.")],
) -> None:
    """Re-fold the log and check it. Does not call the model or any tool."""

    settings = _settings()
    parsed = _parse_run_id(run_id)
    store = _open_store(settings)
    try:
        events = store.load_events(parsed) if store.get_run(parsed) is not None else None
    except psycopg.OperationalError as exc:
        raise _fail(f"could not reach Postgres: {exc}") from exc
    if events is None:
        raise _fail(f"no run with id {parsed}")
    problems = verify_log(events)
    state = fold(events)
    observations = sum(1 for event in events if event.type is EventType.OBSERVATION)
    typer.echo(f"run_id: {parsed}")
    typer.echo(f"status: {state.status}")
    typer.echo(f"events: {len(events)}")
    typer.echo(f"observations: {observations}")
    if problems:
        for problem in problems:
            typer.echo(f"problem: {problem}", err=True)
        raise typer.Exit(code=1)
    typer.echo("replay: ok")


@app.command()
def diff(
    run_a: Annotated[str, typer.Argument(help="First run UUID.")],
    run_b: Annotated[str, typer.Argument(help="Second run UUID.")],
) -> None:
    """Compare model turns, tool results, and total usage in two recorded runs."""

    from conductor.diff import render_diff

    ids = (_parse_run_id(run_a), _parse_run_id(run_b))
    store = Store(_settings().database_url)
    try:
        a, b = (store.load_events(run_id) for run_id in ids)
    except psycopg.OperationalError as exc:
        raise _fail("could not read runs from Postgres") from exc
    for run_id, events in zip(ids, (a, b), strict=True):
        if not events:
            raise _fail(f"no events for run {run_id}")
    typer.echo(render_diff(a, b))


@app.command("replay-suite")
def replay_suite(
    n: Annotated[int, typer.Option("--n", help="How many fake-provider runs to record.")] = 20,
    results_dir: Annotated[
        str, typer.Option("--results-dir", help="Where the JSON is written.")
    ] = "results",
) -> None:
    """Record N fake-provider runs, replay each, and require identical state hashes."""

    settings = _settings(provider="fake", model="fake-model", sandbox="local")
    store = _open_store(settings)
    try:
        summary = run_replay_suite(store, settings, n=n, results_dir=Path(results_dir))
    except psycopg.OperationalError as exc:
        raise _fail(f"could not reach Postgres: {exc}") from exc
    typer.echo(f"replay-determinism: n={summary['n']} identical={summary['identical']}")
    typer.echo(f"json: {summary['json_path']}")
    if summary["identical"] != summary["n"]:
        raise typer.Exit(code=1)


@app.command()
def chaos(
    n: Annotated[int, typer.Option("--n", help="How many runs to kill and resume.")] = 4,
    seed: Annotated[int, typer.Option("--seed", help="Seed for boundary choice.")] = 1,
    cover: Annotated[
        bool,
        typer.Option("--cover", help="Walk model, model-responded, tool, observation in order."),
    ] = False,
    mode: Annotated[
        str,
        typer.Option(
            "--mode",
            help=(
                "process: SIGKILL a --direct run and resume it. "
                "worker: SIGKILL a worker mid-run through the API; another worker resumes."
            ),
        ),
    ] = "process",
    results_dir: Annotated[
        str, typer.Option("--results-dir", help="Where worker mode writes its JSON.")
    ] = "results",
) -> None:
    """SIGKILL fake-provider runs at a commit boundary, then resume and replay."""

    settings = _settings()
    try:
        if mode == "process":
            run_chaos(n=n, seed=seed, cover=cover, database_url=settings.database_url)
        elif mode == "worker":
            run_worker_chaos(
                n=n,
                seed=seed,
                cover=cover,
                database_url=settings.database_url,
                api=api_url(),
                results_dir=Path(results_dir),
            )
        else:
            raise _fail("--mode must be process or worker")
    except (ChaosError, psycopg.OperationalError, OSError) as exc:
        raise _fail(str(exc)) from exc


@app.command()
def show(
    run_id: Annotated[str, typer.Argument(help="Run UUID.")],
    direct: Annotated[bool, typer.Option("--direct", help=_DIRECT_HELP)] = False,
) -> None:
    """Print the event timeline for a run."""

    parsed = _parse_run_id(run_id)
    if not direct:
        with _api() as client:
            detail = _call(lambda: client.get_run(parsed))
        events = events_from_detail(detail)
        state = fold(events)
        typer.echo(format_timeline(state, events))
        _echo_job(detail.get("job"))
        raise typer.Exit(_exit_code(state) if state.status != "running" else 0)
    settings = _settings()
    store = _open_store(settings)
    try:
        header = store.get_run(parsed)
        events = store.load_events(parsed) if header is not None else []
    except psycopg.OperationalError as exc:
        raise _fail(f"could not reach Postgres: {exc}") from exc
    if header is None:
        raise _fail(f"no run with id {parsed}")
    state = fold(events)
    typer.echo(format_timeline(state, events))
    raise typer.Exit(_exit_code(state) if state.status != "running" else 0)


def api_client() -> ApiClient:
    """The client the commands use. Tests replace this to inject a transport."""

    return ApiClient(api_url())


@contextmanager
def _api() -> Iterator[ApiClient]:
    client = api_client()
    try:
        yield client
    finally:
        client.close()


def _call(request: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return request()
    except ApiUnreachable as exc:
        raise _fail(
            f"{exc}\nStart it with `docker compose --profile api up -d --wait`, "
            "or pass --direct to skip the API."
        ) from exc
    except ApiError as exc:
        raise _fail(str(exc)) from exc


_HINT_AFTER_SECONDS = 3.0
_POLL_SECONDS = 0.5


def _follow(client: ApiClient, run_id: UUID, wait: float) -> None:
    """Poll until the run stops, its job gives up, or `wait` runs out. Then exit."""

    if wait <= 0:
        typer.echo(f"follow with: conductor show {run_id}")
        raise typer.Exit(code=0)
    started = time.monotonic()
    hinted = False
    while True:
        detail = _call(lambda: client.get_run(run_id))
        status = str(detail["run"]["status"])
        job = detail.get("job") or {}
        job_state = job.get("state")
        if status != "running" or job_state in {"failed", "canceled"}:
            break
        waited = time.monotonic() - started
        if not hinted and job_state == "queued" and waited >= _HINT_AFTER_SECONDS:
            typer.echo("queued; waiting for a worker (start one with `conductor worker --id w1`)")
            hinted = True
        if waited >= wait:
            typer.echo(f"still {status} after {wait:g}s; follow with: conductor show {run_id}")
            raise typer.Exit(code=4)
        time.sleep(_POLL_SECONDS)
    events = events_from_detail(detail)
    state = fold(events)
    typer.echo(format_timeline(state, events))
    _echo_job(detail.get("job"))
    if state.status == "running":
        raise typer.Exit(code=1)
    raise typer.Exit(_exit_code(state))


def _echo_job(job: dict[str, Any] | None) -> None:
    if not job:
        return
    line = f"job: {job['id']} {job['state']} attempts {job['attempts']}/{job['max_attempts']}"
    if job.get("last_error"):
        line += f" last_error: {job['last_error']}"
    typer.echo(line)


@mcp_app.command("serve")
def mcp_serve() -> None:
    """Serve start_run, get_run, list_runs, cancel_run, and resume_run over stdio MCP.

    Every tool calls the API at CONDUCTOR_API_URL. See docs/mcp-server.md.
    """

    from conductor.mcp.server import main as serve

    serve(_settings())


@bench_app.command("warm-start")
def bench_warm_start(
    n: Annotated[int, typer.Option("--n", help="Samples per mode.")] = 50,
    runtime: Annotated[str, typer.Option("--runtime", help="docker or gvisor.")] = "docker",
    output: Annotated[
        str, typer.Option("--output", help="Where the JSON is written.")
    ] = "evals/warm-start.json",
) -> None:
    """Tool-call latency of a no-op command, cold vs. the warm pool."""

    from conductor.bench import BenchError, warm_start
    from conductor.sandbox.factory import require_runtime

    settings = _settings()
    if runtime not in {"docker", "gvisor"}:
        raise _fail("--runtime must be docker or gvisor")
    try:
        if runtime == "gvisor":
            require_runtime("runsc")
        result = warm_start(
            n=n,
            runtime=runtime,
            output=Path(output),
            command=["bench", "warm-start", "--n", str(n), "--runtime", runtime],
            image=settings.sandbox_image,
        )
    except (BenchError, ConfigError, OSError, subprocess.CalledProcessError) as exc:
        raise _fail(str(exc)) from exc
    cold, warm = result["cold"], result["warm"]
    typer.echo(f"runtime {runtime}  n {n}")
    typer.echo(f"cold p50 {cold['p50_ms']} ms  p95 {cold['p95_ms']} ms")
    typer.echo(f"warm p50 {warm['p50_ms']} ms  p95 {warm['p95_ms']} ms")
    typer.echo(f"json: {result['json_path']}")


@bench_app.command("load")
def bench_load(
    runs: Annotated[int, typer.Option("--runs", help="Fake-provider runs to submit.")] = 50,
    workers: Annotated[int, typer.Option("--workers", help="Worker processes.")] = 4,
    output: Annotated[
        str, typer.Option("--output", help="Where the JSON is written.")
    ] = "evals/load.json",
) -> None:
    """Submit N fake runs through the API to W workers; latency, throughput, no lost steps."""

    from conductor.bench import BenchError, load

    settings = _settings()
    try:
        result = load(
            runs=runs,
            workers=workers,
            database_url=settings.database_url,
            api=api_url(),
            output=Path(output),
            command=["bench", "load", "--runs", str(runs), "--workers", str(workers)],
        )
    except (BenchError, ChaosError, ApiError, psycopg.OperationalError, OSError) as exc:
        raise _fail(str(exc)) from exc
    latency = result["latency"] or {}
    typer.echo(
        f"runs {runs}  workers {workers}  completed {result['completed']}  "
        f"failed {result['failed']}  lost 0  duplicated 0"
    )
    typer.echo(f"throughput {result['throughput_runs_per_s']} runs/s")
    typer.echo(f"latency p50 {latency.get('p50_ms')} ms  p95 {latency.get('p95_ms')} ms")
    typer.echo(f"json: {result['json_path']}")


_RL_SANDBOX_HELP = "docker (default): answers run in the sandbox. local: only for tests."


def _rl_executor(sandbox: str, settings: Settings) -> ToolExecutor:
    """The executor that runs model answers for the reward. Docker unless told otherwise."""

    if sandbox == "local":
        return LocalExecutor()
    if sandbox != "docker":
        raise _fail("--sandbox must be docker or local")
    from conductor.sandbox.docker_exec import DockerExecutor
    from conductor.sandbox.factory import require_runtime
    from conductor.sandbox.policy import SandboxPolicy

    if settings.sandbox_runtime == "gvisor":
        require_runtime("runsc")
    return DockerExecutor(
        SandboxPolicy(image=settings.sandbox_image, runtime=settings.sandbox_runtime),
        pool_size=0,
    )


def _rl_store(settings: Settings, record: bool) -> Store | None:
    return _open_store(settings) if record else None


@rl_app.command("gym")
def rl_gym(
    check: Annotated[
        bool, typer.Option("--check", help="Exit 1 if evals/rl/*.jsonl differ from the seed.")
    ] = False,
) -> None:
    """Write (or check) the pinned train and held-out task files under evals/rl/."""

    from conductor.rl import gym

    if check:
        problems = gym.drift()
        if problems:
            raise _fail(f"{', '.join(problems)} do not match seed {gym.GYM_SEED}")
        typer.echo(f"evals/rl/{{{','.join(gym.SPLITS)}}}.jsonl match seed {gym.GYM_SEED}")
        return
    for path in gym.write():
        typer.echo(f"wrote {path}")


@rl_app.command("train")
def rl_train(
    config: Annotated[Path, typer.Option("--config", help="RL config TOML.")] = Path(
        "configs/rl/m7b.toml"
    ),
    output_dir: Annotated[Path, typer.Option("--output-dir")] = Path("rl-runs/train"),
    model: Annotated[str | None, typer.Option("--model", help="Override model_id.")] = None,
    steps: Annotated[int | None, typer.Option("--steps", help="Override steps.")] = None,
    sandbox: Annotated[str, typer.Option("--sandbox", help=_RL_SANDBOX_HELP)] = "docker",
    record_episodes: Annotated[
        bool, typer.Option("--record/--no-record", help="Record rollouts in Postgres.")
    ] = True,
    device: Annotated[str | None, typer.Option("--device", help="cuda, mps, or cpu.")] = None,
) -> None:
    """GRPO + LoRA on the training split. Writes the adapter and train.json."""

    from conductor.bench import git_sha
    from conductor.rl.train import load_config, train

    settings = _settings()
    try:
        loaded = load_config(config, model_id=model, steps=steps)
    except (OSError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    result = train(
        loaded,
        _rl_executor(sandbox, settings),
        output_dir,
        git_sha=git_sha(),
        store=_rl_store(settings, record_episodes),
        settings=settings,
        device=device,
    )
    typer.echo(
        f"trained {result['steps']} steps on {result['device']} in {result['train_seconds']} s"
    )
    typer.echo(f"throughput {result['steps_per_minute']} steps/min")
    typer.echo(f"adapter: {result['adapter_dir']}")
    typer.echo(f"json: {output_dir / 'train.json'}")


@rl_app.command("eval")
def rl_eval(
    model: Annotated[str, typer.Option("--model", help="Base model id or local path.")],
    adapter: Annotated[
        str | None,
        typer.Option(
            "--adapter",
            help="LoRA adapter dir (hf), or the adapter's served model name (openai_compat).",
        ),
    ] = None,
    provider: Annotated[
        str, typer.Option("--provider", help="hf (local transformers) or openai_compat.")
    ] = "hf",
    base_url: Annotated[
        str | None, typer.Option("--base-url", help="openai_compat endpoint, e.g. vLLM.")
    ] = None,
    k: Annotated[int, typer.Option("--k", help="Samples per task.")] = 4,
    split: Annotated[
        str,
        typer.Option(
            "--split",
            help="heldout (trained families), heldout_unseen (new families), or both.",
        ),
    ] = "both",
    limit: Annotated[
        int | None, typer.Option("--limit", help="First N tasks of each set (default all).")
    ] = None,
    max_new_tokens: Annotated[int, typer.Option("--max-new-tokens")] = 256,
    temperature: Annotated[float, typer.Option("--temperature")] = 0.8,
    seed: Annotated[int, typer.Option("--seed")] = 1,
    sandbox: Annotated[str, typer.Option("--sandbox", help=_RL_SANDBOX_HELP)] = "docker",
    record_episodes: Annotated[
        bool, typer.Option("--record/--no-record", help="Record samples in Postgres.")
    ] = True,
    device: Annotated[str | None, typer.Option("--device", help="cuda, mps, or cpu.")] = None,
    output: Annotated[Path | None, typer.Option("--output", help="Results JSON path.")] = None,
) -> None:
    """Held-out pass@1 for the base model and, with --adapter, base + adapter."""

    from datetime import UTC, datetime

    from conductor.bench import git_sha
    from conductor.rl.evaluate import evaluate_splits, write
    from conductor.rl.gym import HELDOUT_SPLITS, load_split
    from conductor.rl.policy import HFPolicy, Policy, RouterPolicy

    settings = _settings()
    if split not in {*HELDOUT_SPLITS, "both"}:
        raise _fail("--split must be heldout, heldout_unseen, or both")
    chosen = HELDOUT_SPLITS if split == "both" else (split,)
    sets = {name: load_split(name)[:limit] if limit else load_split(name) for name in chosen}
    variants: dict[str, Policy] = {}
    if provider == "hf":
        variants["base"] = HFPolicy(
            model, device=device, max_new_tokens=max_new_tokens, temperature=temperature
        )
        if adapter:
            variants["adapter"] = HFPolicy(
                model,
                adapter=adapter,
                device=device,
                max_new_tokens=max_new_tokens,
                temperature=temperature,
            )
    elif provider == "openai_compat":
        if not base_url:
            raise _fail("--provider openai_compat needs --base-url")
        served = replace(
            settings,
            provider="openai_compat",
            base_url=base_url,
            price_in=Decimal(0),
            price_out=Decimal(0),
        )
        variants["base"] = RouterPolicy(
            replace(served, model=model), max_new_tokens=max_new_tokens, temperature=temperature
        )
        if adapter:
            variants["adapter"] = RouterPolicy(
                replace(served, model=adapter),
                adapter=adapter,
                max_new_tokens=max_new_tokens,
                temperature=temperature,
            )
    else:
        raise _fail("--provider must be hf or openai_compat")
    document = evaluate_splits(
        sets,
        variants,
        _rl_executor(sandbox, settings),
        k=k,
        seed=seed,
        git_sha=git_sha(),
        store=_rl_store(settings, record_episodes),
        settings=settings,
        say=typer.echo,
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = write(document, output or Path("results") / f"rl-eval-{stamp}.json")
    for name, scored in document["sets"].items():
        for label, variant in scored["variants"].items():
            typer.echo(
                f"{name} {label} pass@1 {variant['pass_at_1']:.3f} "
                f"over {scored['tasks']} tasks, k={k}"
            )
        if "adapter_minus_base" in scored:
            delta = scored["adapter_minus_base"]
            low, high = delta["ci_95"]
            typer.echo(
                f"{name} adapter - base {delta['mean']:+.3f} (95% CI {low:+.3f}, {high:+.3f})"
            )
    typer.echo(f"json: {path}")


@rl_app.command("export")
def rl_export(
    output: Annotated[
        Path, typer.Option("--output", help="Local Parquet path (also the staging file for S3).")
    ] = Path("trajectories/episodes.parquet"),
    dest: Annotated[
        str | None,
        typer.Option(
            "--dest",
            help="A local path, or s3://BUCKET/PREFIX (needs the deploy extra). "
            "S3 keys are content hashes; an existing object is skipped.",
        ),
    ] = None,
) -> None:
    """Export every recorded RL episode to Parquet. Idempotent snapshot."""

    from conductor.rl.export import export
    from conductor.rl.s3 import DestError, parse_s3, upload

    try:
        target = parse_s3(dest) if dest else None
    except DestError as exc:
        raise _fail(str(exc)) from exc
    local = output if target is not None or not dest else Path(dest)
    path, rows = export(_open_store(_settings()), local)
    typer.echo(f"exported {rows} episodes to {path}")
    if target is not None:
        key, uploaded = upload(path, target)
        state = "uploaded" if uploaded else "already present, skipped"
        typer.echo(f"s3://{target.bucket}/{key}: {state}")


@deploy_app.command("report")
def deploy_report(
    output: Annotated[Path, typer.Option("--output", help="Report JSON path.")] = Path(
        "results/deploy-report.json"
    ),
    since: Annotated[
        str | None, typer.Option("--since", help="ISO time, inclusive (default: all time).")
    ] = None,
    until: Annotated[
        str | None, typer.Option("--until", help="ISO time, exclusive (default: now).")
    ] = None,
    load_json: Annotated[
        Path | None,
        typer.Option("--load-json", help="`conductor bench load` JSON from the cloud node."),
    ] = None,
) -> None:
    """Issues, runs, repros, comments, cost, and latency of the live window."""

    from datetime import UTC, datetime

    from conductor.deploy_report import build_report

    def instant(raw: str | None, fallback: datetime) -> datetime:
        if raw is None:
            return fallback
        try:
            value = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise _fail(f"not an ISO time: {raw}") from exc
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    start = instant(since, datetime(1970, 1, 1, tzinfo=UTC))
    end = instant(until, datetime.now(UTC))
    document = build_report(
        _open_store(_settings()),
        since=start,
        until=end,
        load_json=load_json,
        command=sys.argv[1:] if sys.argv[1:2] == ["deploy"] else ["deploy", "report"],
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, indent=2, default=str) + "\n", encoding="utf-8")
    github = document["github"]
    runs = document["runs"]
    typer.echo(
        f"issues {github['issues_received']}, runs {runs['n']}, "
        f"repros {github['repros_succeeded']}/{github['repros_attempted']}, "
        f"comments posted {github['comments_posted']}, cost ${runs['total_cost_usd']}"
    )
    typer.echo(f"json: {output}")


@rl_app.command("smoke")
def rl_smoke(
    workdir: Annotated[Path, typer.Option("--workdir")] = Path("rl-runs/smoke"),
    sandbox: Annotated[str, typer.Option("--sandbox", help=_RL_SANDBOX_HELP)] = "docker",
    device: Annotated[str | None, typer.Option("--device", help="cuda, mps, or cpu.")] = None,
) -> None:
    """$0 end-to-end check with a tiny random model. Proves the pipeline; shows no learning."""

    from conductor.bench import git_sha
    from conductor.rl.smoke import run_smoke

    settings = _settings()
    if workdir.exists():
        shutil.rmtree(workdir)
    summary = run_smoke(
        workdir,
        _rl_executor(sandbox, settings),
        git_sha=git_sha(),
        store=_open_store(settings),
        settings=settings,
        device=device,
        say=typer.echo,
    )
    from conductor.bench import machine_info

    summary["command"] = shlex.join(
        [
            "conductor",
            "rl",
            "smoke",
            "--sandbox",
            sandbox,
            *(["--device", device] if device else []),
        ]
    )
    summary["machine"] = machine_info()
    (workdir / "smoke.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    train = summary["train"]
    typer.echo(
        f"smoke: {train['steps']} GRPO steps on {train['device']}, "
        f"{train['steps_per_minute']} steps/min, adapter {train['adapter_dir']}"
    )
    typer.echo(
        "smoke: eval on "
        + ", ".join(f"{n} {split}" for split, n in summary["heldout_tasks"].items())
        + f" tasks -> {summary['eval_json']}"
    )
    typer.echo(f"smoke: {summary['episodes_exported']} episodes -> {summary['parquet']}")
    typer.echo("smoke: ok (tiny random model; this shows the pipeline runs, not learning)")


@db_app.command("init")
def db_init() -> None:
    """Create tables and apply pending migrations."""

    _migrate()


@db_app.command("migrate")
def db_migrate() -> None:
    """Apply pending migrations. Same as `db init`."""

    _migrate()


@eval_app.command("run")
def eval_run(
    tasks: Annotated[
        str | None,
        typer.Option("--tasks", help="Comma-separated task ids. Default: every task."),
    ] = None,
    k: Annotated[int, typer.Option("--k", help="Attempts per task.")] = 1,
    provider: Annotated[str | None, typer.Option("--provider")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    sandbox: Annotated[str | None, typer.Option("--sandbox", help="local or docker.")] = None,
    concurrency: Annotated[int, typer.Option("--concurrency")] = 1,
    max_eval_dollars: Annotated[
        float | None,
        typer.Option("--max-eval-dollars", help="Stop the eval when estimated spend reaches this."),
    ] = None,
    results_dir: Annotated[
        str,
        typer.Option("--results-dir", help="Where the JSON and markdown are written."),
    ] = "results",
    no_cache: Annotated[
        bool,
        typer.Option(
            "--no-cache",
            help="Call the model even when this request is already cached.",
        ),
    ] = False,
    suite: Annotated[
        str,
        typer.Option("--suite", help="core (default), tau, triage, or all."),
    ] = "core",
    rerun_failures: Annotated[
        int,
        typer.Option("--rerun-failures", help="Re-run each failure to mark flakes."),
    ] = 0,
) -> None:
    """Run the eval set. Checkers decide pass or fail. No model grades a model."""

    settings = _settings(provider=provider, model=model, sandbox=sandbox)
    if max_eval_dollars is not None:
        settings = replace(settings, eval_max_dollars=Decimal(str(max_eval_dollars)))
    if no_cache:
        settings = replace(settings, cache_enabled=False)
    selected = [part.strip() for part in tasks.split(",") if part.strip()] if tasks else None
    try:
        loaded = load_tasks(selected, suite=suite)
    except (FileNotFoundError, KeyError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    store = _open_store(settings)

    def factory(task: Task, attempt: int, salted: Settings) -> ModelProvider:
        # The hello.txt demo script cannot solve the other tasks. The gate
        # needs a deterministic script per task, and gold.json is that script.
        # Interactive `conductor run --provider fake` does not take this path.
        del attempt
        if salted.provider == "fake":
            return scripted_provider(task)
        return build_provider(salted)

    try:
        payload = run_eval(
            tasks=loaded,
            settings=settings,
            store=store,
            provider_factory=factory,
            k=k,
            concurrency=concurrency,
            eval_max_dollars=settings.eval_max_dollars,
            results_dir=Path(results_dir),
            rerun_failures=rerun_failures,
        )
    except EvalDatabaseError as exc:
        raise _fail(str(exc)) from exc
    except (psycopg.OperationalError, ValueError) as exc:
        raise _fail(
            "eval stopped because Postgres closed the connection. "
            f"The database was not restarted by Conductor. {exc}"
        ) from exc
    summary = payload["summary"]
    typer.echo(
        f"solved {summary['solved']}/{summary['tasks']}  "
        f"billed ${summary.get('total_billed_cost_usd', summary['total_cost_usd'])}  "
        f"model ${summary['total_cost_usd']}  "
        f"cached {summary.get('cached_attempts', 0)}  "
        f"pass@1 {summary['pass_at_1_mean']}"
    )
    typer.echo(f"json: {payload['json_path']}")
    typer.echo(f"markdown: {payload['markdown_path']}")
    if payload.get("runs_dir"):
        typer.echo(f"runs: {payload['runs_dir']}")
    if payload.get("stopped_reason"):
        raise typer.Exit(code=2)


@swe_app.command("estimate")
def swebench_estimate(
    provider: Annotated[str, typer.Option()] = "anthropic",
    model: Annotated[str | None, typer.Option()] = None,
    instances: Annotated[int, typer.Option()] = 20,
    seeds: Annotated[int, typer.Option()] = 3,
    rpd: Annotated[int, typer.Option()] = 500,
    eval_max_dollars: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Print the request projection or dollar ceiling without calling a model."""
    try:
        plan = estimate_subset(
            provider, model=model, instances=instances, seeds=seeds, quota=Quota(rpd=rpd)
        )
        if eval_max_dollars is not None:
            check_cap(plan, Decimal(eval_max_dollars))
        typer.echo(format_estimate(plan))
    except (ValueError, InvalidOperation) as exc:
        raise _fail(str(exc)) from exc


def campaign_dir_warning(provider: str, output_dir: Path, *, smoke: bool) -> str | None:
    """A full campaign under evals/swebench in a folder the results script will not read."""

    expected = CAMPAIGN_DIRS.get(provider)
    if smoke or expected is None or output_dir.parent.name != "swebench":
        return None
    if output_dir.name == expected:
        return None
    return (
        f"warning: scripts/swebench-results.py reads evals/swebench/{expected} for "
        f"{provider}; a campaign in {output_dir} will not appear in docs/benchmarks.md."
    )


@swe_app.command("generate")
def swebench_generate(
    output_dir: Annotated[
        Path,
        typer.Option(
            help=(
                "Campaign directory. Reuse it to resume. Full campaigns that "
                "scripts/swebench-results.py reads: "
                + ", ".join(f"evals/swebench/{name}" for name in CAMPAIGN_DIRS.values())
                + "."
            )
        ),
    ],
    provider: Annotated[str, typer.Option()],
    model: Annotated[str | None, typer.Option()] = None,
    instances: Annotated[int, typer.Option()] = 20,
    seeds: Annotated[int, typer.Option()] = 3,
    eval_max_dollars: Annotated[str | None, typer.Option()] = None,
    rpm: Annotated[int, typer.Option()] = 15,
    tpm: Annotated[int, typer.Option()] = 250_000,
    rpd: Annotated[int, typer.Option()] = 500,
    wait: Annotated[bool, typer.Option(help="Keep running across Pacific quota resets.")] = False,
    smoke: Annotated[bool, typer.Option(help="Allow a single Gemini provider request.")] = False,
    context: Annotated[
        list[str] | None, typer.Option(help="Tracked source path for the smoke.")
    ] = None,
) -> None:
    """Generate official SWE-bench predictions locally. Grade them on x86."""
    from conductor.swebench.generate import Generation, generate

    warning = campaign_dir_warning(provider, output_dir, smoke=smoke)
    if warning:
        typer.echo(warning, err=True)

    try:
        settings = _settings()
        cap = (
            Decimal(eval_max_dollars) if eval_max_dollars is not None else settings.eval_max_dollars
        )
        configuration = Generation(
            provider,
            instances,
            seeds,
            cap,
            Quota(rpm, tpm, rpd),
            smoke,
            tuple(context or ()),
            model=model,
        )
        finished = generate(settings, configuration, output_dir, wait=wait, say=typer.echo)
    except (ValueError, InvalidOperation, BlockingIOError) as exc:
        raise _fail(str(exc)) from exc
    if not finished:
        raise typer.Exit(code=4)


@swe_app.command("run")
def swebench_run(
    fixture: Annotated[
        bool,
        typer.Option("--fixture", help="Grade the local fixture repo. No upstream clone."),
    ] = False,
    allow_emulation: Annotated[
        bool,
        typer.Option("--allow-emulation", help="Permit an arm64 host to attempt amd64 images."),
    ] = False,
) -> None:
    """Grade FAIL_TO_PASS and PASS_TO_PASS. CI uses --fixture."""

    if not fixture:
        if arm64_host() and not allow_emulation:
            raise _fail(
                "This Mac is arm64. Upstream SWE-bench environments are linux/amd64. "
                "Use --fixture here, or rerun with --allow-emulation on an x86 runner. "
                "No image was pulled."
            )
        raise _fail(
            "A full upstream checkout is not run from this command in CI. "
            "Use --fixture for the local grader, or --allow-emulation on x86 when you "
            "have approved a paid run."
        )
    workspace = Path("workspaces") / "swebench-fixture"
    if workspace.exists():
        shutil.rmtree(workspace)
    copy_fixture(workspace)
    before = grade_fixture(workspace)
    apply_gold_fix(workspace)
    after = grade_fixture(workspace)
    typer.echo(
        f"before fail_to_pass {before['fail_to_pass']} pass_to_pass {before['pass_to_pass']}"
    )
    typer.echo(f"after fail_to_pass {after['fail_to_pass']} pass_to_pass {after['pass_to_pass']}")
    out = Path("results")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "swebench-fixture.json"
    path.write_text(json.dumps(after, indent=2) + "\n", encoding="utf-8")
    typer.echo(f"json: {path}")
    if not after["passed"]:
        raise typer.Exit(code=1)


@retrieval_app.command("eval")
def retrieval_eval() -> None:
    """Measure recall@5 on the labeled corpus. No paid model."""

    corpus = Path(__file__).resolve().parent / "retrieval" / "corpus"
    queries = json.loads((corpus.parent / "queries.json").read_text(encoding="utf-8"))
    documents = [
        (path.name, path.read_text(encoding="utf-8")) for path in sorted(corpus.glob("*.py"))
    ]
    settings = _settings()
    store = _open_store(settings)
    index_paths(store, "retrieval-eval", documents)
    hits = 0
    for item in queries:
        ranked = search(store, "retrieval-eval", str(item["query"]), 5)
        relevant = {str(path) for path in item["relevant"]}
        if relevant & set(ranked):
            hits += 1
    score = hits / len(queries)
    payload = {
        "schema": "conductor.retrieval.recall/v1",
        "k": 5,
        "queries": len(queries),
        "recall_at_5": score,
        "embedder": "local-hash-dim-32",
    }
    out = Path("results")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "retrieval-recall.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    typer.echo(f"recall@5 {score:.3f} over {len(queries)} queries")
    typer.echo(f"json: {path}")


@eval_app.command("compare")
def eval_compare(
    baseline: Annotated[str, typer.Argument(help="Baseline JSON or an earlier eval result.")],
    current: Annotated[str, typer.Argument(help="Eval result JSON to check against the baseline.")],
    significance: Annotated[
        bool,
        typer.Option(
            "--significance",
            help="Fail only on a paired bootstrap 95% CI that excludes zero. Ceilings still apply.",
        ),
    ] = False,
) -> None:
    """Print a diff and exit 1 if the current result regresses.

    A regression is a previously passing task with fewer successes, a drop in
    the solved count, or a billed-dollar or model-token total over the
    baseline ceiling. New passes are printed and do not fail the command.
    """

    baseline_path = Path(baseline)
    current_path = Path(current)
    if not baseline_path.is_file():
        raise _fail(f"no baseline at {baseline}")
    if not current_path.is_file():
        raise _fail(f"no eval result at {current}")
    try:
        report = compare_files(baseline_path, current_path, significance=significance)
    except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(report.render())
    if not report.ok:
        raise typer.Exit(code=1)


@eval_app.command("baseline")
def eval_baseline(
    path: Annotated[str, typer.Argument(help="Eval result JSON to freeze as a baseline.")],
    output: Annotated[
        str,
        typer.Option("--output", help="Where to write the baseline JSON."),
    ] = "evals/baseline.json",
) -> None:
    """Write a stable baseline from one eval result.

    The file keeps per-task successes and the billed-dollar and model-token
    ceilings. It drops wall time and run ids, which change on every machine.
    Review the diff before committing it. CI fails when a later run falls
    below this file.
    """

    source = Path(path)
    if not source.is_file():
        raise _fail(f"no eval result at {path}")
    destination = Path(output)
    try:
        document = write_baseline(source, destination)
    except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
        raise _fail(str(exc)) from exc
    solved = document["solved"]
    ceilings = document["ceilings"]
    typer.echo(
        f"wrote {destination}  solved {solved}  "
        f"billed ceiling ${ceilings['billed_cost_usd']}  "
        f"model tokens ceiling {ceilings['model_tokens']}"
    )


@eval_app.command("report")
def eval_report(
    path: Annotated[str, typer.Argument(help="Path to an eval JSON file.")],
) -> None:
    """Print the markdown table for one eval JSON file."""

    file_path = Path(path)
    if not file_path.is_file():
        raise _fail(f"no eval result at {path}")
    try:
        typer.echo(render_markdown(load_result(file_path)))
    except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
        raise _fail(str(exc)) from exc


@eval_app.command("show")
def eval_show(
    path: Annotated[str, typer.Argument(help="Path to an eval JSON file.")],
    task: Annotated[
        str | None,
        typer.Option("--task", help="Only this task id. Default: every task in the file."),
    ] = None,
) -> None:
    """Print run ids, checker reasons, and tool observations for an eval file.

    Observations saved in the file are printed in full. When the file is from
    an older run, the command reads the same run ids from Postgres and prints
    those observations instead.
    """

    file_path = Path(path)
    if not file_path.is_file():
        raise _fail(f"no eval result at {path}")
    try:
        result = load_result(file_path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    _attach_logged_observations(result)
    typer.echo(render_trace(result, task))


def _attach_logged_observations(result: dict[str, Any]) -> None:
    needed = False
    for task in result.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            if attempt.get("run_id") and not attempt.get("observations"):
                needed = True
    if not needed:
        return
    try:
        store = _open_store(_settings())
    except (psycopg.OperationalError, ConfigError, OSError):
        return
    for task in result.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            if attempt.get("observations") or not attempt.get("run_id"):
                continue
            try:
                events = store.load_events(UUID(str(attempt["run_id"])))
            except (psycopg.OperationalError, ValueError):
                continue
            rows = []
            for event in events:
                if event.type is not EventType.OBSERVATION:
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
            if rows:
                attempt["observations"] = rows


def format_timeline(state: RunState, events: list[Event]) -> str:
    billed = state.usage.input_tokens + state.usage.output_tokens
    lines = [
        f"run_id: {state.run_id}",
        f"status: {state.status}",
        f"task: {state.task}",
        f"provider: {state.provider}  model: {state.model}",
        (
            f"usage: {state.usage.model_calls} model calls, "
            f"{billed} billed tokens, "
            f"${state.usage.estimated_cost_usd:.6f}, "
            f"{state.usage.active_ms / 1000:.3f}s active"
        ),
    ]
    if state.final_answer is not None:
        lines.append(f"answer: {state.final_answer}")
    if state.budget_reason:
        lines.append(f"budget: {state.budget_reason}")
    if state.error:
        lines.append(f"error: {state.error}")
    lines.append("")
    for event in events:
        lines.append(f"{event.seq:>4}  {event.type.value:<16}  {_detail(event)}")
    if state.status == "running" and state.run_id:
        lines.append("")
        lines.append(f"resume with: conductor resume {state.run_id}")
    return "\n".join(lines)


def _detail(event: Event) -> str:
    payload = event.payload
    if event.type is EventType.RUN_STARTED:
        return _clip(str(payload.get("task") or ""))
    if event.type is EventType.MODEL_REQUESTED:
        return f"step={payload.get('step')} model={payload.get('model')}"
    if event.type is EventType.MODEL_RESPONDED:
        calls = payload.get("tool_calls") or []
        names = ",".join(str(call.get("name")) for call in calls) or "answer"
        cached = " cached" if payload.get("cached") else ""
        cost = (payload.get("usage") or {}).get("estimated_cost_usd", "0")
        return f"step={payload.get('step')} {names}{cached} ${cost}"
    if event.type is EventType.TOOL_CALLED:
        return _clip(f"{payload.get('name')} {_arg_summary(payload.get('arguments') or {})}")
    if event.type is EventType.OBSERVATION:
        flag = "error" if payload.get("is_error") else "ok"
        return _clip(f"{flag} {payload.get('output') or ''}")
    if event.type is EventType.BUDGET_EXCEEDED:
        return str(payload.get("reason") or "")
    if event.type is EventType.RUN_COMPLETED:
        return _clip(str(payload.get("answer") or ""))
    if event.type is EventType.RUN_FAILED:
        return _clip(str(payload.get("error") or ""))
    return ""


def _arg_summary(arguments: object) -> str:
    if not isinstance(arguments, dict):
        return ""
    if "command" in arguments:
        return str(arguments["command"])
    if "path" in arguments:
        operation = arguments.get("operation", "file")
        return f"{operation} {arguments['path']}"
    if "url" in arguments:
        return f"{arguments.get('method', 'GET')} {arguments['url']}"
    return ""


def _clip(text: str, limit: int = 120) -> str:
    flattened = " ".join(text.split())
    if len(flattened) <= limit:
        return flattened
    return flattened[: limit - 3] + "..."


def _settings(
    *,
    provider: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
    max_dollars: float | None = None,
    max_tokens: int | None = None,
    max_wall_seconds: float | None = None,
    sandbox: str | None = None,
    fallback: str | None = None,
    mcp: str | None = None,
    base_url: str | None = None,
    retries: int | None = None,
    price_in: float | None = None,
    price_out: float | None = None,
    response_schema: str | None = None,
    sandbox_runtime: str | None = None,
    allow_hosts: list[str] | None = None,
    browser: bool | None = None,
) -> Settings:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    if provider is not None:
        name = provider.strip().lower()
        if name not in PROVIDERS:
            raise _fail(f"--provider must be one of {', '.join(sorted(PROVIDERS))}")
        settings = replace(settings, provider=name)
    if model is not None:
        # --model PROVIDER:MODEL names both. A bare id keeps the provider.
        named, model_id = split_model(model)
        if named is not None and provider is not None and named != settings.provider:
            raise _fail(f"--provider {settings.provider} disagrees with --model {model}")
        settings = replace(settings, model=model_id, provider=named or settings.provider)
    if base_url is not None:
        settings = replace(settings, base_url=base_url.strip())
    if retries is not None:
        if retries < 1:
            raise _fail("--retries must be >= 1")
        settings = replace(settings, retry_attempts=retries)
    if price_in is not None:
        settings = replace(settings, price_in=Decimal(str(price_in)))
    if price_out is not None:
        settings = replace(settings, price_out=Decimal(str(price_out)))
    if response_schema is not None:
        settings = replace(settings, response_schema=_load_schema(response_schema))
    if sandbox_runtime is not None:
        if sandbox_runtime not in {"docker", "gvisor"}:
            raise _fail("--sandbox-runtime must be docker or gvisor")
        settings = replace(settings, sandbox_runtime=sandbox_runtime)
    if allow_hosts:
        try:
            settings = replace(
                settings, allow_hosts=parse_hosts([*settings.allow_hosts, *allow_hosts])
            )
        except ConfigError as exc:
            raise _fail(str(exc)) from exc
    if browser is not None:
        settings = replace(settings, sandbox_browser=browser)
    if max_steps is not None:
        settings = replace(settings, max_steps=max_steps)
    if max_dollars is not None:
        settings = replace(settings, max_dollars=Decimal(str(max_dollars)))
    if max_tokens is not None:
        settings = replace(settings, max_tokens=max_tokens)
    if max_wall_seconds is not None:
        settings = replace(settings, max_wall_seconds=max_wall_seconds)
    if sandbox is not None:
        settings = replace(settings, sandbox=sandbox.strip().lower())
    if fallback is not None:
        settings = replace(settings, fallback=fallback.strip())
    if mcp is not None:
        settings = replace(settings, mcp_command=mcp.strip())
    return settings


def _load_schema(path: str) -> dict[str, Any]:
    try:
        schema = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _fail(f"--response-schema {path}: {exc}") from exc
    if not isinstance(schema, dict):
        raise _fail(f"--response-schema {path} must hold a JSON object")
    try:
        validate_schema(schema)
    except ValueError as exc:
        raise _fail(str(exc)) from exc
    return schema


def _check_runnable(settings: Settings) -> None:
    try:
        check_runnable(settings)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc


def _open_store(settings: Settings) -> Store:
    store = Store(settings.database_url)
    try:
        store.migrate()
    except psycopg.OperationalError as exc:
        raise _fail(
            "could not reach Postgres at DATABASE_URL. "
            "Start it with `docker compose up -d --wait` and check the URL. "
            f"({exc})"
        ) from exc
    return store


def _migrate() -> None:
    settings = _settings()
    store = _open_store(settings)
    applied = store.migrate()
    if applied:
        typer.echo("applied " + ", ".join(applied))
    else:
        typer.echo("database is up to date")


_CRASH_POINTS = {
    "model": "provider returned, model events are not committed",
    "model-responded": "ModelRequested and ModelResponded are committed",
    "tool": "tool ran, ToolCalled and Observation are not committed",
    "observation": "observation is committed",
}


def _crash_hooks(crash_after: str | None) -> LoopHooks | None:
    if crash_after is None:
        return None
    point = crash_after.strip().lower()
    if point not in _CRASH_POINTS:
        names = ", ".join(_CRASH_POINTS)
        raise _fail(f"--crash-after must be one of {names}")
    message = _CRASH_POINTS[point]

    def _after_model(_response: object) -> None:
        if point == "model":
            raise CrashRequested(message)

    def _before_observation() -> None:
        if point == "tool":
            raise CrashRequested(message)

    def _after_events(events: Sequence[Event]) -> None:
        kinds = {event.type for event in events}
        if point == "model-responded" and EventType.MODEL_RESPONDED in kinds:
            raise CrashRequested(message)
        if point == "observation" and EventType.OBSERVATION in kinds:
            raise CrashRequested(message)

    return LoopHooks(
        after_model_call=_after_model,
        before_observation_commit=_before_observation,
        after_events=_after_events,
    )


def _emit_crash(store: Store, exc: CrashRequested) -> None:
    typer.echo(f"crashed on purpose: {exc}")
    if exc.run_id is None:
        typer.echo(str(exc))
        return
    events = store.load_events(exc.run_id)
    typer.echo(format_timeline(fold(events), events))


def _parse_run_id(raw: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise _fail(f"run id must be a UUID, got {raw!r}") from exc


def _emit(store: Store, state: RunState) -> None:
    if state.run_id is None:
        typer.echo(f"status: {state.status}")
        return
    events = store.load_events(UUID(state.run_id))
    typer.echo(format_timeline(state, events))


def _exit_code(state: RunState) -> int:
    if state.status == "completed":
        return 0
    if state.status == "budget_exceeded":
        return 2
    return 1


def _fail(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code=1)


if __name__ == "__main__":
    main()
