"""The only method the agent loop needs from a model, and the errors it raises."""

from __future__ import annotations

from typing import Protocol

from conductor.messages import ModelRequest, ModelResponse


class ProviderError(Exception):
    """The provider refused the request or returned something we cannot use.

    The message is stored on `RunFailed`. It must not contain API keys.
    `attempts` is how many provider calls were made before giving up; the
    retry and fallback wrappers fill it in. `error_type` lands on `RunFailed`
    so a reader can tell a refused request from a malformed answer.
    """

    error_type = "provider"

    def __init__(self, message: str, *, status: int | None = None, attempts: int = 1) -> None:
        super().__init__(message)
        self.status = status
        self.attempts = attempts


class RetryableProviderError(ProviderError):
    """429, a 5xx, a timeout, or a dropped connection. Worth another try.

    `retry_after` is the server's Retry-After in seconds, when it sent one.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        attempts: int = 1,
    ) -> None:
        super().__init__(message, status=status, attempts=attempts)
        self.retry_after = retry_after


class StructuredOutputError(ProviderError):
    """The final answer did not match the requested JSON Schema, even after one repair."""

    error_type = "structured_output"


class ModelProvider(Protocol):
    def complete(self, request: ModelRequest) -> ModelResponse: ...
