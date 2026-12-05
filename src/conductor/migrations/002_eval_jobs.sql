-- Jobs a future TypeScript orchestrator can insert. A Python worker claims
-- one row with SKIP LOCKED. This file does not start that orchestrator.
-- The payload is JSON the worker already understands (conductor.eval.job/v1).

CREATE TABLE eval_jobs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_id UUID NOT NULL,
    task_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'claimed', 'done', 'failed')),
    result JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);

CREATE INDEX eval_jobs_queued_idx ON eval_jobs (id) WHERE status = 'queued';

-- Chunks for the search tool. Embeddings are a local hash, not a paid API.
CREATE TABLE code_chunks (
    scope TEXT NOT NULL,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    embedding vector(32) NOT NULL,
    PRIMARY KEY (scope, path)
);
