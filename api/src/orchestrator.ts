/**
 * The orchestrator: find running jobs whose lease ran out and decide what
 * happens to them with the pure state machine. A job with attempts left goes
 * back to `queued` for any worker to claim; one at max_attempts is `failed`.
 * Either way `last_error` says whose lease expired.
 *
 * Rows are locked with SKIP LOCKED, so two API processes sweeping at once
 * split the work instead of deciding the same row twice. A worker's late
 * heartbeat waits for the lock and then finds `state` changed, which is how
 * it learns it lost the job.
 */

import { transaction, type Pool } from "./db.js";
import { transition, type JobState } from "./machine.js";
import { JOB_COLUMNS, machineJob, writeJob, type JobRow } from "./runs.js";

export interface SweepResult {
  jobId: number;
  runId: string;
  to: JobState;
  lastError: string | null;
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
      await writeJob(client, row.id, decided.job);
      results.push({
        jobId: Number(row.id),
        runId: row.run_id,
        to: decided.job.state,
        lastError: decided.job.lastError,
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

export function startOrchestrator(pool: Pool, intervalMs: number, log: OrchestratorLog): Orchestrator {
  let stopped = false;
  let current: Promise<void> = Promise.resolve();
  let timer: NodeJS.Timeout | undefined;

  const tick = async (): Promise<void> => {
    try {
      for (const result of await sweepExpiredLeases(pool)) {
        log.info(`job ${String(result.jobId)} run ${result.runId} -> ${result.to}: ${result.lastError ?? ""}`);
      }
    } catch (err) {
      log.error(`orchestrator sweep failed: ${err instanceof Error ? err.message : String(err)}`);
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
