-- Playground (ADR 0018). Sessions store only a SHA-256 of the cookie token.
-- playground_runs ties a run to the signed-in user, for the per-user daily
-- limit and so a user can read only their own traces.

CREATE TABLE playground_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    user_name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE playground_runs (
    run_id UUID PRIMARY KEY REFERENCES runs (id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX playground_runs_user_day_idx ON playground_runs (user_id, created_at);
