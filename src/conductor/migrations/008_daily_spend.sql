-- Global daily spend guard (ADR 0018). Before every uncached paid model
-- call the worker reserves the call's worst-case cost here, under one
-- advisory lock, and refuses the call when the UTC day's recorded spend
-- plus open reservations would cross CONDUCTOR_DAILY_SPEND_CAP_USD. After
-- the call the row is settled with the billed cost. A row left unsettled
-- (a crash mid-call) keeps counting its ceiling: the guard fails closed.

CREATE TABLE spend_ledger (
    id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    day DATE NOT NULL,
    ceiling_usd NUMERIC NOT NULL CHECK (ceiling_usd >= 0),
    cost_usd NUMERIC CHECK (cost_usd >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at TIMESTAMPTZ
);

CREATE INDEX spend_ledger_day_idx ON spend_ledger (day);
