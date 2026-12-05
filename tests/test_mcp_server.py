"""`conductor mcp serve` as a subprocess, against a stubbed API.

Driven by Conductor's own MCP client (Content-Length framing) and by raw
newline-delimited JSON (what Claude Desktop and Cursor send). The same flow
against the real API and real workers is in tests/test_api_e2e.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import jsonschema
import pytest

from conductor import contracts
from conductor.config import Settings
from conductor.mcp.server import McpServer
from conductor.mcp.stdio import McpStdioClient
from tests.stub_api import StubApi

SERVE = [sys.executable, "-m", "conductor", "mcp", "serve"]
TOOL_NAMES = {"start_run", "get_run", "list_runs", "cancel_run", "resume_run"}


@pytest.fixture
def api() -> Iterator[StubApi]:
    with StubApi() as stub:
        yield stub


@pytest.fixture
def client(api: StubApi, monkeypatch: pytest.MonkeyPatch) -> Iterator[McpStdioClient]:
    monkeypatch.setenv("CONDUCTOR_API_URL", api.url)
    mcp = McpStdioClient(SERVE)
    try:
        yield mcp
    finally:
        mcp.close()


def _call(client: McpStdioClient, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = client.call(name, arguments)
    assert not result.is_error, result.output
    output = json.loads(result.output)
    jsonschema.validate(output, contracts.load(f"mcp/{name}.output.json"))
    return dict(output)


def test_tools_are_listed_with_the_committed_schemas(client: McpStdioClient) -> None:
    specs = {spec.name: spec for spec in client.specs()}
    assert set(specs) == TOOL_NAMES
    for name, spec in specs.items():
        committed = contracts.load(f"mcp/{name}.input.json")
        assert spec.parameters == {
            key: value for key, value in committed.items() if key not in {"$schema", "title"}
        }


def test_start_a_fake_run_and_poll_get_run_to_completed(
    client: McpStdioClient, api: StubApi
) -> None:
    started = _call(client, "start_run", {"task": "Create hello.txt"})
    assert started["status"] == "running"
    assert started["job_state"] == "queued"
    assert api.created[0]["provider"] == "fake"
    assert api.created[0]["model"] == "fake-model"
    status = "running"
    for _ in range(10):
        detail = _call(client, "get_run", {"run_id": started["run_id"]})
        status = detail["status"]
        if status != "running":
            break
        time.sleep(0.05)
    assert status == "completed"
    assert detail["answer"] == "Wrote hello.txt in the workspace."
    assert detail["job_state"] == "succeeded"
    listed = _call(client, "list_runs", {"limit": 5})
    assert started["run_id"] in [run["run_id"] for run in listed["runs"]]


def test_cancel_then_resume_is_refused(client: McpStdioClient) -> None:
    started = _call(client, "start_run", {"task": "Create hello.txt"})
    canceled = _call(client, "cancel_run", {"run_id": started["run_id"]})
    assert (canceled["status"], canceled["job_state"]) == ("failed", "canceled")
    refused = client.call("resume_run", {"run_id": started["run_id"]})
    assert refused.is_error
    assert "409" in refused.output


def test_bad_input_and_unpriced_models_are_tool_errors(
    client: McpStdioClient, api: StubApi
) -> None:
    missing = client.call("start_run", {})
    assert missing.is_error
    assert "task" in missing.output
    extra = client.call("start_run", {"task": "x", "anthropic_api_key": "never"})
    assert extra.is_error
    unpriced = client.call("start_run", {"task": "x", "model": "openai:any-model"})
    assert unpriced.is_error
    assert "--price-in" in unpriced.output
    bad_id = client.call("get_run", {"run_id": "not-a-uuid"})
    assert bad_id.is_error
    assert api.created == []


def test_newline_delimited_json_framing(api: StubApi) -> None:
    env = {**os.environ, "CONDUCTOR_API_URL": api.url}
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "start_run", "arguments": {"task": "Create hello.txt"}},
        },
        {"jsonrpc": "2.0", "id": 4, "method": "nope"},
    ]
    stdin = "".join(json.dumps(message) + "\n" for message in messages)
    done = subprocess.run(SERVE, input=stdin.encode(), env=env, capture_output=True, timeout=60)
    replies = [json.loads(line) for line in done.stdout.decode().splitlines() if line.strip()]
    assert [reply["id"] for reply in replies] == [1, 2, 3, 4]
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert {tool["name"] for tool in replies[1]["result"]["tools"]} == TOOL_NAMES
    call = replies[2]["result"]
    assert call["isError"] is False
    assert call["structuredContent"]["status"] == "running"
    assert replies[3]["error"]["code"] == -32601


def test_protocol_details(settings: Settings) -> None:
    server = McpServer(settings=settings)
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 1, "method": "ping"}) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {},
    }
    old = server.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999"}}
    )
    assert old is not None
    assert old["result"]["protocolVersion"] == "2025-06-18"
    assert server.handle({"_parse_error": True})["error"]["code"] == -32700  # type: ignore[index]
    unknown = server.call("nope", {})
    assert unknown["isError"] is True


def test_start_run_needs_both_prices_or_neither(client: McpStdioClient, api: StubApi) -> None:
    for half in ({"price_in": 1}, {"price_out": 1}):
        refused = client.call("start_run", {"task": "x", "model": "openai:any-model", **half})
        assert refused.is_error
        assert "price_in and price_out go together" in refused.output
    assert api.created == []
    priced = _call(
        client,
        "start_run",
        {"task": "x", "model": "openai:any-model", "price_in": 1, "price_out": 2},
    )
    assert priced["status"] == "running"
    assert api.created[0]["price"] == {"input_per_million": "1", "output_per_million": "2"}
