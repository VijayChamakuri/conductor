"""The CLI's API client sends CONDUCTOR_API_TOKEN as a bearer token (ADR 0018)."""

from __future__ import annotations

import httpx
import pytest

from conductor.api_client import ApiClient, api_token


def _recording() -> tuple[list[httpx.Request], httpx.MockTransport]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "database": "ok"})

    return seen, httpx.MockTransport(handler)


def test_the_token_from_env_is_sent_as_a_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONDUCTOR_API_TOKEN", "TOKEN_FOR_TESTS")
    seen, transport = _recording()
    ApiClient("http://api.test", transport=transport).health()
    assert seen[0].headers["authorization"] == "Bearer TOKEN_FOR_TESTS"


def test_no_token_sends_no_header() -> None:
    assert api_token({}) == ""
    seen, transport = _recording()
    ApiClient("http://api.test", transport=transport).health()
    assert "authorization" not in seen[0].headers
