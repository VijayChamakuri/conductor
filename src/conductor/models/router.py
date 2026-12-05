"""Choose providers, wrap them, and cache their responses.

`build_provider` turns a run's settings into one `ModelProvider`:

    StructuredOutputProvider(           validate the final answer, one repair
        ProviderChain([                 primary, then each --fallback in order
            RetryingProvider(adapter),  backoff with full jitter, Retry-After
            ...
        ])
    )

The loop wraps that in `CachingProvider`. See ADR 0012.

A model spec is `PROVIDER:MODEL` (`openai_compat:llama3.2:3b` splits on the
first colon only when the prefix is a provider name, so Ollama tags keep
theirs). `--fallback` is a comma-separated list of specs; an entry without a
model reuses the run's model.

The cache key is a hash of the normalized request: provider, model, system
prompt, messages, tool schemas, sampling knobs, and, when set, the response
schema and the openai_compat base URL. A cache hit returns the recorded
response and does not call the provider. The loop then bills that step at
zero dollars, which is what makes an eval rerun free.

The cache row is committed before `complete` returns. If the process is
killed after the provider answered and before the event is appended, resume
reads the cache instead of paying again.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from conductor.canonical import canonical_json
from conductor.config import PROVIDERS, ConfigError, Settings
from conductor.messages import (
    ModelRequest,
    ModelResponse,
    message_to_dict,
    response_from_dict,
    response_to_dict,
    tool_spec_to_dict,
)
from conductor.models.anthropic import ANTHROPIC_URL, AnthropicProvider
from conductor.models.base import ModelProvider, ProviderError
from conductor.models.fake import FakeProvider, load_script
from conductor.models.gemini import GEMINI_URL, GeminiProvider
from conductor.models.openai_compat import OpenAICompatProvider
from conductor.models.retry import RetryingProvider, RetryPolicy
from conductor.models.structured import StructuredOutputProvider
from conductor.pricing import ModelPrice, PriceUnknown, require_price
from conductor.store import Store

OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
GROQ_BASE = "https://api.groq.com/openai/v1"


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    # None: use the run's model (a fallback entry written as just a provider).
    model: str | None


def parse_model_spec(spec: str) -> ModelSpec:
    """`anthropic:claude-haiku-5-5` -> (anthropic, claude-haiku-5-5). `groq` -> (groq, None).

    A string whose prefix is not a provider name is a bare model id.
    """

    text = spec.strip()
    head, sep, tail = text.partition(":")
    if sep and head.strip().lower() in PROVIDERS:
        model = tail.strip()
        return ModelSpec(head.strip().lower(), model or None)
    if text.lower() in PROVIDERS:
        return ModelSpec(text.lower(), None)
    raise ConfigError(f"{spec!r} is not PROVIDER:MODEL with a known provider")


def split_model(spec: str) -> tuple[str | None, str]:
    """A --model value: (provider or None, model id)."""

    head, sep, tail = spec.strip().partition(":")
    if sep and head.strip().lower() in PROVIDERS and tail.strip():
        return head.strip().lower(), tail.strip()
    return None, spec.strip()


def fallback_specs(settings: Settings) -> list[ModelSpec]:
    return [parse_model_spec(part) for part in settings.fallback.split(",") if part.strip()]


def candidates(settings: Settings, *, provider: str, model: str) -> list[tuple[str, str]]:
    """Every (provider, model) this run may call, primary first."""

    found = [(provider, model)]
    for entry in fallback_specs(settings):
        pair = (entry.provider, entry.model or model)
        if pair not in found:
            found.append(pair)
    return found


def check_runnable(settings: Settings) -> None:
    """Refuse before anything is written. Raises ConfigError with a message for a person.

    Every fallback spec must parse, every model the run may call must have a
    price (or the run an override), and openai_compat needs a base URL.
    """

    try:
        settings.price_payload()
        override = (
            ModelPrice(settings.price_in, settings.price_out)
            if settings.price_in is not None and settings.price_out is not None
            else None
        )
        for provider, model in candidates(
            settings, provider=settings.provider, model=settings.model
        ):
            require_price(provider, model, override)
    except PriceUnknown as exc:
        raise ConfigError(str(exc)) from exc
    named = {settings.provider, *(spec.provider for spec in fallback_specs(settings))}
    if "openai_compat" in named and not settings.base_url:
        raise ConfigError(
            "openai_compat needs a base URL: pass --base-url or set "
            "CONDUCTOR_OPENAI_COMPAT_BASE_URL."
        )


def build_provider(
    settings: Settings,
    *,
    provider: str | None = None,
    model: str | None = None,
    transport: httpx.BaseTransport | None = None,
    policy: RetryPolicy | None = None,
) -> ModelProvider:
    """Build the provider stack for a run. See the module docstring.

    `transport` is a test seam: every adapter's HTTP client uses it, each with
    its own base URL.
    """

    name = provider or settings.provider
    primary_model = model or settings.model
    entries = [ChainEntry(name, None, _retrying(settings, name, transport, policy))]
    for spec in fallback_specs(settings):
        if (spec.provider, spec.model or primary_model) == (name, primary_model):
            continue
        entries.append(
            ChainEntry(
                spec.provider, spec.model, _retrying(settings, spec.provider, transport, policy)
            )
        )
    chain = ProviderChain(entries)
    return Router(
        StructuredOutputProvider(chain),
        candidates=tuple(candidates(settings, provider=name, model=primary_model)),
    )


def _retrying(
    settings: Settings,
    name: str,
    transport: httpx.BaseTransport | None,
    policy: RetryPolicy | None,
) -> ModelProvider:
    adapter = build_adapter(settings, name, transport=transport)
    if isinstance(adapter, FakeProvider):
        return adapter
    return RetryingProvider(adapter, policy or RetryPolicy(max_attempts=settings.retry_attempts))


def build_adapter(
    settings: Settings,
    name: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> ModelProvider:
    if name == "fake":
        script = os.environ.get("CONDUCTOR_FAKE_SCRIPT", "").strip()
        return FakeProvider(script=load_script(Path(script))) if script else FakeProvider()
    if name == "anthropic":
        if not settings.anthropic_api_key:
            raise ConfigError(
                "ANTHROPIC_API_KEY is not set. Add it to .env, or run with "
                "--provider fake (no key) or --provider ollama."
            )
        return AnthropicProvider(
            api_key=settings.anthropic_api_key, client=_client(ANTHROPIC_URL, transport)
        )
    if name == "gemini":
        if not settings.gemini_api_key:
            raise ConfigError("GEMINI_API_KEY is not set.")
        return GeminiProvider(
            api_key=settings.gemini_api_key, client=_client(GEMINI_URL, transport)
        )
    if name == "openai":
        if not settings.openai_api_key:
            raise ConfigError("OPENAI_API_KEY is not set.")
        base_url = settings.openai_base_url or OPENAI_DEFAULT_BASE
        return OpenAICompatProvider(
            provider_name="openai",
            api_key=settings.openai_api_key,
            base_url=base_url,
            client=_client(base_url, transport),
            dialect="openai",
        )
    if name in {"openai_compat", "groq", "ollama"}:
        base_url, api_key = _compat_endpoint(settings, name)
        return OpenAICompatProvider(
            provider_name=name,
            api_key=api_key,
            base_url=base_url,
            client=_client(base_url, transport),
        )
    raise ConfigError(f"unknown provider {name!r}")


def _client(base_url: str, transport: httpx.BaseTransport | None) -> httpx.Client | None:
    """None lets the adapter build and own its default client."""

    if transport is None:
        return None
    return httpx.Client(base_url=base_url.rstrip("/"), transport=transport)


def _compat_endpoint(settings: Settings, name: str) -> tuple[str, str]:
    if name == "openai_compat":
        if not settings.base_url:
            raise ConfigError(
                "openai_compat needs a base URL: pass --base-url or set "
                "CONDUCTOR_OPENAI_COMPAT_BASE_URL (for example http://127.0.0.1:8000/v1)."
            )
        return settings.base_url, settings.openai_compat_api_key or ""
    if name == "groq":
        if not settings.groq_api_key:
            raise ConfigError("GROQ_API_KEY is not set.")
        return GROQ_BASE, settings.groq_api_key
    if name == "ollama":
        return settings.ollama_base_url, ""
    raise ConfigError(f"unknown OpenAI-compatible provider {name!r}")


@dataclass(frozen=True)
class ChainEntry:
    name: str
    model: str | None
    provider: ModelProvider


class ProviderChain:
    """Try each provider in order until one answers.

    The next entry runs only when the previous one raised `ProviderError`
    (after its own retries). The event log records who was asked
    (`fallback_from`, the primary's name) and who answered (`provider` and
    `model` on the response). `attempts` counts every call across the chain.
    """

    def __init__(self, entries: list[ChainEntry]) -> None:
        if not entries:
            raise ValueError("a provider chain needs at least one entry")
        self.entries = entries

    def complete(self, request: ModelRequest) -> ModelResponse:
        primary = self.entries[0].name
        spent = 0
        last: ProviderError | None = None
        for index, entry in enumerate(self.entries):
            asked = request
            if index > 0:
                asked = replace(request, provider=entry.name, model=entry.model or request.model)
            try:
                response = entry.provider.complete(asked)
            except ProviderError as exc:
                spent += exc.attempts
                last = exc
                continue
            attempts = spent + response.attempts
            if index == 0:
                return replace(response, attempts=attempts)
            return replace(
                response,
                provider=entry.name,
                model=response.model or asked.model,
                fallback_from=primary,
                attempts=attempts,
            )
        assert last is not None
        last.attempts = spent
        if len(self.entries) > 1:
            names = ", ".join(entry.name for entry in self.entries)
            raise type(last)(f"every provider failed ({names}); last: {last}", attempts=spent)
        raise last

    def close(self) -> None:
        for entry in self.entries:
            closer = getattr(entry.provider, "close", None)
            if callable(closer):
                closer()


class FallbackProvider(ProviderChain):
    """One primary and one fallback. Kept for callers that name both."""

    def __init__(
        self,
        *,
        primary: ModelProvider,
        fallback: ModelProvider,
        primary_name: str,
        fallback_name: str,
    ) -> None:
        super().__init__(
            [ChainEntry(primary_name, None, primary), ChainEntry(fallback_name, None, fallback)]
        )
        self.primary = primary
        self.fallback = fallback


class Router:
    """The stack `build_provider` returns. `candidates` feeds the budget projection."""

    def __init__(self, inner: ModelProvider, *, candidates: tuple[tuple[str, str], ...]) -> None:
        self.inner = inner
        self.candidates = candidates

    def complete(self, request: ModelRequest) -> ModelResponse:
        return self.inner.complete(request)

    def close(self) -> None:
        closer = getattr(self.inner, "close", None)
        if callable(closer):
            closer()


class CachingProvider:
    def __init__(self, inner: ModelProvider, store: Store, *, enabled: bool) -> None:
        self.inner = inner
        self.store = store
        self.enabled = enabled

    @property
    def candidates(self) -> tuple[tuple[str, str], ...] | None:
        found = getattr(self.inner, "candidates", None)
        return tuple(found) if found is not None else None

    def would_hit(self, request: ModelRequest) -> bool:
        """True when `complete` would answer from the cache without calling anyone."""

        return self.enabled and self.store.cache_get(request_cache_key(request)) is not None

    def complete(self, request: ModelRequest) -> ModelResponse:
        key = request_cache_key(request)
        if self.enabled:
            hit = self.store.cache_get(key)
            if hit is not None:
                cached = response_from_dict(hit)
                return ModelResponse(
                    content=cached.content,
                    tool_calls=cached.tool_calls,
                    input_tokens=cached.input_tokens,
                    output_tokens=cached.output_tokens,
                    model=cached.model,
                    provider=cached.provider,
                    raw_content=cached.raw_content,
                    stop_reason=cached.stop_reason,
                    cached=True,
                    fallback_from=cached.fallback_from,
                    attempts=0,
                    repaired=cached.repaired,
                )
        response = self.inner.complete(request)
        if self.enabled:
            self.store.cache_put(
                key,
                provider=request.provider,
                model=request.model,
                request=request_to_dict(request),
                response=response_to_dict(response),
            )
        return response


def request_cache_key(request: ModelRequest) -> str:
    return hashlib.sha256(canonical_json(request_to_dict(request)).encode()).hexdigest()


def request_to_dict(request: ModelRequest) -> dict[str, object]:
    body: dict[str, object] = {
        "provider": request.provider,
        "model": request.model,
        "system": request.system,
        "temperature": request.temperature,
        "max_output_tokens": request.max_output_tokens,
        "thinking": request.thinking,
        "effort": request.effort,
        "cache_salt": request.cache_salt,
        "messages": [message_to_dict(message) for message in request.messages],
        "tools": [tool_spec_to_dict(spec) for spec in request.tools],
    }
    # Added only when set, so every key computed before these fields existed
    # is unchanged and old cache rows still hit.
    if request.response_schema is not None:
        body["response_schema"] = request.response_schema
    if request.base_url:
        body["base_url"] = request.base_url.rstrip("/")
    return body
