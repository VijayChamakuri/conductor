/** Configuration comes from the environment only. Nothing secret has a default. */

export interface Config {
  databaseUrl: string;
  host: string;
  port: number;
  /** How often the orchestrator looks for expired leases. */
  orchestratorIntervalMs: number;
}

export class ConfigError extends Error {}

export function loadConfig(env: NodeJS.ProcessEnv = process.env): Config {
  const databaseUrl = env.DATABASE_URL?.trim();
  if (!databaseUrl) {
    throw new ConfigError("DATABASE_URL is not set");
  }
  return {
    databaseUrl,
    host: env.HOST?.trim() || "127.0.0.1",
    port: integer(env.PORT, 8787, "PORT", 1),
    orchestratorIntervalMs: integer(
      env.CONDUCTOR_ORCHESTRATOR_INTERVAL_MS,
      2000,
      "CONDUCTOR_ORCHESTRATOR_INTERVAL_MS",
      50,
    ),
  };
}

function integer(raw: string | undefined, fallback: number, name: string, minimum: number): number {
  if (raw === undefined || raw.trim() === "") {
    return fallback;
  }
  const value = Number(raw);
  if (!Number.isInteger(value) || value < minimum) {
    throw new ConfigError(`${name} must be an integer >= ${minimum}, got ${JSON.stringify(raw)}`);
  }
  return value;
}
