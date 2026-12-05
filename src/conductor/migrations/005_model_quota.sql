ALTER TABLE run_jobs ADD COLUMN not_before timestamptz;

CREATE TABLE model_quota (
    provider text NOT NULL,
    model text NOT NULL,
    updated_at timestamptz NOT NULL,
    request_budget double precision NOT NULL CHECK (request_budget >= 0),
    token_budget double precision NOT NULL CHECK (token_budget >= 0),
    quota_day date NOT NULL,
    requests_today integer NOT NULL DEFAULT 0,
    blocked_until timestamptz,
    PRIMARY KEY (provider, model)
);

CREATE TABLE model_requests (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    provider text NOT NULL,
    model text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    ceiling_usd numeric NOT NULL CHECK (ceiling_usd >= 0),
    input_tokens integer,
    output_tokens integer,
    cost_usd numeric CHECK (cost_usd >= 0),
    status text NOT NULL DEFAULT 'sent'
);
CREATE INDEX model_requests_run_idx ON model_requests (run_id, id);
