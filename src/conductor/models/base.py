"""The only method the agent loop needs from a model."""

from __future__ import annotations

from typing import Protocol

from conductor.messages import ModelRequest, ModelResponse


class ProviderError(Exception):
    """The provider refused the request or returned something we cannot use.

    The message is stored on `RunFailed`. It must not contain API keys.
    """


class ModelProvider(Protocol):
    def complete(self, request: ModelRequest) -> ModelResponse: ...
