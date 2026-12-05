"""Choose a provider and cache its responses.

The cache key is a hash of the normalized request: provider, model, system
prompt, messages, tool schemas, and the sampling knobs. A cache hit returns
the recorded response and does not call the provider. The loop then bills
that step at zero dollars, which is what makes an eval rerun free.

The cache row is committed before `complete` returns. If the process is
killed after the provider answered and before the event is appended, resume
reads the cache instead of paying again.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace

import httpx

from conductor.canonical import canonical_json
from conductor.config import ConfigError, Settings
from conductor.messages import (
    ModelRequest,
    ModelResponse,
    message_to_dict,
    response_from_dict,
    response_to_dict,
    tool_spec_to_dict,
)
from conductor.models.anthropic import AnthropicProvider
from conductor.models.base import ModelProvider, ProviderError
from conductor.models.fake import FakeProvider
from conductor.models.openai_compat import OpenAICompatProvider
from conductor.store import Store

OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
GROQ_BASE = "https://api.groq.com/openai/v1"
GEMINI_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"


def build_provider(
    settings: Settings,
    *,
    provider: str | None = None,
    model: str | None = None,
    client: httpx.Client | None = None,
) -> ModelProvider:
    """Build the provider named by the run.

    `model` is accepted so callers can pass the run's recorded model. The
    request itself carries the model id; the adapters do not store it.
    """

    del model  # The ModelRequest carries the id. Kept so callers read clearly.
    name = provider or settings.provider
    primary = _build_named(settings, name, client=client)
    fallback_name = settings.fallback.strip().lower()
    if not fallback_name or fallback_name == name:
        return primary
    fallback = _build_named(settings, fallback_name, client=client)
    return FallbackProvider(
        primary=primary,
        fallback=fallback,
        primary_name=name,
        fallback_name=fallback_name,
    )


def _build_named(
    settings: Settings,
    name: str,
    *,
    client: httpx.Client | None,
) -> ModelProvider:
    if name == "fake":
        return FakeProvider()
    if name == "anthropic":
        if not settings.anthropic_api_key:
            raise ConfigError(
                "ANTHROPIC_API_KEY is not set. Add it to .env, or run with "
                "--provider fake (no key) or --provider ollama."
            )
        return AnthropicProvider(api_key=settings.anthropic_api_key, client=client)
    if name in {"openai", "groq", "ollama", "gemini"}:
        base_url, api_key = _compat_endpoint(settings, name)
        return OpenAICompatProvider(
            provider_name=name,
            api_key=api_key,
            base_url=base_url,
            client=client,
        )
    raise ConfigError(f"unknown provider {name!r}")


class FallbackProvider:
    """Try the primary provider, then one fallback.

    The fallback runs only when the primary raises `ProviderError` before a
    response exists. The event log records who was asked (`fallback_from`)
    and who answered (`provider` on the response). A cache hit is not a
    fallback: the stored response is returned as-is.
    """

    def __init__(
        self,
        *,
        primary: ModelProvider,
        fallback: ModelProvider,
        primary_name: str,
        fallback_name: str,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.primary_name = primary_name
        self.fallback_name = fallback_name

    def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            return self.primary.complete(request)
        except ProviderError:
            response = self.fallback.complete(request)
            return replace(
                response,
                provider=self.fallback_name,
                fallback_from=self.primary_name,
            )

    def close(self) -> None:
        for item in (self.primary, self.fallback):
            closer = getattr(item, "close", None)
            if callable(closer):
                closer()


def _compat_endpoint(settings: Settings, name: str) -> tuple[str, str]:
    if name == "openai":
        if not settings.openai_api_key:
            raise ConfigError("OPENAI_API_KEY is not set.")
        return settings.openai_base_url or OPENAI_DEFAULT_BASE, settings.openai_api_key
    if name == "groq":
        if not settings.groq_api_key:
            raise ConfigError("GROQ_API_KEY is not set.")
        return GROQ_BASE, settings.groq_api_key
    if name == "gemini":
        if not settings.gemini_api_key:
            raise ConfigError("GEMINI_API_KEY is not set.")
        return GEMINI_OPENAI_BASE, settings.gemini_api_key
    if name == "ollama":
        return settings.ollama_base_url, settings.openai_api_key or "ollama"
    raise ConfigError(f"unknown OpenAI-compatible provider {name!r}")


class CachingProvider:
    def __init__(self, inner: ModelProvider, store: Store, *, enabled: bool) -> None:
        self.inner = inner
        self.store = store
        self.enabled = enabled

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
    body = {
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
    return hashlib.sha256(canonical_json(body).encode()).hexdigest()


def request_to_dict(request: ModelRequest) -> dict[str, object]:
    return {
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
