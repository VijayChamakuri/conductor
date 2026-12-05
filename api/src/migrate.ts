/**
 * Apply the SQL files in src/conductor/migrations, the same ones the Python
 * package applies. Both runners record versions in `schema_migrations` and
 * hold the same transaction advisory lock, so a worker and the API starting
 * at once do not race on a file. A file is sent as one simple-protocol query,
 * which runs every statement in it, `$$` function bodies included.
 */

import { readdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { transaction, type Pool } from "./db.js";

// "conductr" in ASCII, read as a big-endian integer. conductor.db.MIGRATION_LOCK_KEY.
export const MIGRATION_LOCK_KEY = "7165066909914985586";

export const MIGRATIONS_DIR = fileURLToPath(
  new URL("../../src/conductor/migrations/", import.meta.url),
);

export async function migrate(pool: Pool, dir: string = MIGRATIONS_DIR): Promise<string[]> {
  const files = (await readdir(dir)).filter((name) => name.endsWith(".sql")).sort();
  return transaction(pool, async (client) => {
    await client.query("SELECT pg_advisory_xact_lock($1)", [MIGRATION_LOCK_KEY]);
    await client.query(`
      CREATE TABLE IF NOT EXISTS schema_migrations (
        version TEXT PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
      )
    `);
    const done = new Set(
      (await client.query<{ version: string }>("SELECT version FROM schema_migrations")).rows.map(
        (row) => row.version,
      ),
    );
    const applied: string[] = [];
    for (const name of files) {
      if (done.has(name)) {
        continue;
      }
      await client.query(await readFile(join(dir, name), "utf8"));
      await client.query("INSERT INTO schema_migrations (version) VALUES ($1)", [name]);
      applied.push(name);
    }
    return applied;
  });
}
