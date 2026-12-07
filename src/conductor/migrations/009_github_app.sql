-- GitHub App deliveries (ADR 0018, docs/github-app.md). One row per webhook
-- delivery id, whatever happened to it, so a redelivery is a no-op and
-- `conductor deploy report` can count what was received. An accepted
-- delivery starts one triage run; its single issue comment is tracked here.
--   comment_state: pending (run not finished) -> dry_run (rendered, stored,
--   not posted) | posting -> posted | failed. `posting` is committed before
--   the GitHub call, so a crash mid-post never posts twice.

CREATE TABLE github_deliveries (
    delivery_id TEXT PRIMARY KEY,
    event TEXT NOT NULL,
    action TEXT,
    repo TEXT,
    issue_number INTEGER,
    installation_id BIGINT,
    sender TEXT,
    outcome TEXT NOT NULL,
    run_id UUID REFERENCES runs (id) ON DELETE SET NULL,
    comment_state TEXT
        CHECK (comment_state IN ('pending', 'dry_run', 'posting', 'posted', 'failed')),
    comment_body TEXT,
    comment_url TEXT,
    comment_error TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    commented_at TIMESTAMPTZ
);

CREATE INDEX github_deliveries_repo_day_idx ON github_deliveries (repo, received_at)
    WHERE run_id IS NOT NULL;
CREATE INDEX github_deliveries_pending_idx ON github_deliveries (comment_state)
    WHERE comment_state = 'pending';
