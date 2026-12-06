"""Retries with exponential backoff and full jitter.

A retryable failure (429, 5xx, timeout, connection error) waits and tries
again, up to `max_attempts` calls in all. The wait is the server's
Retry-After when it sent one (capped), otherwise a uniform draw from
[0, min(max_delay, base_delay * 2 ** (attempt - 1))] ("full jitter"), so a
crowd of workers that failed together does not retry together. Any other
4xx is raised at once.

Retries happen inside one `complete` call, before the loop appends
anything. A step that needed three tries is still one ModelRequested and one
ModelResponded, with `attempts: 3` on the response.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from conductor.messages import ModelRequest, ModelResponse
from conductor.models.base import ModelProvider, ProviderError, RetryableProviderError
from conductor.models.timing import exclude_model_wait
from conductor.otel import model_labels, span


@dataclass
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 20.0
    # A Retry-After longer than this is cut to it.
    max_retry_after: float = 60.0
    sleep: Callable[[float], None] = time.sleep
    rng: random.Random = field(default_factory=random.Random)

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

    def delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_retry_after)
        ceiling = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        return self.rng.uniform(0, ceiling)


class RetryingProvider:
    def __init__(self, inner: ModelProvider, policy: RetryPolicy | None = None) -> None:
        self.inner = inner
        self.policy = policy or RetryPolicy()

    def complete(self, request: ModelRequest) -> ModelResponse:
        spent = 0
        for attempt in range(1, self.policy.max_attempts + 1):
            try:
                labels = model_labels(request.provider, request.model)
                with span("conductor.model.attempt", retry_attempt=attempt, **labels):
                    response = self.inner.complete(request)
            except RetryableProviderError as exc:
                spent += exc.attempts
                if attempt == self.policy.max_attempts:
                    raise ProviderError(
                        f"{exc} (gave up after {attempt} attempts)",
                        status=exc.status,
                        attempts=spent,
                    ) from exc
                with exclude_model_wait():
                    self.policy.sleep(self.policy.delay(attempt, exc.retry_after))
                continue
            except ProviderError as exc:
                exc.attempts += spent
                raise
            return replace(response, attempts=spent + response.attempts)
        raise AssertionError("unreachable")

    def close(self) -> None:
        closer = getattr(self.inner, "close", None)
        if callable(closer):
            closer()
