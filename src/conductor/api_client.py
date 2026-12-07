"""HTTP client for the TypeScript API (api/).

The CLI's `run`, `resume`, `show`, and `cancel` go through here. Request and
response shapes are the JSON Schemas in `schemas/api/`, generated from the
API's zod definitions. `tests/test_contracts.py` checks the body built here
against them, and that every field read here is one the API promises.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx

from conductor.config import Settings
from conductor.events import Event, EventType

DEFAULT_API_URL = "http://127.0.0.1:8787"

# Fields this module reads from each response. The contract test asserts the
# API's schema marks each one required.
READS: dict[str, tuple[str, ...]] = {
    "create_run_response": ("run_id", "job"),
    "run_detail_response": ("run", "job", "events"),
    "run": ("run_id", "status", "task"),
    "job": ("id", "state", "attempts", "max_attempts", "last_error"),
    "event": ("seq", "type", "payload", "idempotency_key", "created_at"),
    "resume_response": ("run_id", "job", "requeued"),
    "cancel_response": ("run_id", "status", "job"),
}


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ApiUnreachable(ApiError):
    pass


def api_token(environ: dict[str, str] | None = None) -> str:
    """The bearer token for an API started with CONDUCTOR_API_TOKEN. Empty: none."""

    env = os.environ if environ is None else environ
    return env.get("CONDUCTOR_API_TOKEN", "").strip()


def api_url(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return (env.get("CONDUCTOR_API_URL") or DEFAULT_API_URL).rstrip("/")


def run_spec(settings: Settings, task: str) -> dict[str, Any]:
    """The POST /runs body for this task and these settings.

    API keys are not part of it. The worker reads them from its own
    environment, the same way `conductor resume` always has.
    """

    return {
        "task": task,
        "provider": settings.provider,
        "model": settings.model,
        "budget": {
            "max_dollars": str(settings.max_dollars),
            "max_tokens": settings.max_tokens,
            "max_wall_seconds": settings.max_wall_seconds,
            "max_steps": settings.max_steps,
        },
        "temperature": settings.temperature,
        "max_output_tokens": settings.max_output_tokens,
        "thinking": settings.thinking,
        "effort": settings.effort,
        "cache_enabled": settings.cache_enabled,
        "cache_salt": settings.cache_salt,
        "sandbox": settings.sandbox,
        "sandbox_allow": settings.sandbox_allow,
        "fallback": settings.fallback,
        "mcp_command": settings.mcp_command,
        "base_url": settings.base_url,
        "retry_attempts": settings.retry_attempts,
        "price": settings.price_payload(),
        "response_schema": settings.response_schema,
        "sandbox_runtime": settings.sandbox_runtime,
        "allow_hosts": list(settings.allow_hosts),
        "sandbox_timeout": settings.sandbox_timeout,
        "sandbox_browser": settings.sandbox_browser,
        # Absolute, so the worker writes where this shell expects regardless
        # of the worker's own working directory.
        "workspace_root": str(settings.workspace_root.resolve()),
    }


class ApiClient:
    def __init__(
        self,
        base_url: str | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
        token: str | None = None,
    ) -> None:
        self.base_url = (base_url or api_url()).rstrip("/")
        token = api_token() if token is None else token
        # Sent only when set. The token itself is never logged or printed.
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(
            base_url=self.base_url, transport=transport, timeout=timeout, headers=headers
        )

    def close(self) -> None:
        self._client.close()

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/healthz")

    def create_run(self, spec: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/runs", json=spec)

    def list_runs(self, limit: int = 50) -> dict[str, Any]:
        return self._request("GET", "/runs", params={"limit": limit})

    def get_run(self, run_id: UUID) -> dict[str, Any]:
        return self._request("GET", f"/runs/{run_id}")

    def cancel(self, run_id: UUID) -> dict[str, Any]:
        return self._request("POST", f"/runs/{run_id}/cancel")

    def resume(self, run_id: UUID) -> dict[str, Any]:
        return self._request("POST", f"/runs/{run_id}/resume")

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            message = f"could not reach the Conductor API at {self.base_url}: {exc}"
            raise ApiUnreachable(message) from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code >= 400:
            error = body.get("error") if isinstance(body, dict) else None
            raise ApiError(
                f"{method} {path} returned {response.status_code}: {error or response.text}",
                status=response.status_code,
            )
        if not isinstance(body, dict):
            raise ApiError(f"{method} {path} did not return a JSON object")
        return body


def events_from_detail(detail: dict[str, Any]) -> list[Event]:
    events: list[Event] = []
    for row in detail["events"]:
        created = row.get("created_at")
        events.append(
            Event(
                seq=int(row["seq"]),
                type=EventType(str(row["type"])),
                payload=dict(row["payload"]),
                idempotency_key=row.get("idempotency_key"),
                created_at=datetime.fromisoformat(created) if created else None,
            )
        )
    return events
