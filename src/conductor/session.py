"""Drive an existing run: the code `conductor resume --direct` and the worker share.

A run's provider, model, sandbox, cache salt, fallback, and MCP command come
from its own log and header, not from the process that picks it up. API keys
come from this process's environment. Neither is stored on the run.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from conductor.config import Settings, parse_hosts
from conductor.fold import RunState, fold
from conductor.loop import LoopHooks, continue_run
from conductor.mcp.executor import McpToolExecutor
from conductor.mcp.stdio import McpStdioClient
from conductor.models.base import ModelProvider
from conductor.models.router import build_provider
from conductor.retrieval.tool import SearchExecutor
from conductor.sandbox.factory import build_executor
from conductor.store import RunNotFound, Store
from conductor.tools.executor import ToolExecutor


class RunNotStarted(Exception):
    pass


def open_executor(settings: Settings, store: Store) -> ToolExecutor:
    inner: ToolExecutor = build_executor(settings)
    command = settings.mcp_command.strip()
    if command:
        argv = shlex.split(command)
        client = McpStdioClient(argv)
        inner = McpToolExecutor(inner, client)
    return SearchExecutor(inner, store)


def with_saved_run(settings: Settings, header: dict[str, Any]) -> Settings:
    """Resume with the sandbox and cache salt the run started with."""

    config = header.get("config")
    if isinstance(config, str):
        config = json.loads(config)
    if not isinstance(config, dict):
        return settings
    return replace(
        settings,
        sandbox=str(config.get("sandbox") or settings.sandbox),
        sandbox_allow=str(config.get("sandbox_allow") or ""),
        cache_salt=str(config.get("cache_salt") or ""),
        fallback=str(config.get("fallback") or ""),
        mcp_command=str(config.get("mcp_command") or ""),
        retry_attempts=int(config.get("retry_attempts") or settings.retry_attempts),
        sandbox_runtime=str(config.get("sandbox_runtime") or settings.sandbox_runtime),
        allow_hosts=parse_hosts(config.get("allow_hosts") or []),
        sandbox_timeout=float(config.get("sandbox_timeout") or settings.sandbox_timeout),
        sandbox_browser=bool(config.get("sandbox_browser", settings.sandbox_browser)),
    )


def settings_for_run(store: Store, run_id: UUID, base: Settings) -> tuple[Settings, RunState]:
    """Raise RunNotFound or RunNotStarted. Otherwise the settings to resume with."""

    header = store.get_run(run_id)
    if header is None:
        raise RunNotFound(str(run_id))
    state = fold(store.load_events(run_id))
    if state.status == "idle":
        raise RunNotStarted(f"run {run_id} has no RunStarted event")
    resumed = with_saved_run(base, header)
    price = state.price or {}
    resumed = replace(
        resumed,
        provider=state.provider or resumed.provider,
        model=state.model or resumed.model,
        base_url=state.base_url or resumed.base_url,
        price_in=Decimal(price["input_per_million"]) if price else resumed.price_in,
        price_out=Decimal(price["output_per_million"]) if price else resumed.price_out,
        response_schema=state.response_schema,
    )
    return resumed, state


def drive_run(
    store: Store,
    run_id: UUID,
    base: Settings,
    *,
    hooks: LoopHooks | None = None,
    executor: ToolExecutor | None = None,
    provider: ModelProvider | None = None,
) -> RunState:
    """Continue a run until it stops, the hooks stop it, or it raises.

    The API does not touch the filesystem, so a run it created has no
    workspace yet. It is made here, where the tools will use it.
    `executor` is a test seam; the caller keeps ownership of one passed in.
    """

    resumed, state = settings_for_run(store, run_id, base)
    if state.workspace:
        Path(state.workspace).mkdir(parents=True, exist_ok=True)
    built = provider if provider is not None else build_provider(resumed)
    try:
        tools = executor if executor is not None else open_executor(resumed, store)
    except BaseException:
        close_resource(built)
        raise
    try:
        return continue_run(run_id, store=store, provider=built, executor=tools, hooks=hooks)
    finally:
        close_resource(built)
        if executor is None:
            close_resource(tools)


def close_resource(resource: object) -> None:
    closer = getattr(resource, "close", None)
    if callable(closer):
        closer()
