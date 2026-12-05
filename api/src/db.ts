import pg from "pg";

// Same handshake policy as conductor.db.connect: five attempts, 0.1s doubling
// toward 1s. A dropped connect did not run a statement, so retrying it cannot
// duplicate a write. Statements are not retried here.
const CONNECT_ATTEMPTS = 5;

export type Pool = pg.Pool;
export type Client = pg.PoolClient;

export function createPool(databaseUrl: string): Pool {
  return new pg.Pool({
    connectionString: databaseUrl,
    max: 10,
    application_name: "conductor-api",
  });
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
  if (["ECONNRESET", "ECONNREFUSED", "EPIPE", "ETIMEDOUT", "08000", "08001", "08006", "57P03"].includes(code)) {
    return true;
  }
  const message = err instanceof Error ? err.message : "";
  return (
    message.includes("server closed the connection unexpectedly") ||
    message.includes("Connection terminated")
  );
}

export async function connect(pool: Pool): Promise<Client> {
  let last: unknown;
  for (let attempt = 0; attempt < CONNECT_ATTEMPTS; attempt++) {
    try {
      return await pool.connect();
    } catch (err) {
      last = err;
      if (!isConnectFailure(err) || attempt + 1 === CONNECT_ATTEMPTS) {
        throw err;
      }
      await sleep(Math.min(100 * 2 ** attempt, 1000));
    }
  }
  throw last;
}

/** Run `work` in one transaction. Commit on return, roll back on throw. */
export async function transaction<T>(pool: Pool, work: (client: Client) => Promise<T>): Promise<T> {
  const client = await connect(pool);
  try {
    await client.query("BEGIN");
    const result = await work(client);
    await client.query("COMMIT");
    return result;
  } catch (err) {
    try {
      await client.query("ROLLBACK");
    } catch {
      // The connection is already gone. The error that matters is `err`.
    }
    throw err;
  } finally {
    client.release();
  }
}
