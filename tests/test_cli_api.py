"""`run`, `resume`, `show`, and `cancel` through the API, with an in-memory transport.

The real API is exercised by tests/test_api_e2e.py when it is running, and by
the CI api job. Here the transport answers like the API does, and every body
the CLI sends is checked against schemas/api/create_run_request.json.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import jsonschema
import pytest
from typer.testing import CliRunner

from conductor import cli, contracts
from conductor.api_client import ApiClient

RUN_ID = "4b0c7f1e-6a43-4b8e-9f51-2f8e7a6c1d22"
NOW = "2026-12-05T00:00:00.000Z"
runner = CliRunner()


def _job(state: str, attempts: int = 1) -> dict[str, Any]:
    return {
        "id": 7,
        "run_id": RUN_ID,
        "kind": "run",
        "state": state,
        "attempts": attempts,
        "max_attempts": 3,
        "lease_owner": None,
        "lease_expires_at": None,
        "last_error": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _event(seq: int, kind: str, payload: dict[str, Any], key: str | None = None) -> dict[str, Any]:
    return {"seq": seq, "type": kind, "payload": payload, "idempotency_key": key, "created_at": NOW}


def _detail(status: str, job_state: str) -> dict[str, Any]:
    started = {
        "run_id": RUN_ID,
        "task": "Create hello.txt",
        "provider": "fake",
        "model": "fake-model",
        "workspace": f"/tmp/{RUN_ID}",
        "system": "s",
        "budget": {
            "max_dollars": "0.05",
            "max_tokens": 50000,
            "max_wall_seconds": 120,
            "max_steps": 8,
        },
        "temperature": 0,
        "max_output_tokens": 1024,
        "thinking": "disabled",
        "effort": "low",
        "cache_enabled": True,
        "cache_salt": "",
    }
    events = [_event(1, "RunStarted", started)]
    if status == "completed":
        events.append(_event(2, "RunCompleted", {"answer": "done"}))
    return {
        "run": {
            "run_id": RUN_ID,
            "task": "Create hello.txt",
            "status": status,
            "workspace_dir": f"/tmp/{RUN_ID}",
            "config": {},
            "created_at": NOW,
            "updated_at": NOW,
        },
        "job": _job(job_state),
        "events": events,
    }


def _install(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        cli, "api_client", lambda: ApiClient("http://api.test", transport=transport)
    )


def _validate(name: str, body: Any) -> None:
    jsonschema.validate(body, contracts.load(f"api/{name}.json"))


def test_run_posts_a_valid_body_and_waits_for_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []
    polls = iter(
        [
            _detail("running", "queued"),
            _detail("running", "running"),
            _detail("completed", "succeeded"),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/runs":
            body = json.loads(request.content)
            _validate("create_run_request", body)
            sent.append(body)
            return httpx.Response(201, json={"run_id": RUN_ID, "job": _job("queued", 0)})
        if request.method == "GET" and request.url.path == f"/runs/{RUN_ID}":
            detail = next(polls)
            _validate("run_detail_response", detail)
            return httpx.Response(200, json=detail)
        return httpx.Response(404, json={"error": "unexpected"})

    _install(monkeypatch, handler)
    monkeypatch.setattr(cli, "_POLL_SECONDS", 0.0)
    result = runner.invoke(
        cli.app, ["run", "Create hello.txt", "--provider", "fake", "--model", "fake-model"]
    )
    assert result.exit_code == 0, result.output
    assert f"run_id: {RUN_ID}" in result.stdout
    assert "status: completed" in result.stdout
    assert "job: 7 succeeded" in result.stdout
    assert sent[0]["provider"] == "fake"
    assert "key" not in json.dumps(sent[0]).lower()


def test_run_with_wait_zero_returns_after_submitting(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(201, json={"run_id": RUN_ID, "job": _job("queued", 0)})

    _install(monkeypatch, handler)
    result = runner.invoke(cli.app, ["run", "Create hello.txt", "--wait", "0"])
    assert result.exit_code == 0, result.output
    assert f"follow with: conductor show {RUN_ID}" in result.stdout


def test_show_resume_and_cancel_go_through_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/runs/{RUN_ID}":
            return httpx.Response(200, json=_detail("completed", "succeeded"))
        if path == f"/runs/{RUN_ID}/resume":
            body = {"run_id": RUN_ID, "job": _job("queued", 0), "requeued": True}
            _validate("resume_response", body)
            return httpx.Response(202, json=body)
        if path == f"/runs/{RUN_ID}/cancel":
            body = {"run_id": RUN_ID, "status": "failed", "job": _job("canceled")}
            _validate("cancel_response", body)
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": "unexpected"})

    _install(monkeypatch, handler)
    monkeypatch.setattr(cli, "_POLL_SECONDS", 0.0)
    shown = runner.invoke(cli.app, ["show", RUN_ID])
    assert shown.exit_code == 0, shown.output
    assert "RunCompleted" in shown.stdout
    resumed = runner.invoke(cli.app, ["resume", RUN_ID])
    assert resumed.exit_code == 0, resumed.output
    assert "(requeued)" in resumed.stdout
    canceled = runner.invoke(cli.app, ["cancel", RUN_ID])
    assert canceled.exit_code == 0, canceled.output
    assert "job: 7 canceled" in canceled.stdout


def test_an_api_error_and_an_unreachable_api_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, lambda request: httpx.Response(409, json={"error": "run is completed"}))
    conflict = runner.invoke(cli.app, ["cancel", RUN_ID])
    assert conflict.exit_code == 1
    assert "run is completed" in f"{conflict.stdout}{conflict.stderr}"

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _install(monkeypatch, refuse)
    down = runner.invoke(cli.app, ["show", RUN_ID])
    assert down.exit_code == 1
    assert "--direct" in f"{down.stdout}{down.stderr}"


def test_crash_after_needs_direct() -> None:
    result = runner.invoke(cli.app, ["run", "x", "--crash-after", "observation"])
    assert result.exit_code == 1
    assert "--direct" in f"{result.stdout}{result.stderr}"
