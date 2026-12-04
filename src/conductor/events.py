"""Typed events. The log is the run.

Payloads are plain JSON so the database does not need a column per field and
a future reader (the trace viewer, replay mode) can decode them without this
package's internals. The type string is still closed: the store rejects
anything outside `EventType`.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from conductor.canonical import canonical_json


class EventType(StrEnum):
    RUN_STARTED = "RunStarted"
    MODEL_REQUESTED = "ModelRequested"
    MODEL_RESPONDED = "ModelResponded"
    TOOL_CALLED = "ToolCalled"
    OBSERVATION = "Observation"
    BUDGET_EXCEEDED = "BudgetExceeded"
    RUN_COMPLETED = "RunCompleted"
    RUN_FAILED = "RunFailed"


TERMINAL_EVENT_TYPES: frozenset[EventType] = frozenset(
    {
        EventType.BUDGET_EXCEEDED,
        EventType.RUN_COMPLETED,
        EventType.RUN_FAILED,
    }
)


@dataclass(frozen=True)
class Event:
    seq: int
    type: EventType
    payload: dict[str, Any]
    idempotency_key: str | None = None
    created_at: datetime | None = None


def tool_idempotency_key(
    run_id: str,
    step: int,
    index: int,
    name: str,
    arguments: dict[str, Any],
) -> str:
    """Identity of one tool application.

    The step and index are part of the key so the same command issued twice
    on purpose (two `echo hello` steps) is two applications. The run id is
    part of the key so two runs never share an observation.
    """

    body = {
        "v": 1,
        "run_id": run_id,
        "step": step,
        "index": index,
        "tool": name,
        "arguments": arguments,
    }
    return hashlib.sha256(canonical_json(body).encode()).hexdigest()
