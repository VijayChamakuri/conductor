"""One POST, classified.

Every adapter sends JSON and reads JSON. This is where an HTTP outcome turns
into either a payload or a typed error: 429, 5xx, timeouts, and connection
errors are `RetryableProviderError`; any other 4xx is a plain
`ProviderError` and is not retried. Secrets are scrubbed from every message.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from conductor.models.base import ProviderError, RetryableProviderError


def post_json(
    client: httpx.Client,
    url: str,
    *,
    provider: str,
    headers: dict[str, str],
    body: dict[str, Any],
    secrets: Iterable[str] = (),
    check_error: Callable[[httpx.Response], None] | None = None,
) -> dict[str, Any]:
    hidden = [secret for secret in secrets if secret]
    try:
        response = client.post(url, headers=headers, json=body)
    except httpx.TimeoutException as exc:
        raise RetryableProviderError(
            f"{provider} request timed out: {_scrub(exc, hidden)}"
        ) from exc
    except httpx.TransportError as exc:
        raise RetryableProviderError(
            f"{provider} connection failed: {_scrub(exc, hidden)}"
        ) from exc
    status = response.status_code
    if status >= 400:
        if check_error is not None:
            check_error(response)
        detail = _scrub(response.text[:500], hidden)
        message = f"{provider} HTTP {status}: {detail}"
        if status == 429 or status >= 500:
            raise RetryableProviderError(
                message, status=status, retry_after=retry_after_seconds(response.headers)
            )
        raise ProviderError(message, status=status)
    try:
        payload = response.json()
    except ValueError as exc:
        raise ProviderError(f"{provider} returned a non-JSON body") from exc
    if not isinstance(payload, dict):
        raise ProviderError(f"{provider} returned a JSON value that was not an object")
    return payload


def retry_after_seconds(headers: httpx.Headers, *, now: datetime | None = None) -> float | None:
    """Retry-After as seconds: delta-seconds or an HTTP date. None when absent or unreadable."""

    raw = headers.get("retry-after")
    if raw is None:
        return None
    raw = raw.strip()
    try:
        return max(float(raw), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    return max((when - current).total_seconds(), 0.0)


def _scrub(value: object, secrets: list[str]) -> str:
    text = str(value)
    for secret in secrets:
        text = text.replace(secret, "***")
    return text
