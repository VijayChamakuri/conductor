"""Record every network dispatch and reserve Haiku spend before it happens."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

from conductor.budget import worst_case
from conductor.messages import ModelRequest, ModelResponse
from conductor.models.base import ModelProvider, ProviderError
from conductor.models.quota import (
    GEMINI_31_FLASH_LITE,
    GEMINI_FLASH_LITE,
    DailyQuotaExceeded,
)
from conductor.pricing import estimate_cost_usd
from conductor.session import close_resource
from conductor.store import Store
from conductor.swebench.estimate import RUN_CAP

# Standard paid tier for text input and output (including thinking), per million.
# https://ai.google.dev/gemini-api/docs/pricing
GEMINI_LIST_PRICES = {
    GEMINI_31_FLASH_LITE: (Decimal("0.25"), Decimal("1.50")),
    GEMINI_FLASH_LITE: (Decimal("0.30"), Decimal("2.50")),
}


class ReservationExhausted(ProviderError):
    def __init__(self, reason: str) -> None:
        self.error_type = reason
        super().__init__("model request reservation limit reached", attempts=0)


class RequestLedger:
    def __init__(self, store: Store, run_id: UUID) -> None:
        self.store = store
        self.run_id = run_id

    def reserve(self, request: ModelRequest, max_calls: int) -> int:
        paid = request.provider == "anthropic"
        _, ceiling = (
            worst_case(request, [(request.provider, request.model)], None)
            if paid
            else (0, Decimal(0))
        )
        with self.store._connection() as conn:
            conn.execute("SELECT id FROM runs WHERE id = %s FOR UPDATE", (self.run_id,))
            totals = conn.execute(
                """
                SELECT count(*) AS calls, coalesce(sum(coalesce(cost_usd, ceiling_usd)), 0) AS usd
                FROM model_requests WHERE run_id = %s AND status != 'skipped'
                """,
                (self.run_id,),
            ).fetchone()
            assert totals is not None
            if totals["calls"] >= max_calls:
                raise ReservationExhausted("model_call_budget")
            if paid and totals["usd"] + ceiling > RUN_CAP:
                raise ReservationExhausted("model_request_budget")
            row = conn.execute(
                """
                INSERT INTO model_requests (run_id, provider, model, ceiling_usd)
                VALUES (%s, %s, %s, %s) RETURNING id
                """,
                (self.run_id, request.provider, request.model, ceiling),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def finish(
        self, request_id: int, status: str, *, response: ModelResponse | None = None
    ) -> None:
        cost = None
        if response is not None:
            cost = (
                estimate_cost_usd(
                    "anthropic", response.model, response.input_tokens, response.output_tokens
                )
                if response.provider == "anthropic"
                else Decimal(0)
            )
        elif status in {"skipped", "rejected"}:
            cost = Decimal(0)

        with self.store._connection() as conn:
            conn.execute(
                """
                UPDATE model_requests
                SET status = %s, cost_usd = %s, input_tokens = %s, output_tokens = %s
                WHERE id = %s
                """,
                (
                    status,
                    cost,
                    response.input_tokens if response else None,
                    response.output_tokens if response else None,
                    request_id,
                ),
            )

    def results(self) -> list[dict[str, Any]]:
        with self.store._connection() as conn:
            rows = conn.execute(
                """
                SELECT status, started_at, input_tokens, output_tokens, cost_usd, ceiling_usd
                FROM model_requests WHERE run_id = %s AND status != 'skipped' ORDER BY id
                """,
                (self.run_id,),
            ).fetchall()
        return rows


class MeteredProvider:
    """Wrap an adapter before retries so each physical call counts separately."""

    def __init__(self, inner: ModelProvider, ledger: RequestLedger, max_calls: int) -> None:
        self.inner = inner
        self.ledger = ledger
        self.max_calls = max_calls

    def complete(self, request: ModelRequest) -> ModelResponse:
        request_id = self.ledger.reserve(request, self.max_calls)
        try:
            response = self.inner.complete(request)
        except DailyQuotaExceeded as exc:
            self.ledger.finish(request_id, "rejected" if exc.provider_sent else "skipped")
            raise
        except ProviderError as exc:
            if not exc.attempts:
                self.ledger.finish(request_id, "skipped")
            elif exc.status is not None and 400 <= exc.status < 500:
                self.ledger.finish(request_id, "rejected")
            else:
                # A dropped connection may have consumed credits. Keep the reservation.
                self.ledger.finish(request_id, "unreported")
            raise
        self.ledger.finish(request_id, "reported", response=response)
        return response

    def close(self) -> None:
        close_resource(self.inner)
