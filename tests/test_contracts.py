"""Contracts shared with the TypeScript API, checked from the Python side.

api/test/contracts.test.ts checks the same files from the other side. A
change to a tool, to RunStarted, or to an API shape that is not made in both
places fails one of the two.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import jsonschema
import pytest
from jsonschema import Draft202012Validator

from conductor import contracts
from conductor.api_client import READS, run_spec
from conductor.config import Settings
from conductor.eval.tasks import load_gold, load_tasks
from conductor.loop import prepare_run
from conductor.prompts import SYSTEM_PROMPT
from conductor.store import Store


def _validate(relative: str, value: Any) -> None:
    schema = contracts.load(relative)
    Draft202012Validator.check_schema(schema)
    jsonschema.validate(value, schema, cls=Draft202012Validator)


def test_generated_schemas_match_the_code() -> None:
    assert contracts.drift() == [], "run: uv run python -m conductor.contracts"


def test_every_committed_schema_is_valid_json_schema() -> None:
    for path in sorted(contracts.SCHEMAS_DIR.rglob("*.json")):
        relative = str(path.relative_to(contracts.SCHEMAS_DIR))
        if relative == "run_defaults.json":
            continue
        Draft202012Validator.check_schema(contracts.load(relative))


def test_run_defaults_carry_the_system_prompt() -> None:
    assert contracts.load("run_defaults.json")["system_prompt"] == SYSTEM_PROMPT


@pytest.mark.parametrize("task", load_tasks(None, suite="all"), ids=lambda task: task.id)
def test_gold_tool_calls_satisfy_the_tool_schemas(task) -> None:  # type: ignore[no-untyped-def]
    for step in load_gold(task):
        if "tool" in step:
            _validate(f"tools/{step['tool']}.json", step.get("arguments") or {})


def test_a_tool_schema_rejects_what_the_executor_rejects() -> None:
    with pytest.raises(jsonschema.ValidationError):
        _validate("tools/file.json", {"operation": "delete", "path": "x"})
    with pytest.raises(jsonschema.ValidationError):
        _validate("tools/shell.json", {"command": "ls", "extra": True})


def test_prepare_run_writes_what_run_started_json_allows(store: Store, settings: Settings) -> None:
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    started = store.load_events(run_id)[0]
    _validate("run_started.json", started.payload)
    header = store.get_run(run_id)
    assert header is not None
    _validate("run_config.json", header["config"])


def test_run_started_json_requires_every_field_prepare_run_writes(
    store: Store, settings: Settings
) -> None:
    run_id = prepare_run(store=store, task="Create hello.txt", settings=settings)
    payload = store.load_events(run_id)[0].payload
    schema = contracts.load("run_started.json")
    assert set(schema["required"]) == set(payload)
    assert set(contracts.load("run_config.json")["required"]) == set(settings.public_dict())


def test_the_cli_request_body_matches_the_api(settings: Settings) -> None:
    _validate("api/create_run_request.json", run_spec(settings, "Create hello.txt"))
    keyed = {**run_spec(settings, "x"), "anthropic_api_key": "never"}
    with pytest.raises(jsonschema.ValidationError):
        _validate("api/create_run_request.json", keyed)


def test_every_field_the_client_reads_is_required_by_the_api() -> None:
    for name, fields in READS.items():
        schema = contracts.load(f"api/{name}.json")
        missing = set(fields) - set(schema.get("required") or [])
        assert not missing, f"api/{name}.json does not require {sorted(missing)}"


def test_the_api_schemas_are_where_the_client_expects() -> None:
    api_dir = Path(contracts.SCHEMAS_DIR) / "api"
    assert {f"{name}.json" for name in READS} <= {path.name for path in api_dir.glob("*.json")}


def test_model_responded_events_match_their_schema(store: Store, settings: Settings) -> None:
    from conductor.events import EventType
    from conductor.loop import start_run
    from conductor.models.fake import FakeProvider
    from conductor.tools.executor import LocalExecutor

    state = start_run(
        store=store,
        provider=FakeProvider(),
        executor=LocalExecutor(),
        task="Create hello.txt",
        settings=settings,
    )
    assert state.run_id is not None
    responded = [
        event
        for event in store.load_events(UUID(state.run_id))
        if event.type is EventType.MODEL_RESPONDED
    ]
    assert responded
    for event in responded:
        _validate("events/model_responded.json", event.payload)
        assert event.payload["attempts"] == 1
        assert event.payload["repaired"] is False
