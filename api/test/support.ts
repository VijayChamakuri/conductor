import { readFileSync } from "node:fs";

import { Ajv2020 } from "ajv/dist/2020.js";
import addFormats from "ajv-formats";

import { createPool, type Pool } from "../src/db.js";
import { migrate } from "../src/migrate.js";

export const SCHEMAS_ROOT = new URL("../../schemas/", import.meta.url);

export function readSchema(relative: string): Record<string, unknown> {
  return JSON.parse(readFileSync(new URL(relative, SCHEMAS_ROOT), "utf8")) as Record<
    string,
    unknown
  >;
}

export function makeAjv(): Ajv2020 {
  const ajv = new Ajv2020({ allErrors: true, strict: true });
  addFormats.default(ajv);
  return ajv;
}

/** Validate or throw with every Ajv error, so a failing test says why. */
export function assertValid(relative: string, value: unknown): void {
  const validate = makeAjv().compile(readSchema(relative));
  if (!validate(value)) {
    throw new Error(`${relative}: ${JSON.stringify(validate.errors, null, 2)}`);
  }
}

export const DATABASE_URL =
  process.env.DATABASE_URL ?? "postgresql://conductor:conductor@localhost:5432/conductor";

export async function testPool(): Promise<Pool> {
  const pool = createPool(DATABASE_URL);
  await migrate(pool);
  return pool;
}

const created = new Set<string>();

/** Remember a run a test created, so `cancelCreated` can take its job off the queue. */
export function track(runId: string): string {
  created.add(runId);
  return runId;
}

/**
 * Cancel the live jobs of every run this file created. Without it, queued
 * rows from these tests are left for the next worker to claim: the CI api job
 * starts workers on the same database right after `npm test`.
 */
export async function cancelCreated(pool: Pool): Promise<void> {
  if (created.size === 0) {
    return;
  }
  await pool.query(
    `UPDATE run_jobs
     SET state = 'canceled', lease_owner = NULL, lease_expires_at = NULL,
         last_error = 'test cleanup', updated_at = now()
     WHERE run_id = ANY($1::uuid[]) AND state IN ('queued', 'running')`,
    [[...created]],
  );
  created.clear();
}
