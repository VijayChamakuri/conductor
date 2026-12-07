/** Runs, their events, and their jobs in Postgres. */

import { randomUUID } from "node:crypto";

import { transaction, type Client, type Pool } from "./db.js";
import { newJob, transition, type Job as MachineJob, type JobState } from "./machine.js";
import { buildRunStart } from "./runStarted.js";
import type { CreateRunRequest, Event, Job, Run } from "./schemas.js";

export class NotFound extends Error {}
export class Conflict extends Error {}

interface JobRow {
  id: string;
  run_id: string;
  kind: "run" | "eval";
  state: JobState;
  attempts: number;
  max_attempts: number;
  lease_owner: string | null;
  lease_expires_at: Date | null;
  last_error: string | null;
  created_at: Date;
  updated_at: Date;
}

interface RunRow {
  id: string;
  task: string;
  status: Run["status"];
  workspace_dir: string;
  config: Record<string, unknown>;
  created_at: Date;
  updated_at: Date;
}

interface EventRow {
  seq: number;
  type: Event["type"];
  payload: Record<string, unknown>;
  idempotency_key: string | null;
  created_at: Date;
}

export const JOB_COLUMNS = `id, run_id, kind, state, attempts, max_attempts, lease_owner,
  lease_expires_at, last_error, created_at, updated_at`;

export function jobFromRow(row: JobRow): Job {
  return {
    // BIGINT arrives as a string. Job ids stay far below 2^53.
    id: Number(row.id),
    run_id: row.run_id,
    kind: row.kind,
    state: row.state,
    attempts: row.attempts,
    max_attempts: row.max_attempts,
    lease_owner: row.lease_owner,
    lease_expires_at: row.lease_expires_at?.toISOString() ?? null,
    last_error: row.last_error,
    created_at: row.created_at.toISOString(),
    updated_at: row.updated_at.toISOString(),
  };
}

export function machineJob(row: JobRow): MachineJob {
  return {
    state: row.state,
    attempts: row.attempts,
    maxAttempts: row.max_attempts,
    leaseOwner: row.lease_owner,
    leaseExpiresAt: row.lease_expires_at?.getTime() ?? null,
    lastError: row.last_error,
  };
}

/** Write a decided transition back to its row. */
export async function writeJob(client: Client, id: string, job: MachineJob): Promise<JobRow> {
  const result = await client.query<JobRow>(
    `UPDATE run_jobs
     SET state = $2, attempts = $3, lease_owner = $4,
         lease_expires_at = CASE WHEN $5::bigint IS NULL THEN NULL
                                 ELSE to_timestamp($5::bigint / 1000.0) END,
         last_error = $6, updated_at = now()
     WHERE id = $1
     RETURNING ${JOB_COLUMNS}`,
    [id, job.state, job.attempts, job.leaseOwner, job.leaseExpiresAt, job.lastError],
  );
  const row = result.rows[0];
  if (!row) {
    throw new NotFound(`job ${id}`);
  }
  return row;
}

function runFromRow(row: RunRow): Run {
  return {
    run_id: row.id,
    task: row.task,
    status: row.status,
    workspace_dir: row.workspace_dir,
    config: row.config,
    created_at: row.created_at.toISOString(),
    updated_at: row.updated_at.toISOString(),
  };
}

function eventFromRow(row: EventRow): Event {
  return {
    seq: row.seq,
    type: row.type,
    payload: row.payload,
    idempotency_key: row.idempotency_key,
    created_at: row.created_at.toISOString(),
  };
}

/** The run row, its RunStarted event, and a queued job: one commit, or none of them. */
export async function createRun(
  pool: Pool,
  spec: CreateRunRequest,
  systemPrompt: string,
  traceparent: string | null = null,
): Promise<{ runId: string; job: Job }> {
  return transaction(pool, (client) => insertRun(client, spec, systemPrompt, traceparent));
}

/** createRun inside a caller's transaction, for callers that check a limit first. */
export async function insertRun(
  client: Client,
  spec: CreateRunRequest,
  systemPrompt: string,
  traceparent: string | null = null,
): Promise<{ runId: string; job: Job }> {
  const runId = randomUUID();
  const start = buildRunStart(spec, runId, systemPrompt);
  const initial = newJob(spec.max_attempts);
  {
    await client.query(
      `INSERT INTO runs (id, task, status, workspace_dir, config)
       VALUES ($1, $2, 'running', $3, $4)`,
      [runId, spec.task, start.workspaceDir, start.config],
    );
    await client.query(
      `INSERT INTO events (run_id, seq, type, payload, idempotency_key)
       VALUES ($1, 1, 'RunStarted', $2, NULL)`,
      [runId, start.payload],
    );
    const job = await client.query<JobRow>(
      `INSERT INTO run_jobs (run_id, kind, state, max_attempts, traceparent)
       VALUES ($1, 'run', $2, $3, $4)
       RETURNING ${JOB_COLUMNS}`,
      [runId, initial.state, initial.maxAttempts, traceparent],
    );
    const row = job.rows[0];
    if (!row) {
      throw new Error("insert into run_jobs returned no row");
    }
    return { runId, job: jobFromRow(row) };
  }
}

export async function listRuns(
  pool: Pool,
  limit: number,
): Promise<(Run & { job_state: JobState | null })[]> {
  const result = await pool.query<RunRow & { job_state: JobState | null }>(
    `SELECT r.id, r.task, r.status, r.workspace_dir, r.config, r.created_at, r.updated_at,
            j.state AS job_state
     FROM runs r
     LEFT JOIN LATERAL (
       SELECT state FROM run_jobs WHERE run_id = r.id ORDER BY id DESC LIMIT 1
     ) j ON true
     ORDER BY r.created_at DESC, r.id
     LIMIT $1`,
    [limit],
  );
  return result.rows.map((row) => ({ ...runFromRow(row), job_state: row.job_state }));
}

export async function getRun(
  pool: Pool,
  runId: string,
): Promise<{ run: Run; job: Job | null; events: Event[] }> {
  const run = await pool.query<RunRow>(
    `SELECT id, task, status, workspace_dir, config, created_at, updated_at
     FROM runs WHERE id = $1`,
    [runId],
  );
  const header = run.rows[0];
  if (!header) {
    throw new NotFound(`no run with id ${runId}`);
  }
  const [job, events] = await Promise.all([
    pool.query<JobRow>(
      `SELECT ${JOB_COLUMNS} FROM run_jobs WHERE run_id = $1 ORDER BY id DESC LIMIT 1`,
      [runId],
    ),
    pool.query<EventRow>(
      `SELECT seq, type, payload, idempotency_key, created_at
       FROM events WHERE run_id = $1 ORDER BY seq`,
      [runId],
    ),
  ]);
  const latest = job.rows[0];
  return {
    run: runFromRow(header),
    job: latest ? jobFromRow(latest) : null,
    events: events.rows.map(eventFromRow),
  };
}

async function lockRun(client: Client, runId: string): Promise<RunRow> {
  // Same row lock the Python store takes before an append.
  const result = await client.query<RunRow>(
    `SELECT id, task, status, workspace_dir, config, created_at, updated_at
     FROM runs WHERE id = $1 FOR UPDATE`,
    [runId],
  );
  const row = result.rows[0];
  if (!row) {
    throw new NotFound(`no run with id ${runId}`);
  }
  return row;
}

async function liveJob(client: Client, runId: string): Promise<JobRow | undefined> {
  const result = await client.query<JobRow>(
    `SELECT ${JOB_COLUMNS} FROM run_jobs
     WHERE run_id = $1 AND state IN ('queued', 'running')
     FOR UPDATE`,
    [runId],
  );
  return result.rows[0];
}

export const CANCEL_ERROR = "canceled via API";

/**
 * Close a run: append RunFailed and set runs.status, inside the caller's
 * transaction. The caller must already hold the run row lock (FOR UPDATE),
 * the same lock the Python store takes before any append, and must have
 * checked that the run is still running.
 */
export async function appendRunFailed(
  client: Client,
  runId: string,
  payload: Record<string, unknown>,
): Promise<void> {
  const next = await client.query<{ seq: number }>(
    "SELECT COALESCE(MAX(seq), 0) + 1 AS seq FROM events WHERE run_id = $1",
    [runId],
  );
  await client.query(
    `INSERT INTO events (run_id, seq, type, payload, idempotency_key)
     VALUES ($1, $2, 'RunFailed', $3, NULL)`,
    [runId, next.rows[0]?.seq ?? 1, payload],
  );
  await client.query("UPDATE runs SET status = 'failed', updated_at = now() WHERE id = $1", [
    runId,
  ]);
}

/**
 * Close the run with RunFailed and cancel its live job.
 *
 * A worker inside a step finds the run closed at its next append
 * (conductor.store.RunClosed) and stops; its own job update is guarded on
 * `state = 'running'` and changes nothing.
 */
export async function cancelRun(
  pool: Pool,
  runId: string,
): Promise<{ status: Run["status"]; job: Job | null; terminalSeconds: number | null }> {
  return transaction(pool, async (client) => {
    const run = await lockRun(client, runId);
    const live = await liveJob(client, runId);
    if (run.status !== "running" && !live) {
      throw new Conflict(`run ${runId} is already ${run.status}`);
    }
    let status = run.status;
    let terminalSeconds = null;
    if (run.status === "running") {
      await appendRunFailed(client, runId, { error: CANCEL_ERROR, error_type: "canceled" });
      status = "failed";
      terminalSeconds = (Date.now() - run.created_at.getTime()) / 1000;
    }
    if (!live) {
      return { status, job: null, terminalSeconds };
    }
    const decided = transition(machineJob(live), { type: "cancel", reason: CANCEL_ERROR });
    if (!decided.ok) {
      throw new Conflict(decided.reason);
    }
    return { status, job: jobFromRow(await writeJob(client, live.id, decided.job)), terminalSeconds };
  });
}

/** Queue a run again. A run that already has a live job keeps it. */
export async function resumeRun(
  pool: Pool,
  runId: string,
  traceparent: string | null = null,
): Promise<{ job: Job; requeued: boolean }> {
  return transaction(pool, async (client) => {
    const run = await lockRun(client, runId);
    if (run.status !== "running") {
      throw new Conflict(`run ${runId} is ${run.status}; there is nothing to resume`);
    }
    const live = await liveJob(client, runId);
    if (live) {
      return { job: jobFromRow(live), requeued: false };
    }
    const previous = await client.query<{ max_attempts: number; traceparent: string | null }>(
      "SELECT max_attempts, traceparent FROM run_jobs WHERE run_id = $1 ORDER BY id DESC LIMIT 1",
      [runId],
    );
    const initial = newJob(previous.rows[0]?.max_attempts ?? 3);
    const inserted = await client.query<JobRow>(
      `INSERT INTO run_jobs (run_id, kind, state, max_attempts, traceparent)
       VALUES ($1, 'run', $2, $3, $4)
       RETURNING ${JOB_COLUMNS}`,
      [runId, initial.state, initial.maxAttempts, previous.rows[0]?.traceparent ?? traceparent],
    );
    const row = inserted.rows[0];
    if (!row) {
      throw new Error("insert into run_jobs returned no row");
    }
    return { job: jobFromRow(row), requeued: true };
  });
}

export type { JobRow };
