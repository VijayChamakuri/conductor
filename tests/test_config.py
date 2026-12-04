from pathlib import Path

import pytest

from conductor.config import ConfigError, Settings, load_dotenv


def test_dotenv_does_not_override_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# comment",
                "ANTHROPIC_API_KEY=from-file",
                'CONDUCTOR_MODEL="claude-haiku-5-5"',
                "CONDUCTOR_PROVIDER=anthropic",
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CONDUCTOR_PROVIDER", "fake")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CONDUCTOR_MODEL", raising=False)
    load_dotenv(env_file)
    assert os_environ("CONDUCTOR_PROVIDER") == "fake"
    assert os_environ("ANTHROPIC_API_KEY") == "from-file"
    assert os_environ("CONDUCTOR_MODEL") == "claude-haiku-5-5"


def test_invalid_budget_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONDUCTOR_MAX_DOLLARS", "not-a-number")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_example_env_lists_the_documented_variables() -> None:
    text = Path(".env.example").read_text(encoding="utf-8")
    for name in (
        "DATABASE_URL",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_BASE_URL",
        "OLLAMA_BASE_URL",
        "CONDUCTOR_PROVIDER",
        "CONDUCTOR_MODEL",
        "CONDUCTOR_MAX_DOLLARS",
        "CONDUCTOR_MAX_TOKENS",
        "CONDUCTOR_MAX_WALL_SECONDS",
        "CONDUCTOR_MAX_STEPS",
        "CONDUCTOR_CACHE",
        "CONDUCTOR_SANDBOX",
        "CONDUCTOR_EVAL_MAX_DOLLARS",
    ):
        assert name in text
    gitignore = Path(".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore
    assert "!.env.example" in gitignore


def os_environ(name: str) -> str:
    import os

    return os.environ[name]
