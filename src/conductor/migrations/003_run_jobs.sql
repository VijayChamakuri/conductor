-- The run queue. See docs/adr/0011-typescript-api-python-workers.md.
--
-- The TypeScript API inserts one queued row in the same transaction as the
-- run and its RunStarted event. A Python worker claims a row with one
-- UPDATE ... FOR UPDATE SKIP LOCKED statement, which also sets the lease and
-- counts the attempt. The worker renews `lease_expires_at` while it drives the
-- run. The orchestrator in the API requeues a row whose lease expired, or
-- fails it once `attempts` reaches `max_attempts`.
--
-- `kind` is 'run' today. 'eval' is reserved so eval attempts can move onto the
-- same queue later; `eval_jobs` stays separate until then (ADR 0011).

CREATE TABLE run_jobs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs (id),
    kind TEXT NOT NULL DEFAULT 'run' CHECK (kind IN ('run', 'eval')),
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'canceled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT run_jobs_attempts_le_max CHECK (attempts <= max_attempts),
    -- A lease exists exactly while the job is running.
    CONSTRAINT run_jobs_lease_iff_running CHECK (
        (state = 'running') = (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CONSTRAINT run_jobs_unleased_when_idle CHECK (
        state = 'running' OR (lease_owner IS NULL AND lease_expires_at IS NULL)
    )
);

-- The claim scans queued rows oldest first.
CREATE INDEX run_jobs_claim_idx ON run_jobs (created_at, id) WHERE state = 'queued';

-- The orchestrator scans running rows by lease expiry.
CREATE INDEX run_jobs_lease_idx ON run_jobs (lease_expires_at) WHERE state = 'running';

-- At most one live job per run. A resume of a run that already has one is a no-op.
CREATE UNIQUE INDEX run_jobs_one_live_per_run
    ON run_jobs (run_id)
    WHERE state IN ('queued', 'running');
