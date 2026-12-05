"""Runtime configuration.

Environment variables are the only source. A run copies the non-secret fields
into its `RunStarted` event, so a later resume keeps the budget and model it
started with even if the operator's shell has changed.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


class ConfigError(Exception):
    """The process was started with a configuration that cannot be honored."""


# Provider names a run can name. `openai_compat` is any OpenAI-style server
# at a base URL; groq and ollama are presets of it. See ADR 0012.
PROVIDERS: frozenset[str] = frozenset(
    {"anthropic", "openai", "gemini", "openai_compat", "groq", "ollama", "fake"}
)


@dataclass(frozen=True)
class Settings:
    database_url: str
    provider: str
    model: str
    anthropic_api_key: str | None
    openai_api_key: str | None
    gemini_api_key: str | None
    groq_api_key: str | None
    openai_base_url: str | None
    ollama_base_url: str
    max_dollars: Decimal
    max_tokens: int
    max_wall_seconds: float
    max_steps: int
    max_output_tokens: int
    temperature: float
    cache_enabled: bool
    workspace_root: Path
    thinking: str
    effort: str
    sandbox: str = "local"
    sandbox_allow: str = ""
    sandbox_image: str = "conductor-sandbox:local"
    sandbox_memory: str = "512m"
    sandbox_cpus: str = "1"
    sandbox_pids: int = 128
    cache_salt: str = ""
    eval_max_dollars: Decimal = Decimal("2")
    # Optional second provider. Used only when the primary raises ProviderError.
    fallback: str = ""
    # Command argv, shell-quoted, for one stdio MCP server. Empty means none.
    mcp_command: str = ""
    # Ephemeral `docker run --network` value for this attempt. Empty means
    # the usual none-or-allowlist choice. Not a secret and not stable
    # across processes.
    sandbox_network: str = ""
    # openai_compat endpoint and optional key.
    base_url: str = ""
    openai_compat_api_key: str | None = None
    # Provider calls per step before giving up on a retryable error.
    retry_attempts: int = 3
    # USD per million tokens for a model the price table does not know.
    # Both or neither. Stored on RunStarted so a resume enforces the same cap.
    price_in: Decimal | None = None
    price_out: Decimal | None = None
    # JSON Schema the final answer must match. Stored on RunStarted.
    response_schema: dict[str, Any] | None = None
    # Sandbox (ADR 0013). docker or gvisor (docker --runtime=runsc).
    sandbox_runtime: str = "docker"
    # Hostnames the egress proxy lets a sandbox reach. Empty: no egress.
    allow_hosts: tuple[str, ...] = ()
    # Idle containers kept started per image. 0 turns the warm pool off.
    sandbox_pool: int = 2
    # Wall-time ceiling for one tool call in the sandbox, in seconds.
    sandbox_timeout: float = 60.0
    # Offer the Playwright `browser` tool (needs the browser image).
    sandbox_browser: bool = False

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        provider = _provider(env.get("CONDUCTOR_PROVIDER", "anthropic"))
        return cls(
            database_url=env.get(
                "DATABASE_URL",
                "postgresql://conductor:conductor@localhost:5432/conductor",
            ),
            provider=provider,
            model=env.get("CONDUCTOR_MODEL", "claude-haiku-5-5"),
            anthropic_api_key=_blank_to_none(env.get("ANTHROPIC_API_KEY")),
            openai_api_key=_blank_to_none(env.get("OPENAI_API_KEY")),
            gemini_api_key=_blank_to_none(env.get("GEMINI_API_KEY")),
            groq_api_key=_blank_to_none(env.get("GROQ_API_KEY")),
            openai_base_url=_blank_to_none(env.get("OPENAI_BASE_URL")),
            ollama_base_url=env.get("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
            max_dollars=_decimal(env, "CONDUCTOR_MAX_DOLLARS", "0.05"),
            max_tokens=_int(env, "CONDUCTOR_MAX_TOKENS", 50_000, minimum=1),
            max_wall_seconds=_float(env, "CONDUCTOR_MAX_WALL_SECONDS", 120.0),
            max_steps=_int(env, "CONDUCTOR_MAX_STEPS", 8, minimum=0),
            max_output_tokens=_int(env, "CONDUCTOR_MAX_OUTPUT_TOKENS", 1024, minimum=1),
            temperature=_float(env, "CONDUCTOR_TEMPERATURE", 0.0),
            cache_enabled=_bool(env, "CONDUCTOR_CACHE", True),
            workspace_root=Path(env.get("CONDUCTOR_WORKSPACE_ROOT", "./workspaces")),
            thinking=_choice(
                env.get("CONDUCTOR_THINKING", "disabled"),
                {"disabled", "adaptive"},
                "CONDUCTOR_THINKING",
            ),
            effort=_choice(
                env.get("CONDUCTOR_EFFORT", "low"),
                {"low", "medium", "high", "xhigh", "max"},
                "CONDUCTOR_EFFORT",
            ),
            sandbox=_choice(
                env.get("CONDUCTOR_SANDBOX", "local"),
                {"local", "docker"},
                "CONDUCTOR_SANDBOX",
            ),
            sandbox_allow=env.get("CONDUCTOR_SANDBOX_ALLOW", "").strip(),
            sandbox_image=env.get("CONDUCTOR_SANDBOX_IMAGE", "conductor-sandbox:local").strip()
            or "conductor-sandbox:local",
            sandbox_memory=env.get("CONDUCTOR_SANDBOX_MEMORY", "512m").strip() or "512m",
            sandbox_cpus=env.get("CONDUCTOR_SANDBOX_CPUS", "1").strip() or "1",
            sandbox_pids=_int(env, "CONDUCTOR_SANDBOX_PIDS", 128, minimum=8),
            cache_salt=env.get("CONDUCTOR_CACHE_SALT", ""),
            eval_max_dollars=_decimal(env, "CONDUCTOR_EVAL_MAX_DOLLARS", "2"),
            fallback=env.get("CONDUCTOR_FALLBACK", "").strip(),
            mcp_command=env.get("CONDUCTOR_MCP", "").strip(),
            base_url=env.get("CONDUCTOR_OPENAI_COMPAT_BASE_URL", "").strip(),
            openai_compat_api_key=_blank_to_none(env.get("CONDUCTOR_OPENAI_COMPAT_API_KEY")),
            retry_attempts=_int(env, "CONDUCTOR_RETRY_ATTEMPTS", 3, minimum=1),
            price_in=_optional_decimal(env, "CONDUCTOR_PRICE_IN"),
            price_out=_optional_decimal(env, "CONDUCTOR_PRICE_OUT"),
            sandbox_runtime=_choice(
                env.get("CONDUCTOR_SANDBOX_RUNTIME", "docker"),
                {"docker", "gvisor"},
                "CONDUCTOR_SANDBOX_RUNTIME",
            ),
            allow_hosts=parse_hosts(env.get("CONDUCTOR_ALLOW_HOSTS", "")),
            sandbox_pool=_int(env, "CONDUCTOR_SANDBOX_POOL", 2, minimum=0),
            sandbox_timeout=_float(env, "CONDUCTOR_SANDBOX_TIMEOUT", 60.0),
            sandbox_browser=_bool(env, "CONDUCTOR_SANDBOX_BROWSER", False),
        )

    def public_dict(self) -> dict[str, object]:
        """Fields safe to store on a run. API keys are intentionally absent."""

        return {
            "provider": self.provider,
            "model": self.model,
            "max_dollars": str(self.max_dollars),
            "max_tokens": self.max_tokens,
            "max_wall_seconds": self.max_wall_seconds,
            "max_steps": self.max_steps,
            "max_output_tokens": self.max_output_tokens,
            "temperature": self.temperature,
            "cache_enabled": self.cache_enabled,
            "thinking": self.thinking,
            "effort": self.effort,
            "sandbox": self.sandbox,
            "sandbox_allow": self.sandbox_allow,
            "cache_salt": self.cache_salt,
            "fallback": self.fallback,
            "mcp_command": self.mcp_command,
            "retry_attempts": self.retry_attempts,
            "sandbox_runtime": self.sandbox_runtime,
            "allow_hosts": list(self.allow_hosts),
            "sandbox_timeout": self.sandbox_timeout,
            "sandbox_browser": self.sandbox_browser,
        }

    def price_payload(self) -> dict[str, str] | None:
        """The price override as RunStarted stores it, or None."""

        if self.price_in is None and self.price_out is None:
            return None
        if self.price_in is None or self.price_out is None:
            raise ConfigError("--price-in and --price-out go together")
        return {"input_per_million": str(self.price_in), "output_per_million": str(self.price_out)}


def load_dotenv(path: Path) -> None:
    """Load KEY=VALUE lines into the environment without overriding it.

    A variable already set in the shell wins. That lets CI and tests pin
    `CONDUCTOR_PROVIDER=fake` even if a developer's `.env` points at Anthropic.
    """

    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


_HOST = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def parse_hosts(raw: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Normalize an egress allowlist: lower-case hostnames, `*.suffix` allowed, sorted, unique."""

    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    hosts: set[str] = set()
    for part in parts:
        host = part.strip().lower().rstrip(".")
        if not host:
            continue
        if not _HOST.match(host):
            raise ConfigError(f"--allow-host {part!r} is not a hostname (or *.domain)")
        hosts.add(host)
    return tuple(sorted(hosts))


def _blank_to_none(value: str | None) -> str | None:
    if value is None or value.strip() == "":
        return None
    return value.strip()


def _provider(value: str) -> str:
    name = value.strip().lower()
    if name not in PROVIDERS:
        raise ConfigError(
            f"CONDUCTOR_PROVIDER must be one of {', '.join(sorted(PROVIDERS))}, got {value!r}"
        )
    return name


def _optional_decimal(env: Mapping[str, str], key: str) -> Decimal | None:
    raw = env.get(key, "").strip()
    if not raw:
        return None
    return _decimal(env, key, raw)


def _choice(value: str, allowed: set[str], label: str) -> str:
    name = value.strip().lower()
    if name not in allowed:
        raise ConfigError(f"{label} must be one of {', '.join(sorted(allowed))}, got {value!r}")
    return name


def _decimal(env: Mapping[str, str], key: str, default: str) -> Decimal:
    raw = env.get(key, default).strip()
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ConfigError(f"{key} must be a dollar amount, got {raw!r}") from exc
    if value < 0:
        raise ConfigError(f"{key} must be >= 0")
    return value


def _int(env: Mapping[str, str], key: str, default: int, *, minimum: int) -> int:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError as exc:
            raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{key} must be >= {minimum}")
    return value


def _float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = float(raw.strip())
        except ValueError as exc:
            raise ConfigError(f"{key} must be a number, got {raw!r}") from exc
    if value < 0:
        raise ConfigError(f"{key} must be >= 0")
    return value


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{key} must be true or false, got {raw!r}")
