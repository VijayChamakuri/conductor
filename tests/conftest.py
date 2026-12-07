"""Shared fixtures.

Postgres is required for store, loop, and CLI tests. Unit tests that do not
ask for `store` do not connect. The default URL matches docker-compose and
the GitHub Actions service container.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest

from conductor.config import Settings
from conductor.store import Store

DEFAULT_DATABASE_URL = "postgresql://conductor:conductor@localhost:5432/conductor"


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    try:
        Store(url).migrate()
    except Exception as exc:  # pragma: no cover - setup hint for humans
        raise RuntimeError(
            "Could not migrate the Conductor database. Start Postgres with "
            "`docker compose up -d --wait` or set DATABASE_URL. "
            f"Original error: {exc}"
        ) from exc
    return url


@pytest.fixture
def store(database_url: str) -> Iterator[Store]:
    target = Store(database_url)
    target.reset_for_tests()
    yield target
    target.reset_for_tests()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL),
        provider="fake",
        model="fake-model",
        anthropic_api_key=None,
        openai_api_key=None,
        gemini_api_key=None,
        groq_api_key=None,
        openai_base_url=None,
        ollama_base_url="http://localhost:11434/v1",
        max_dollars=Decimal("0.05"),
        max_tokens=50_000,
        max_wall_seconds=120,
        max_steps=8,
        max_output_tokens=1024,
        temperature=0,
        cache_enabled=True,
        workspace_root=tmp_path / "workspaces",
        thinking="disabled",
        effort="low",
    )


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, settings: Settings) -> None:
    """Keep a developer's .env from sending tests at a paid provider."""

    monkeypatch.setenv("CONDUCTOR_PROVIDER", "fake")
    monkeypatch.setenv("CONDUCTOR_MODEL", "fake-model")
    monkeypatch.setenv("CONDUCTOR_WORKSPACE_ROOT", str(settings.workspace_root))
    monkeypatch.setenv("CONDUCTOR_CACHE", "1")
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    for name in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_BASE_URL",
        "CONDUCTOR_OPENAI_COMPAT_API_KEY",
        "CONDUCTOR_OPENAI_COMPAT_BASE_URL",
        "CONDUCTOR_ALLOW_HOSTS",
        "CONDUCTOR_SANDBOX_RUNTIME",
        "CONDUCTOR_API_TOKEN",
        "CONDUCTOR_DAILY_SPEND_CAP_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    # `settings` is the object tests pass into the loop. The env above is what
    # the CLI reads. They share a workspace root and the database URL.
