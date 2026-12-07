/**
 * The orchestrator: find running jobs whose lease ran out and decide what
 * happens to them with the pure state machine. A job with attempts left goes
 * back to `queued` for any worker to claim; one at max_attempts is `failed`.
 * Either way `last_error` says whose lease expired. A job that failed this
 * way also closes its run in the same transaction: RunFailed with
 * `error_type: "lease_exhausted"` and runs.status = failed. Otherwise the
 * run would stay `running` with no live job and nothing left to finish it.
 *
 * Rows are locked with SKIP LOCKED, so two API processes sweeping at once
 * split the work instead of deciding the same row twice. A worker's late
 * heartbeat waits for the lock and then finds `state` changed, which is how
 * it learns it lost the job.
 *
 * Lock order is job row, then run row. Cancel takes them the other way, so
 * the run row is taken with SKIP LOCKED: if a cancel holds it, this job is
 * left alone and decided on the next sweep, never deadlocked.
 */

import { transaction, type Pool } from "./db.js";
import { transition, type JobState } from "./machine.js";
import type { Telemetry } from "./otel.js";
import { JOB_COLUMNS, appendRunFailed, machineJob, writeJob, type JobRow } from "./runs.js";

export interface SweepResult {
  jobId: number;
  runId: string;
  to: JobState;
  lastError: string | null;
  terminalSeconds: number | null;
}

const SWEEP_BATCH = 100;

export async function sweepExpiredLeases(pool: Pool): Promise<SweepResult[]> {
  return transaction(pool, async (client) => {
    const expired = await client.query<JobRow & { db_now: Date }>(
      `SELECT ${JOB_COLUMNS}, now() AS db_now
       FROM run_jobs
       WHERE state = 'running' AND lease_expires_at < now()
       ORDER BY lease_expires_at
       LIMIT ${String(SWEEP_BATCH)}
       FOR UPDATE SKIP LOCKED`,
    );
    const results: SweepResult[] = [];
    for (const row of expired.rows) {
      const decided = transition(machineJob(row), {
        type: "lease_expired",
        now: row.db_now.getTime(),
      });
      if (!decided.ok) {
        continue;
      }
      let terminalSeconds = null;
      if (decided.job.state === "failed") {
        const run = await client.query<{ status: string; created_at: Date }>(
          "SELECT status, created_at FROM runs WHERE id = $1 FOR UPDATE SKIP LOCKED",
          [row.run_id],
        );
        const header = run.rows[0];
        if (!header) {
          continue;
        }
        if (header.status === "running") {
          await appendRunFailed(client, row.run_id, {
            error: `lease_exhausted: ${decided.job.lastError ?? "lease expired"}`,
            error_type: "lease_exhausted",
          });
          terminalSeconds = (row.db_now.getTime() - header.created_at.getTime()) / 1000;
        }
      }
      await writeJob(client, row.id, decided.job);
      results.push({
        jobId: Number(row.id),
        runId: row.run_id,
        to: decided.job.state,
        lastError: decided.job.lastError,
        terminalSeconds,
      });
    }
    return results;
  });
}

export interface Orchestrator {
  stop(): Promise<void>;
}

export interface OrchestratorLog {
  info(message: string): void;
  error(message: string): void;
}

export function startOrchestrator(
  pool: Pool,
  intervalMs: number,
  log: OrchestratorLog,
  telemetry?: Telemetry,
  /** Extra work each sweep: GitHub comments for finished triage runs. */
  afterSweep?: () => Promise<void>,
): Orchestrator {
  let stopped = false;
  let current: Promise<void> = Promise.resolve();
  let timer: NodeJS.Timeout | undefined;

  const tick = async (): Promise<void> => {
    try {
      const expired = await sweepExpiredLeases(pool);
      telemetry?.expireLeases(expired.length);
      for (const result of expired) {
        if (result.terminalSeconds !== null) telemetry?.failRun(result.terminalSeconds);
        log.info(`lease expired for job ${String(result.jobId)} run ${result.runId} -> ${result.to}`);
      }
    } catch {
      log.error("orchestrator sweep failed");
    }
    if (afterSweep) {
      try {
        await afterSweep();
      } catch {
        log.error("orchestrator follow-up failed");
      }
    }
  };

  const schedule = (): void => {
    if (stopped) {
      return;
    }
    timer = setTimeout(() => {
      current = tick().finally(schedule);
    }, intervalMs);
  };

  schedule();
  return {
    async stop() {
      stopped = true;
      if (timer) {
        clearTimeout(timer);
      }
      await current;
    },
  };
}
