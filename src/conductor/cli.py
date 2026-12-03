"""Command line.

`run` starts a task. `resume` continues a run from the last committed event.
`show` prints the log. `db init` (and `db migrate`) apply the SQL files.

Exit codes: 0 when the run completed, 2 when a budget cap stopped it, 1 for
a failed run or a usage error. The distinction is so a shell script can tell
"the agent finished" from "the cap saved the account".
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Annotated
from uuid import UUID

import psycopg
import typer

from conductor import __version__
from conductor.config import ConfigError, Settings, load_dotenv
from conductor.events import Event, EventType
from conductor.fold import RunState, fold
from conductor.loop import continue_run, start_run
from conductor.models.router import build_provider
from conductor.store import RunNotFound, Store
from conductor.tools.executor import LocalExecutor

app = typer.Typer(add_completion=False, no_args_is_help=True)
db_app = typer.Typer(add_completion=False, no_args_is_help=True, help="Apply SQL migrations.")
app.add_typer(db_app, name="db")


def main() -> None:
    # Shell variables win over .env so a one-off command can override a file.
    load_dotenv(Path.cwd() / ".env")
    app()


@app.callback()
def _root() -> None:
    """Durable runtime for LLM agents."""


@app.command()
def version() -> None:
    """Print the Conductor version."""

    typer.echo(__version__)


@app.command()
def run(
    task: Annotated[str, typer.Argument(help="What the agent should do.")],
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="anthropic, openai, groq, ollama, gemini, or fake."),
    ] = None,
    model: Annotated[str | None, typer.Option("--model", help="Model id for the provider.")] = None,
    max_steps: Annotated[int | None, typer.Option("--max-steps")] = None,
    max_dollars: Annotated[float | None, typer.Option("--max-dollars")] = None,
    max_tokens: Annotated[int | None, typer.Option("--max-tokens")] = None,
    max_wall_seconds: Annotated[float | None, typer.Option("--max-wall-seconds")] = None,
) -> None:
    """Start a new run and drive it until it stops."""

    settings = _settings(
        provider=provider,
        model=model,
        max_steps=max_steps,
        max_dollars=max_dollars,
        max_tokens=max_tokens,
        max_wall_seconds=max_wall_seconds,
    )
    store = _open_store(settings)
    try:
        built = build_provider(settings)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    try:
        state = start_run(
            store=store,
            provider=built,
            executor=LocalExecutor(),
            task=task,
            settings=settings,
        )
    except psycopg.OperationalError as exc:
        raise _fail(f"could not reach Postgres: {exc}") from exc
    finally:
        _close(built)
    _emit(store, state)
    raise typer.Exit(_exit_code(state))


@app.command()
def resume(
    run_id: Annotated[
        str, typer.Argument(help="Run UUID from `conductor run` or `conductor show`.")
    ],
) -> None:
    """Continue a run from the last committed event."""

    settings = _settings()
    parsed = _parse_run_id(run_id)
    store = _open_store(settings)
    try:
        header = store.get_run(parsed)
    except psycopg.OperationalError as exc:
        raise _fail(f"could not reach Postgres: {exc}") from exc
    if header is None:
        raise _fail(f"no run with id {parsed}")
    state = fold(store.load_events(parsed))
    if state.status == "idle":
        raise _fail(f"run {parsed} has no RunStarted event")
    resumed = replace(
        settings,
        provider=state.provider or settings.provider,
        model=state.model or settings.model,
    )
    try:
        built = build_provider(resumed, provider=resumed.provider, model=resumed.model)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    try:
        finished = continue_run(
            parsed,
            store=store,
            provider=built,
            executor=LocalExecutor(),
        )
    except RunNotFound as exc:
        raise _fail(str(exc)) from exc
    finally:
        _close(built)
    _emit(store, finished)
    raise typer.Exit(_exit_code(finished))


@app.command()
def show(
    run_id: Annotated[str, typer.Argument(help="Run UUID.")],
) -> None:
    """Print the event timeline for a run."""

    settings = _settings()
    parsed = _parse_run_id(run_id)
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


@db_app.command("init")
def db_init() -> None:
    """Create tables and apply pending migrations."""

    _migrate()


@db_app.command("migrate")
def db_migrate() -> None:
    """Apply pending migrations. Same as `db init`."""

    _migrate()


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
) -> Settings:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    if provider is not None:
        settings = replace(settings, provider=provider.strip().lower())
    if model is not None:
        settings = replace(settings, model=model)
    if max_steps is not None:
        settings = replace(settings, max_steps=max_steps)
    if max_dollars is not None:
        settings = replace(settings, max_dollars=Decimal(str(max_dollars)))
    if max_tokens is not None:
        settings = replace(settings, max_tokens=max_tokens)
    if max_wall_seconds is not None:
        settings = replace(settings, max_wall_seconds=max_wall_seconds)
    return settings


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


def _close(provider: object) -> None:
    closer = getattr(provider, "close", None)
    if callable(closer):
        closer()


if __name__ == "__main__":
    main()
