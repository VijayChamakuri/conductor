-- Day 1 schema.
--
-- `events` is the run. Rows are inserted and never updated or deleted; the
-- triggers below make that a database rule, not a convention the application
-- hopes to remember. Sequence numbers are unique per run so two workers
-- cannot both claim "step 4".
--
-- `runs` is a projection header: id, task, workspace, and the non-secret
-- config snapshot. Its status column is updated when a terminal event is
-- appended so a future listing query does not have to fold every log. The
-- fold of `events` is still the authority. `show` uses the fold.
--
-- `llm_cache` stores model responses keyed on the normalized request. It is
-- not part of the run log. Reruns read it so eval does not pay twice.
--
-- pgvector is created now so a later migration can add an embedding column
-- without replacing the server. Nothing in Day 1 writes a vector.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE runs (
    id UUID PRIMARY KEY,
    task TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'budget_exceeded')),
    workspace_dir TEXT NOT NULL,
    config JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs (id),
    seq INTEGER NOT NULL CHECK (seq > 0),
    type TEXT NOT NULL CHECK (type IN (
        'RunStarted',
        'ModelRequested',
        'ModelResponded',
        'ToolCalled',
        'Observation',
        'BudgetExceeded',
        'RunCompleted',
        'RunFailed'
    )),
    payload JSONB NOT NULL,
    idempotency_key TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT events_run_seq_uq UNIQUE (run_id, seq)
);

-- One observation per tool application. A retried insert conflicts instead
-- of recording a second result. NULL keys (every event that is not an
-- observation) are allowed to repeat.
CREATE UNIQUE INDEX events_idempotency_key_uq
    ON events (run_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE llm_cache (
    cache_key TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    request JSONB NOT NULL,
    response JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION conductor_reject_event_mutation() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'events are append-only (rejected %)', TG_OP;
END;
$$;

CREATE TRIGGER events_append_only_row
    BEFORE UPDATE OR DELETE ON events
    FOR EACH ROW
    EXECUTE FUNCTION conductor_reject_event_mutation();

CREATE TRIGGER events_append_only_truncate
    BEFORE TRUNCATE ON events
    FOR EACH STATEMENT
    EXECUTE FUNCTION conductor_reject_event_mutation();
