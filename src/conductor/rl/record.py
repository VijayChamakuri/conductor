"""Record RL episodes in the event log, and their rewards next to it (ADR 0015).

An episode is one prompt and one completion. It is written as an ordinary,
already-finished run: RunStarted, ModelRequested, ModelResponded,
RunCompleted. The viewer, `conductor show`, and `conductor diff` read it
like any other run. The reward and its detail go to `rl_rewards`, keyed by
the run id, which is what `export` joins on.

Postgres JSON cannot hold U+0000, and a sampled completion can contain
it, so the recorded text has each NUL replaced with U+FFFD. The reward is
scored on the original completion before it is recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from conductor.config import Settings
from conductor.events import EventType
from conductor.loop import prepare_run
from conductor.rl.gym import Task
from conductor.rl.reward import Reward
from conductor.store import NewEvent, Store

EPISODE_SYSTEM = "Single-turn RL episode (ADR 0015): one completion for one gym task."


@dataclass(frozen=True)
class Episode:
    task: Task
    completion: str
    prompt_tokens: int
    completion_tokens: int
    provider: str
    model: str
    adapter: str | None
    phase: str
    label: str


def record(
    store: Store, settings: Settings, episode: Episode, reward: Reward, git_sha: str
) -> UUID:
    run_settings = replace(
        settings,
        provider=episode.provider,
        model=episode.model,
        workspace_root=Path(settings.workspace_root) / "rl",
        max_dollars=Decimal("0"),
        max_steps=1,
        cache_enabled=False,
        response_schema=None,
        price_in=None,
        price_out=None,
    )
    completion = episode.completion.replace("\x00", "\ufffd")
    run_id = prepare_run(
        store=store, task=episode.task.prompt, settings=run_settings, system_prompt=EPISODE_SYSTEM
    )
    store.append_many(
        run_id,
        [
            NewEvent(
                type=EventType.MODEL_REQUESTED,
                payload={
                    "step": 1,
                    "model": episode.model,
                    "provider": episode.provider,
                    "cache_key": "",
                },
            ),
            NewEvent(
                type=EventType.MODEL_RESPONDED,
                payload={
                    "step": 1,
                    "content": completion,
                    "tool_calls": [],
                    "raw_content": [],
                    "usage": {
                        "input_tokens": episode.prompt_tokens,
                        "output_tokens": episode.completion_tokens,
                        "estimated_cost_usd": "0",
                    },
                    "model": episode.model,
                    "provider": episode.provider,
                    "fallback_from": None,
                    "cached": False,
                    "duration_ms": 0,
                    "stop_reason": None,
                    "attempts": 1,
                    "repaired": False,
                },
            ),
            NewEvent(type=EventType.RUN_COMPLETED, payload={"answer": completion}),
        ],
    )
    with store._connection() as conn:
        conn.execute(
            """
            INSERT INTO rl_rewards (run_id, task_id, split, phase, label, model, adapter,
                reward, correct, format_ok, passed, cases, detail, git_sha)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                episode.task.id,
                episode.task.split,
                episode.phase,
                episode.label,
                episode.model,
                episode.adapter,
                reward.total,
                reward.correct,
                reward.format_ok,
                reward.passed,
                reward.cases,
                reward.detail,
                git_sha,
            ),
        )
    return run_id
