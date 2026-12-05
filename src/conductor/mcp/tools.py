"""The tools `conductor mcp serve` offers, and what each one does through the API.

Each tool has an input and an output JSON Schema. They are defined here and
written to `schemas/mcp/` by `python -m conductor.contracts`, so the drift
check covers them. The server validates every input before calling the API
and every output before returning it.

Every tool goes through the API at CONDUCTOR_API_URL, the same way the CLI
does. The server never touches Postgres. `start_run` uses the free fake
provider unless the caller names a model, and refuses a model without a
price exactly as `conductor run` does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any
from uuid import UUID

from conductor.api_client import ApiClient, events_from_detail, run_spec
from conductor.config import Settings
from conductor.fold import fold
from conductor.models.router import check_runnable, split_model

DRAFT = "https://json-schema.org/draft/2020-12/schema"
_UUID = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_RUN_STATUS = {"enum": ["running", "completed", "failed", "budget_exceeded"]}
_JOB_STATE = {"enum": ["queued", "running", "succeeded", "failed", "canceled", None]}
_RUN_ID_INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"run_id": {"type": "string", "pattern": _UUID}},
    "required": ["run_id"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    handler: Callable[[ApiClient, Settings, dict[str, Any]], dict[str, Any]]


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _job_state(job: dict[str, Any] | None) -> str | None:
    return None if not job else str(job["state"])


def start_run(client: ApiClient, base: Settings, arguments: dict[str, Any]) -> dict[str, Any]:
    provider, model = split_model(str(arguments.get("model") or "fake:fake-model"))
    settings = replace(
        base,
        provider=provider or "fake",
        model=model,
        sandbox=str(arguments.get("sandbox") or base.sandbox),
        base_url=str(arguments.get("base_url") or base.base_url),
    )
    if "max_steps" in arguments:
        settings = replace(settings, max_steps=int(arguments["max_steps"]))
    if "max_dollars" in arguments:
        settings = replace(settings, max_dollars=Decimal(str(arguments["max_dollars"])))
    if ("price_in" in arguments) != ("price_out" in arguments):
        # Same rule as the CLI: a half-priced model is not priced.
        raise ValueError("price_in and price_out go together: pass both or neither")
    if "price_in" in arguments:
        settings = replace(
            settings,
            price_in=Decimal(str(arguments["price_in"])),
            price_out=Decimal(str(arguments["price_out"])),
        )
    check_runnable(settings)
    created = client.create_run(run_spec(settings, str(arguments["task"])))
    return {
        "run_id": str(created["run_id"]),
        "status": "running",
        "job_state": _job_state(created.get("job")),
    }


def get_run(client: ApiClient, base: Settings, arguments: dict[str, Any]) -> dict[str, Any]:
    del base
    detail = client.get_run(UUID(str(arguments["run_id"])))
    state = fold(events_from_detail(detail))
    job = detail.get("job")
    return {
        "run_id": str(detail["run"]["run_id"]),
        "task": str(detail["run"]["task"]),
        "status": str(detail["run"]["status"]),
        "job_state": _job_state(job),
        "attempts": int(job["attempts"]) if job else None,
        "answer": state.final_answer,
        "error": state.error or state.budget_reason,
        "events": len(detail["events"]),
        "cost_usd": str(state.usage.estimated_cost_usd),
    }


def list_runs(client: ApiClient, base: Settings, arguments: dict[str, Any]) -> dict[str, Any]:
    del base
    listed = client.list_runs(int(arguments.get("limit", 20)))
    return {
        "runs": [
            {
                "run_id": str(run["run_id"]),
                "task": str(run["task"]),
                "status": str(run["status"]),
                "job_state": run.get("job_state"),
            }
            for run in listed["runs"]
        ]
    }


def cancel_run(client: ApiClient, base: Settings, arguments: dict[str, Any]) -> dict[str, Any]:
    del base
    canceled = client.cancel(UUID(str(arguments["run_id"])))
    return {
        "run_id": str(canceled["run_id"]),
        "status": str(canceled["status"]),
        "job_state": _job_state(canceled.get("job")),
    }


def resume_run(client: ApiClient, base: Settings, arguments: dict[str, Any]) -> dict[str, Any]:
    del base
    resumed = client.resume(UUID(str(arguments["run_id"])))
    return {
        "run_id": str(resumed["run_id"]),
        "job_state": _job_state(resumed.get("job")),
        "requeued": bool(resumed["requeued"]),
    }


TOOLS: tuple[McpTool, ...] = (
    McpTool(
        name="start_run",
        description=(
            "Start a Conductor run. A worker drives it; poll get_run until status is not "
            "running. model is PROVIDER:MODEL and defaults to the free fake provider."
        ),
        input_schema=_object(
            {
                "task": {"type": "string", "minLength": 1, "maxLength": 100000},
                "model": {"type": "string", "minLength": 1},
                "max_steps": {"type": "integer", "minimum": 0, "maximum": 100},
                "max_dollars": {"type": "number", "minimum": 0},
                "sandbox": {"enum": ["local", "docker"]},
                "base_url": {"type": "string"},
                "price_in": {"type": "number", "minimum": 0},
                "price_out": {"type": "number", "minimum": 0},
            },
            ["task"],
        ),
        output_schema=_object(
            {
                "run_id": {"type": "string", "pattern": _UUID},
                "status": _RUN_STATUS,
                "job_state": _JOB_STATE,
            },
            ["run_id", "status", "job_state"],
        ),
        handler=start_run,
    ),
    McpTool(
        name="get_run",
        description="Status, final answer or error, event count, and estimated cost of one run.",
        input_schema=_RUN_ID_INPUT,
        output_schema=_object(
            {
                "run_id": {"type": "string", "pattern": _UUID},
                "task": {"type": "string"},
                "status": _RUN_STATUS,
                "job_state": _JOB_STATE,
                "attempts": {"type": ["integer", "null"], "minimum": 0},
                "answer": {"type": ["string", "null"]},
                "error": {"type": ["string", "null"]},
                "events": {"type": "integer", "minimum": 0},
                "cost_usd": {"type": "string"},
            },
            [
                "run_id",
                "task",
                "status",
                "job_state",
                "attempts",
                "answer",
                "error",
                "events",
                "cost_usd",
            ],
        ),
        handler=get_run,
    ),
    McpTool(
        name="list_runs",
        description="The most recent runs, newest first.",
        input_schema=_object({"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, []),
        output_schema=_object(
            {
                "runs": {
                    "type": "array",
                    "items": _object(
                        {
                            "run_id": {"type": "string", "pattern": _UUID},
                            "task": {"type": "string"},
                            "status": _RUN_STATUS,
                            "job_state": _JOB_STATE,
                        },
                        ["run_id", "task", "status", "job_state"],
                    ),
                }
            },
            ["runs"],
        ),
        handler=list_runs,
    ),
    McpTool(
        name="cancel_run",
        description="Stop a run: appends RunFailed and cancels its queued or running job.",
        input_schema=_RUN_ID_INPUT,
        output_schema=_object(
            {
                "run_id": {"type": "string", "pattern": _UUID},
                "status": _RUN_STATUS,
                "job_state": _JOB_STATE,
            },
            ["run_id", "status", "job_state"],
        ),
        handler=cancel_run,
    ),
    McpTool(
        name="resume_run",
        description="Queue a run again so a worker continues it from its last committed event.",
        input_schema=_RUN_ID_INPUT,
        output_schema=_object(
            {
                "run_id": {"type": "string", "pattern": _UUID},
                "job_state": _JOB_STATE,
                "requeued": {"type": "boolean"},
            },
            ["run_id", "job_state", "requeued"],
        ),
        handler=resume_run,
    ),
)


def schema_documents() -> dict[str, dict[str, Any]]:
    """`schemas/mcp/` file name -> JSON Schema, for the contracts writer."""

    documents: dict[str, dict[str, Any]] = {}
    for tool in TOOLS:
        for kind, schema in (("input", tool.input_schema), ("output", tool.output_schema)):
            documents[f"{tool.name}.{kind}.json"] = {
                "$schema": DRAFT,
                "title": f"{tool.name} {kind}",
                **schema,
            }
    return documents
