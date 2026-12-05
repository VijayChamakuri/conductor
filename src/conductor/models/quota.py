"""A shared provider/model request and input-token bucket with Pacific RPD."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as midnight
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from conductor.models.base import ProviderError
from conductor.models.timing import exclude_model_wait

if TYPE_CHECKING:
    from conductor.store import Store

# https://ai.google.dev/gemini-api/docs/models
GEMINI_FLASH_LITE = "gemini-3.5-flash-lite"
GEMINI_31_FLASH_LITE = "gemini-3.1-flash-lite"
PACIFIC = ZoneInfo("America/Los_Angeles")


class DailyQuotaExceeded(Exception):
    """The job is still open and can be claimed after the indicated time."""

    def __init__(self, resume_at: datetime, *, provider_sent: bool = False) -> None:
        super().__init__("daily model quota exhausted")
        self.resume_at = resume_at
        self.provider_sent = provider_sent


def next_reset(now: datetime) -> datetime:
    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, midnight.min, PACIFIC).astimezone(UTC)


@dataclass(frozen=True)
class Quota:
    rpm: int = 15
    tpm: int = 250_000
    rpd: int = 500

    def __post_init__(self) -> None:
        if min(self.rpm, self.tpm, self.rpd) < 1:
            raise ValueError("RPM, TPM, and RPD must be positive")


@dataclass(frozen=True)
class Bucket:
    updated_at: datetime
    request_budget: float
    token_budget: float
    quota_day: date
    requests_today: int
    blocked_until: datetime | None = None

    def take(self, quota: Quota, now: datetime, tokens: int) -> tuple[Bucket | None, float]:
        day = now.astimezone(PACIFIC).date()
        today = self.requests_today if day == self.quota_day else 0
        if today >= quota.rpd or (self.blocked_until is not None and now < self.blocked_until):
            raise DailyQuotaExceeded(max(next_reset(now), self.blocked_until or now))
        elapsed = max(0.0, (now - self.updated_at).total_seconds())
        requests = min(quota.rpm, self.request_budget + elapsed * quota.rpm / 60)
        capacity = min(quota.tpm, self.token_budget + elapsed * quota.tpm / 60)
        wait = max((1 - requests) * 60 / quota.rpm, (tokens - capacity) * 60 / quota.tpm)
        if wait > 0:
            return None, wait
        return Bucket(max(now, self.updated_at), requests - 1, capacity - tokens, day, today + 1), 0


def utcnow() -> datetime:
    return datetime.now(UTC)


class QuotaLimiter:
    def __init__(
        self,
        store: Store,
        provider: str,
        model: str,
        quota: Quota,
        *,
        clock: Callable[[], datetime] = utcnow,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.store = store
        self.key = (provider, model)
        self.quota = quota
        self.clock = clock
        self.sleep = sleep

    def acquire(self, tokens: int) -> None:
        if tokens < 0 or tokens > self.quota.tpm:
            raise ProviderError("request cannot fit in the model TPM bucket", attempts=0)
        with exclude_model_wait():
            while wait := self._take(tokens):
                self.sleep(max(wait, 0.001))

    def _take(self, tokens: int) -> float:
        with self.store._connection() as conn:
            now = self.clock()
            conn.execute(
                """
                INSERT INTO model_quota
                    (provider, model, updated_at, request_budget, token_budget, quota_day)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (*self.key, now, self.quota.rpm, self.quota.tpm, now.astimezone(PACIFIC).date()),
            )
            row = conn.execute(
                """
                SELECT updated_at, request_budget, token_budget, quota_day,
                       requests_today, blocked_until
                FROM model_quota WHERE provider = %s AND model = %s FOR UPDATE
                """,
                self.key,
            ).fetchone()
            assert row is not None
            next_bucket, wait = Bucket(**row).take(self.quota, now, tokens)
            if next_bucket is not None:
                conn.execute(
                    """
                    UPDATE model_quota
                    SET updated_at = %s, request_budget = %s, token_budget = %s,
                        quota_day = %s, requests_today = %s, blocked_until = NULL
                    WHERE provider = %s AND model = %s
                    """,
                    (
                        next_bucket.updated_at,
                        next_bucket.request_budget,
                        next_bucket.token_budget,
                        next_bucket.quota_day,
                        next_bucket.requests_today,
                        *self.key,
                    ),
                )
            return wait

    def block_day(self) -> DailyQuotaExceeded:
        resume_at = next_reset(self.clock())
        with self.store._connection() as conn:
            conn.execute(
                "UPDATE model_quota SET blocked_until = %s WHERE provider = %s AND model = %s",
                (resume_at, *self.key),
            )
        return DailyQuotaExceeded(resume_at, provider_sent=True)
