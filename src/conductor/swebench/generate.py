"""Local generation and durable benchmark queue. Grading is a separate x86 step."""

from __future__ import annotations

import fcntl
import json
import os
import random
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5

from conductor import runqueue
from conductor.config import Settings, dotenv_values
from conductor.fold import fold
from conductor.loop import prepare_run
from conductor.messages import ToolSpec
from conductor.models.base import ModelProvider
from conductor.models.gemini import GeminiProvider
from conductor.models.quota import Quota, QuotaLimiter, utcnow
from conductor.models.retry import RetryingProvider, RetryPolicy
from conductor.models.router import build_adapter
from conductor.store import Store
from conductor.swebench.estimate import (
    RETRIES,
    RUN_CAP,
    STEPS,
    TRIAL_SEEDS,
    check_cap,
    estimate_subset,
)
from conductor.swebench.requests import (
    GEMINI_LIST_INPUT,
    GEMINI_LIST_OUTPUT,
    MeteredProvider,
    RequestLedger,
)
from conductor.swebench.subset import (
    DATASET,
    REVISION,
    SPLIT,
    PinnedInstance,
    load_dataset,
    load_pinned,
)
from conductor.tools.base import ToolContext, ToolResult
from conductor.worker import Worker, WorkerOptions


@dataclass(frozen=True)
class Generation:
    provider: str
    instances: int
    seeds: int
    cap: Decimal
    quota: Quota
    smoke: bool = False
    context: tuple[str, ...] = ()

    @property
    def plan(self) -> dict[str, Any]:
        plan = estimate_subset(
            self.provider,
            instances=self.instances,
            seeds=self.seeds,
            quota=self.quota,
            steps=1 if self.smoke else STEPS,
            retries=1 if self.smoke else RETRIES,
        )
        check_cap(plan, self.cap)
        if self.smoke and (
            self.provider != "gemini" or self.instances != 1 or self.seeds != 1 or not self.context
        ):
            raise ValueError("--smoke requires Gemini, one instance, one seed, and source context")
        if not self.smoke and self.context:
            raise ValueError("--context is only used for the single-request wiring smoke")
        return plan


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def _write(path: Path, text: str) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def write_json(path: Path, data: object) -> None:
    _write(path, json.dumps(data, indent=2, default=_json_default) + "\n")


def _git(*args: str, cwd: Path | None = None, timeout: int = 300) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode:
        raise ValueError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout.decode("utf-8", errors="replace")


def _checkout(workspace: Path, repo: Path, instance: PinnedInstance) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    if not (repo / "HEAD").exists():
        _git("init", "--bare", str(repo))
    _git(
        f"--git-dir={repo}",
        "fetch",
        "--depth=1",
        "--no-tags",
        f"https://github.com/{instance.repo}.git",
        instance.base_commit,
    )
    _git(
        f"--git-dir={repo}",
        f"--work-tree={workspace}",
        "-c",
        "core.bare=false",
        "checkout",
        "--force",
        "--detach",
        instance.base_commit,
    )


def _patch(workspace: Path, repo: Path, base_commit: str) -> str:
    git_options = (f"--git-dir={repo}", f"--work-tree={workspace}", "-c", "core.bare=false")
    _git(*git_options, "add", "--all", cwd=workspace)
    return _git(
        *git_options,
        "diff",
        "--cached",
        "--no-ext-diff",
        "--no-textconv",
        "--binary",
        base_commit,
        "--",
        cwd=workspace,
    )


def _smoke_prompt(issue: str, context: tuple[str, ...], repo: Path, commit: str) -> str:
    snippets = []
    for path in context:
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("smoke context must be a repository-relative path")
        text = _git(f"--git-dir={repo}", "show", f"{commit}:{path}")
        snippets.append(f"--- {path} ---\n{text}")
    source = "\n".join(snippets)
    if len(source.encode("utf-8")) > 35_000:
        raise ValueError("smoke source context must be at most 35 KB")
    return (
        f"{issue}\n\nBase checkout source follows.\n{source}"
        "\nReturn only a unified Git diff with accurate hunk line counts and a diff --git line."
    )


class NoTools:
    def specs(self) -> tuple[ToolSpec, ...]:
        return ()

    def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult(output="tools are unavailable for the wiring smoke", is_error=True)


def _model(
    store: Store,
    settings: Settings,
    config: Generation,
    seed: int,
    run_id: UUID,
) -> ModelProvider:
    if config.provider == "gemini":
        if not settings.gemini_api_key:
            raise ValueError("GEMINI_API_KEY is missing from .env")
        limiter = QuotaLimiter(store, "gemini", settings.model, config.quota)
        adapter: ModelProvider = GeminiProvider(
            api_key=settings.gemini_api_key,
            limiter=limiter,
            seed=seed,
        )
    else:
        adapter = build_adapter(settings, config.provider)
    allowed = 1 if config.smoke else STEPS * RETRIES
    return RetryingProvider(
        MeteredProvider(adapter, RequestLedger(store, run_id), allowed),
        RetryPolicy(max_attempts=1 if config.smoke else RETRIES),
    )


def _actual_usage(store: Store, run_id: UUID, provider: str) -> dict[str, Any]:
    requests = RequestLedger(store, run_id).results()
    reported = sum((row["cost_usd"] or Decimal(0) for row in requests), Decimal(0))
    unknown = sum((row["ceiling_usd"] for row in requests if row["cost_usd"] is None), Decimal(0))
    equivalent = None
    if provider == "gemini" and all(row["status"] in {"reported", "rejected"} for row in requests):
        equivalent = (
            sum((row["input_tokens"] or 0) for row in requests) * GEMINI_LIST_INPUT
            + sum((row["output_tokens"] or 0) for row in requests) * GEMINI_LIST_OUTPUT
        ) / Decimal(1_000_000)
    return {
        "model_calls": len(requests),
        "requests": requests,
        "cost_usd": reported,
        "unreported_cost_ceiling_usd": unknown,
        "list_price_equivalent_usd": equivalent,
    }


def _safe_patch(patch: str, settings: Settings) -> str:
    keys = (settings.gemini_api_key, settings.anthropic_api_key)
    if any(key and key in patch for key in keys):
        raise ValueError("prediction contained a credential and was withheld")
    return patch


def _prepare_attempt(
    store: Store,
    settings: Settings,
    config: Generation,
    row: dict[str, Any],
    instance: PinnedInstance,
    run_id: UUID,
) -> tuple[Path, Path]:
    workspace = settings.workspace_root / str(run_id)
    repo = settings.workspace_root / f"{run_id}.git"
    if store.get_run(run_id) is None:
        _checkout(workspace, repo, instance)
        issue = str(row["problem_statement"])
        task = (
            _smoke_prompt(issue, config.context, repo, instance.base_commit)
            if config.smoke
            else f"Fix this issue in the checked-out repository using the tools.\n\n{issue}"
        )
        if config.smoke:
            prepare_run(
                store=store,
                task=task,
                settings=settings,
                run_id=run_id,
                system_prompt="You write small, apply-ready patches for Python repositories.",
            )
        else:
            prepare_run(store=store, task=task, settings=settings, run_id=run_id)
    if not workspace.is_dir() or not (repo / "HEAD").is_file():
        raise ValueError(f"missing workspace for resumable run {run_id}")
    if not runqueue.jobs_for_run(store, run_id):
        runqueue.enqueue_run(store, run_id, kind="eval")
    return workspace, repo


def _attempt(
    store: Store,
    settings: Settings,
    config: Generation,
    seed: int,
    instance: PinnedInstance,
    row: dict[str, Any],
    run_id: UUID,
) -> dict[str, Any] | datetime | None:
    workspace, repo = _prepare_attempt(store, settings, config, row, instance, run_id)
    owner = f"swebench-{uuid4().hex}"
    runqueue.recover_eval(store, run_id)
    job = runqueue.claim(store, owner, 30, kind="eval", run_id=run_id)
    if job is not None:
        worker = Worker(
            store,
            settings,
            WorkerOptions(owner),
            executor=NoTools() if config.smoke else None,
        )
        worker.run_eval_job(job, _model(store, settings, config, seed, run_id))

    jobs = runqueue.jobs_for_run(store, run_id)
    current = jobs[-1]
    if current["state"] == "queued" and isinstance(resume_at := current["not_before"], datetime):
        return resume_at
    if current["state"] in {"queued", "running"}:
        return None
    events = store.load_events(run_id)
    state = fold(events)
    first, last = events[0].created_at, events[-1].created_at
    assert first is not None and last is not None
    patch = (
        state.final_answer or "" if config.smoke else _patch(workspace, repo, instance.base_commit)
    )
    if config.smoke:
        if "diff --git " in patch:
            patch = patch[patch.index("diff --git ") :].split("\n```", 1)[0].rstrip() + "\n"
        else:
            patch = ""
    return {
        "instance_id": instance.instance_id,
        "run_id": str(run_id),
        "seed": seed,
        "started_at": first,
        "finished_at": last,
        "status": state.status if state.status != "running" else current["state"],
        "wall_seconds": (last - first).total_seconds(),
        "model_patch": _safe_patch(patch, settings),
        **_actual_usage(store, run_id, config.provider),
    }


def _settings_for_generation(base: Settings, config: Generation, plan: dict[str, Any]) -> Settings:
    env = dotenv_values(Path(".env"))
    key_name = "GEMINI_API_KEY" if config.provider == "gemini" else "ANTHROPIC_API_KEY"
    if not env.get(key_name):
        raise ValueError(f"{key_name} is missing from .env")
    return replace(
        base,
        provider=config.provider,
        model=plan["model"],
        sandbox="docker",
        sandbox_allow="",
        allow_hosts=(),
        sandbox_network="",
        sandbox_browser=False,
        mcp_command="",
        sandbox_runtime="docker",
        max_dollars=RUN_CAP,
        max_wall_seconds=120,
        max_tokens=50_000,
        max_steps=plan["max_steps"],
        max_output_tokens=4096 if config.smoke else 1024,
        fallback="",
        temperature=0,
        thinking="disabled",
        effort="low",
        response_schema=None,
        cache_enabled=True,
        price_in=Decimal(0) if config.provider == "gemini" else None,
        price_out=Decimal(0) if config.provider == "gemini" else None,
        base_url="",
        workspace_root=base.workspace_root.resolve(),
        gemini_api_key=env.get("GEMINI_API_KEY"),
        anthropic_api_key=env.get("ANTHROPIC_API_KEY"),
    )


def generate(
    base: Settings, config: Generation, output: Path, *, wait: bool, say: Callable[[str], None]
) -> bool:
    plan = config.plan
    settings = _settings_for_generation(base, config, plan)
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _generate(settings, config, output, plan, wait=wait, say=say)


def _generate(
    settings: Settings,
    config: Generation,
    output: Path,
    plan: dict[str, Any],
    *,
    wait: bool,
    say: Callable[[str], None],
) -> bool:
    pinned = load_pinned()[: config.instances]
    rows = {row["instance_id"]: row for row in load_dataset()}
    for instance in pinned:
        row = rows[instance.instance_id]
        if (row["repo"], row["base_commit"]) != (instance.repo, instance.base_commit):
            raise ValueError("pinned dataset checkout metadata mismatch")
    if config.smoke and any((output / "seed-1").glob("predictions.jsonl")):
        say("Smoke predictions already exist.")
        return True
    manifest = output / "campaign.json"
    inputs = json.loads(json.dumps(asdict(config), default=_json_default))
    if manifest.exists():
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        if meta["config"] != inputs or meta["dataset_revision"] != REVISION:
            raise ValueError("campaign parameters changed; resume with the original options")
    else:
        meta = {
            "campaign_id": str(uuid4()),
            "git_sha": _git("rev-parse", "HEAD").strip(),
            "dataset": DATASET,
            "dataset_revision": REVISION,
            "split": SPLIT,
            "model": plan["model"],
            "config": inputs,
            "started_at": utcnow().isoformat(),
        }
        write_json(manifest, meta)
    store = Store(settings.database_url)
    store.migrate()
    namespace = UUID(meta["campaign_id"])
    for seed in TRIAL_SEEDS[: config.seeds]:
        directory = output / f"seed-{seed}"
        directory.mkdir(exist_ok=True)
        existing = directory / "generation.json"
        attempts = (
            json.loads(existing.read_text(encoding="utf-8"))["attempts"]
            if existing.exists()
            else []
        )
        done = {item["instance_id"] for item in attempts}
        queue = list(pinned)
        random.Random(seed).shuffle(queue)
        for instance in queue:
            if instance.instance_id in done:
                continue
            run_id = uuid5(namespace, f"{seed}:{instance.instance_id}")
            trial = replace(settings, cache_salt=str(run_id))
            while True:
                result = _attempt(
                    store, trial, config, seed, instance, rows[instance.instance_id], run_id
                )
                if isinstance(result, dict):
                    attempts.append(result)
                    write_json(existing, {**meta, "seed": seed, "attempts": attempts})
                    say(
                        f"seed {seed} · {instance.instance_id} · "
                        f"{result['model_calls']} model calls"
                    )
                    break
                if isinstance(result, datetime):
                    say(f"Daily quota exhausted. Job is queued for {result.isoformat()}.")
                    if not wait:
                        return False
                    time.sleep(max(0.1, min(60, (result - utcnow()).total_seconds())))
                else:
                    time.sleep(1)
        predictions = [
            {
                "instance_id": attempt["instance_id"],
                "model_name_or_path": plan["model"],
                "model_patch": attempt["model_patch"],
            }
            for attempt in attempts
        ]
        _write(
            directory / "predictions.jsonl", "".join(json.dumps(row) + "\n" for row in predictions)
        )
        say(f"predictions: {directory / 'predictions.jsonl'}")
    return True
