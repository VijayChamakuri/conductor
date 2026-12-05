/** The orchestrator's lease sweep against a real Postgres. */

import { afterAll, beforeAll, describe, expect, it } from "vitest";

import type { Pool } from "../src/db.js";
import { loadSystemPrompt } from "../src/defaults.js";
import { sweepExpiredLeases } from "../src/orchestrator.js";
import { createRun } from "../src/runs.js";
import { CreateRunRequest } from "../src/schemas.js";
import { cancelCreated, testPool, track } from "./support.js";

let pool: Pool;

beforeAll(async () => {
  pool = await testPool();
});

afterAll(async () => {
  await cancelCreated(pool);
  await pool.end();
});

/** A run whose job a worker claimed and then stopped renewing. */
async function leased(attempts: number, maxAttempts: number, expiresIn: string): Promise<number> {
  const spec = CreateRunRequest.parse({ task: `sweep ${String(Math.random())}`, max_attempts: maxAttempts });
  const { runId, job } = await createRun(pool, spec, loadSystemPrompt());
  track(runId);
  await pool.query(
    `UPDATE run_jobs
     SET state = 'running', attempts = $2, lease_owner = 'ghost#0',
         lease_expires_at = now() + $3::interval
     WHERE id = $1`,
    [job.id, attempts, expiresIn],
  );
  return job.id;
}

async function job(id: number): Promise<{ state: string; attempts: number; lease_owner: string | null; last_error: string | null }> {
  const result = await pool.query<{ state: string; attempts: number; lease_owner: string | null; last_error: string | null }>(
    "SELECT state, attempts, lease_owner, last_error FROM run_jobs WHERE id = $1",
    [id],
  );
  const row = result.rows[0];
  if (!row) {
    throw new Error(`no job ${String(id)}`);
  }
  return row;
}

describe("sweepExpiredLeases", () => {
  it("requeues an expired lease with attempts left and names the owner", async () => {
    const id = await leased(1, 3, "-1 second");
    const swept = await sweepExpiredLeases(pool);
    expect(swept.find((result) => result.jobId === id)?.to).toBe("queued");
    const row = await job(id);
    expect(row).toMatchObject({ state: "queued", attempts: 1, lease_owner: null });
    expect(row.last_error).toContain("ghost#0");
  });

  it("fails a job whose last attempt's lease expired", async () => {
    const id = await leased(3, 3, "-1 second");
    await sweepExpiredLeases(pool);
    expect(await job(id)).toMatchObject({ state: "failed", attempts: 3, lease_owner: null });
  });

  it("leaves a live lease alone", async () => {
    const id = await leased(1, 3, "1 hour");
    const swept = await sweepExpiredLeases(pool);
    expect(swept.map((result) => result.jobId)).not.toContain(id);
    expect((await job(id)).state).toBe("running");
  });

  it("two sweeps at once decide each expired job exactly once", async () => {
    const ids = await Promise.all([0, 1, 2, 3, 4].map(() => leased(1, 3, "-1 second")));
    const [first, second] = await Promise.all([sweepExpiredLeases(pool), sweepExpiredLeases(pool)]);
    const decided = [...first, ...second].map((result) => result.jobId).filter((id) => ids.includes(id));
    expect(decided.sort()).toEqual([...ids].sort());
    for (const id of ids) {
      expect((await job(id)).state).toBe("queued");
    }
  });
});
