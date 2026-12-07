"""The global daily spend guard (ADR 0018).

Per-run caps (`budget.py`) bound one run. This bounds every run on the
node together: before each uncached paid model call, the worker reserves
the call's worst-case cost for the current UTC day in `spend_ledger`. The
reservation is refused when the day's settled spend plus open reservations
plus this call would cross `CONDUCTOR_DAILY_SPEND_CAP_USD` (default 1.00).
A refused call ends the run with BudgetExceeded, reason `daily_spend_cap`.

Reservations are taken under one transaction-scoped advisory lock, so two
workers racing at the cap cannot both pass. After the call the row is
settled with the billed cost. A provider error before any request was sent
settles at zero; any other error keeps the ceiling, because a dropped
connection may still have been billed. A crash between reserve and settle
leaves the ceiling counted: the guard fails closed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

import psycopg

from conductor.config import ConfigError
from conductor.store import Store

DEFAULT_DAILY_CAP_USD = Decimal("1.00")
ENV_VAR = "CONDUCTOR_DAILY_SPEND_CAP_USD"
REASON = "daily_spend_cap"
# pg_advisory_xact_lock key: any constant shared by every worker.
_LOCK_KEY = 0x636F6E6475637472


def daily_cap(env: Mapping[str, str]) -> Decimal:
    raw = env.get(ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_DAILY_CAP_USD
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ConfigError(f"{ENV_VAR} must be a decimal number of USD, got {raw!r}") from exc
    if not value.is_finite() or value < 0:
        raise ConfigError(f"{ENV_VAR} must be >= 0, got {raw!r}")
    return value


def utc_today() -> date:
    return datetime.now(UTC).date()


class DailySpendGuard:
    def __init__(self, store: Store, cap: Decimal, today: Callable[[], date] = utc_today) -> None:
        self.store = store
        self.cap = cap
        self.today = today

    def reserve(self, run_id: UUID, ceiling_usd: Decimal) -> int | None:
        """Reserve `ceiling_usd` for today. None means the cap refuses the call."""

        day = self.today()
        # One transaction: the lock is held until the reservation commits.
        with self.store._connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
            committed = self._committed(conn, day)
            if committed + ceiling_usd > self.cap:
                return None
            row = conn.execute(
                "INSERT INTO spend_ledger (run_id, day, ceiling_usd) VALUES (%s, %s, %s) "
                "RETURNING id",
                (run_id, day, ceiling_usd),
            ).fetchone()
        assert row is not None
        return int(row["id"])

    def settle(self, reservation: int, cost_usd: Decimal) -> None:
        with self.store._connection() as conn:
            conn.execute(
                "UPDATE spend_ledger SET cost_usd = %s, settled_at = now() "
                "WHERE id = %s AND cost_usd IS NULL",
                (cost_usd, reservation),
            )

    def committed_today(self) -> Decimal:
        with self.store._connection() as conn:
            return self._committed(conn, self.today())

    @staticmethod
    def _committed(conn: psycopg.Connection[dict[str, Any]], day: date) -> Decimal:
        row = conn.execute(
            "SELECT coalesce(sum(coalesce(cost_usd, ceiling_usd)), 0) AS usd "
            "FROM spend_ledger WHERE day = %s",
            (day,),
        ).fetchone()
        assert row is not None
        return Decimal(row["usd"])
