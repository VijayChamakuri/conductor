import { Pool, type QueryResultRow } from "pg";

let pool: Pool | undefined;

function getPool(): Pool {
  const url = process.env.DATABASE_URL;
  if (!url) {
    throw new Error("DATABASE_URL is not set");
  }
  if (!pool) {
    pool = new Pool({
      connectionString: url,
      max: 4,
      application_name: "conductor-viewer",
    });
  }
  return pool;
}

/** Read-only query. The session cannot INSERT, UPDATE, or DELETE. */
export async function query<T extends QueryResultRow>(
  text: string,
  params: unknown[] = [],
): Promise<T[]> {
  const client = await getPool().connect();
  try {
    await client.query("SET default_transaction_read_only = on");
    const result = await client.query<T>(text, params);
    return result.rows;
  } finally {
    client.release();
  }
}
