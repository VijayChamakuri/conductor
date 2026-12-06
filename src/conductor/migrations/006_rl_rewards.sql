-- RL episodes (ADR 0015). Each episode is an ordinary run in `events`:
-- RunStarted (the task prompt), ModelRequested and ModelResponded (the
-- completion and its tokens), RunCompleted. The reward is a verdict about
-- that run, computed afterwards in the sandbox, so it lives here, keyed by
-- run, and the append-only log and the fold are unchanged.

CREATE TABLE rl_rewards (
    run_id UUID PRIMARY KEY REFERENCES runs (id),
    task_id TEXT NOT NULL,
    split TEXT NOT NULL CHECK (split IN ('train', 'heldout')),
    phase TEXT NOT NULL CHECK (phase IN ('train', 'eval')),
    label TEXT NOT NULL,
    model TEXT NOT NULL,
    adapter TEXT,
    reward DOUBLE PRECISION NOT NULL,
    correct BOOLEAN NOT NULL,
    format_ok BOOLEAN NOT NULL,
    passed INTEGER NOT NULL,
    cases INTEGER NOT NULL,
    detail TEXT NOT NULL,
    git_sha TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX rl_rewards_task_idx ON rl_rewards (task_id);
