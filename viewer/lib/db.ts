import { Pool, type PoolClient, type QueryResultRow } from "pg";

let pool: Pool | undefined;

// Same handshake policy as conductor.db.connect: five attempts, 0.1s doubling
// toward 1s. A dropped connect did not run a statement. Queries here are read-only.
const CONNECT_ATTEMPTS = 5;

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

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

function isConnectFailure(err: unknown): boolean {
  if (typeof err !== "object" || err === null) {
    return false;
  }
  const code = "code" in err && typeof err.code === "string" ? err.code : "";
  if (
    code === "ECONNRESET" ||
    code === "ECONNREFUSED" ||
    code === "EPIPE" ||
    code === "ETIMEDOUT" ||
    code === "08000" ||
    code === "08001" ||
    code === "08004" ||
    code === "08006" ||
    code === "57P01"
  ) {
    return true;
  }
  const message = err instanceof Error ? err.message : "";
  return (
    message.includes("server closed the connection unexpectedly") ||
    message.includes("Connection terminated") ||
    message.includes("connection refused")
  );
}

function releaseQuietly(client: PoolClient | undefined): void {
  try {
    client?.release();
  } catch {
    // The socket is already gone. The next attempt opens a new pool.
  }
}

async function resetPool(): Promise<void> {
  const current = pool;
  pool = undefined;
  if (!current) {
    return;
  }
  try {
    await current.end();
  } catch {
    // Ending a pool whose socket just died is the point of the reset.
  }
}

/** Read-only query. The session cannot INSERT, UPDATE, or DELETE. */
export async function query<T extends QueryResultRow>(
  text: string,
  params: unknown[] = [],
): Promise<T[]> {
  let last: unknown;
  for (let attempt = 0; attempt < CONNECT_ATTEMPTS; attempt++) {
    let client: PoolClient | undefined;
    try {
      client = await getPool().connect();
      await client.query("SET default_transaction_read_only = on");
      const result = await client.query<T>(text, params);
      releaseQuietly(client);
      return result.rows;
    } catch (err) {
      last = err;
      releaseQuietly(client);
      if (!isConnectFailure(err) || attempt + 1 === CONNECT_ATTEMPTS) {
        throw err;
      }
      await resetPool();
      await sleep(Math.min(100 * 2 ** attempt, 1000));
    }
  }
  throw last;
}
