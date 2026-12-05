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

  it("fails a job whose last attempt's lease expired and closes its run in the same sweep", async () => {
    const id = await leased(3, 3, "-1 second");
    await sweepExpiredLeases(pool);
    expect(await job(id)).toMatchObject({ state: "failed", attempts: 3, lease_owner: null });
    const run = await pool.query<{ status: string; run_id: string }>(
      "SELECT r.status, r.id AS run_id FROM runs r JOIN run_jobs j ON j.run_id = r.id WHERE j.id = $1",
      [id],
    );
    expect(run.rows[0]?.status).toBe("failed");
    const events = await pool.query<{ seq: number; type: string; payload: { error_type?: string; error?: string } }>(
      "SELECT seq, type, payload FROM events WHERE run_id = $1 ORDER BY seq",
      [run.rows[0]?.run_id],
    );
    expect(events.rows.map((row) => [row.seq, row.type])).toEqual([
      [1, "RunStarted"],
      [2, "RunFailed"],
    ]);
    expect(events.rows[1]?.payload.error_type).toBe("lease_exhausted");
    expect(events.rows[1]?.payload.error).toContain("ghost#0");
  });

  it("requeueing a lease with attempts left does not touch the run", async () => {
    const id = await leased(1, 3, "-1 second");
    await sweepExpiredLeases(pool);
    const run = await pool.query<{ status: string; events: string }>(
      `SELECT r.status, (SELECT count(*) FROM events e WHERE e.run_id = r.id) AS events
       FROM runs r JOIN run_jobs j ON j.run_id = r.id WHERE j.id = $1`,
      [id],
    );
    expect(run.rows[0]).toMatchObject({ status: "running", events: "1" });
  });

  it("leaves an exhausted job for the next sweep while a cancel holds the run row", async () => {
    const id = await leased(3, 3, "-1 second");
    const runId = (
      await pool.query<{ run_id: string }>("SELECT run_id FROM run_jobs WHERE id = $1", [id])
    ).rows[0]?.run_id;
    const holder = await pool.connect();
    try {
      await holder.query("BEGIN");
      await holder.query("SELECT id FROM runs WHERE id = $1 FOR UPDATE", [runId]);
      const swept = await sweepExpiredLeases(pool);
      expect(swept.map((result) => result.jobId)).not.toContain(id);
      expect((await job(id)).state).toBe("running");
    } finally {
      await holder.query("ROLLBACK");
      holder.release();
    }
    await sweepExpiredLeases(pool);
    expect((await job(id)).state).toBe("failed");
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
