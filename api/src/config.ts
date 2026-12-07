/** Configuration comes from the environment only. Nothing secret has a default. */

import { readFileSync } from "node:fs";

export interface Config {
  databaseUrl: string;
  host: string;
  port: number;
  /** How often the orchestrator looks for expired leases. */
  orchestratorIntervalMs: number;
  /** Bearer token every non-public route requires. Empty: no auth (local use). */
  apiToken: string;
  github: GithubConfig;
  playground: PlaygroundConfig;
}

/** Settings a run started by the API on its own behalf (GitHub, playground) uses. */
export interface AgentRunConfig {
  provider: string;
  model: string;
  /** Absolute path the worker can write: the API decides each run's workspace. */
  workspaceRoot: string;
  sandboxRuntime: "docker" | "gvisor";
}

export interface GithubConfig {
  appId: string;
  /** PEM. Read from SSM at start in production, never from the repo. */
  privateKey: string;
  webhookSecret: string;
  /** owner/name, lower case. Events from any other repository are ignored. */
  repos: string[];
  /** On unless CONDUCTOR_GITHUB_DRY_RUN is 0: comments are rendered and stored, not posted. */
  dryRun: boolean;
  repoDailyLimit: number;
  runMaxDollars: string;
  apiUrl: string;
  run: AgentRunConfig;
}

export interface PlaygroundConfig {
  auth: "off" | "github" | "invite";
  inviteCodes: string[];
  oauthClientId: string;
  oauthClientSecret: string;
  /** https://HOST, used for the OAuth redirect and the Secure cookie flag. */
  publicUrl: string;
  webUrl: string;
  apiUrl: string;
  runsPerDay: number;
  runMaxDollars: string;
  run: AgentRunConfig;
}

export const PLAYGROUND_MAX_RUN_DOLLARS = "0.05";
export const MIN_INVITE_CODE_LENGTH = 24;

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
    apiToken: env.CONDUCTOR_API_TOKEN?.trim() ?? "",
    github: loadGithubConfig(env),
    playground: loadPlaygroundConfig(env),
  };
}

function agentRun(env: NodeJS.ProcessEnv, variable: string, fallback: string): AgentRunConfig {
  const spec = env[variable]?.trim() || fallback;
  const split = spec.indexOf(":");
  if (split <= 0 || split === spec.length - 1) {
    throw new ConfigError(`${variable} must be PROVIDER:MODEL, got ${JSON.stringify(spec)}`);
  }
  const runtime = env.CONDUCTOR_SANDBOX_RUNTIME?.trim() || "docker";
  if (runtime !== "docker" && runtime !== "gvisor") {
    throw new ConfigError(`CONDUCTOR_SANDBOX_RUNTIME must be docker or gvisor, got ${runtime}`);
  }
  return {
    provider: spec.slice(0, split),
    model: spec.slice(split + 1),
    workspaceRoot: env.CONDUCTOR_WORKSPACE_ROOT?.trim() || "workspaces",
    sandboxRuntime: runtime,
  };
}

export function loadGithubConfig(env: NodeJS.ProcessEnv = process.env): GithubConfig {
  return {
    appId: env.CONDUCTOR_GITHUB_APP_ID?.trim() ?? "",
    privateKey: privateKey(env),
    webhookSecret: env.CONDUCTOR_GITHUB_WEBHOOK_SECRET ?? "",
    repos: list(env.CONDUCTOR_GITHUB_REPOS).map((repo) => repo.toLowerCase()),
    dryRun: env.CONDUCTOR_GITHUB_DRY_RUN?.trim() !== "0",
    repoDailyLimit: integer(env.CONDUCTOR_GITHUB_REPO_DAILY_LIMIT, 10, "CONDUCTOR_GITHUB_REPO_DAILY_LIMIT", 0),
    runMaxDollars: dollars(env.CONDUCTOR_GITHUB_RUN_MAX_USD, "0.05", "CONDUCTOR_GITHUB_RUN_MAX_USD"),
    apiUrl: (env.CONDUCTOR_GITHUB_API_URL?.trim() || "https://api.github.com").replace(/\/+$/, ""),
    run: agentRun(env, "CONDUCTOR_GITHUB_MODEL", "anthropic:claude-haiku-5-5"),
  };
}

export function loadPlaygroundConfig(env: NodeJS.ProcessEnv = process.env): PlaygroundConfig {
  const auth = env.PLAYGROUND_AUTH?.trim() || "off";
  if (auth !== "off" && auth !== "github" && auth !== "invite") {
    throw new ConfigError(`PLAYGROUND_AUTH must be github, invite, or off, got ${auth}`);
  }
  const inviteCodes = list(env.CONDUCTOR_PLAYGROUND_INVITE_CODES);
  if (
    auth === "invite" &&
    (inviteCodes.length === 0 || inviteCodes.some((code) => code.length < MIN_INVITE_CODE_LENGTH))
  ) {
    // Names the rule only: a code never appears in an error or a log.
    throw new ConfigError(
      `PLAYGROUND_AUTH=invite needs CONDUCTOR_PLAYGROUND_INVITE_CODES with every code at least ${String(MIN_INVITE_CODE_LENGTH)} characters`,
    );
  }
  const runMaxDollars = dollars(
    env.CONDUCTOR_PLAYGROUND_RUN_MAX_USD,
    PLAYGROUND_MAX_RUN_DOLLARS,
    "CONDUCTOR_PLAYGROUND_RUN_MAX_USD",
  );
  if (Number(runMaxDollars) > Number(PLAYGROUND_MAX_RUN_DOLLARS)) {
    throw new ConfigError(
      `CONDUCTOR_PLAYGROUND_RUN_MAX_USD may not exceed ${PLAYGROUND_MAX_RUN_DOLLARS}`,
    );
  }
  return {
    auth,
    inviteCodes,
    oauthClientId: env.CONDUCTOR_GITHUB_OAUTH_CLIENT_ID?.trim() ?? "",
    oauthClientSecret: env.CONDUCTOR_GITHUB_OAUTH_CLIENT_SECRET ?? "",
    publicUrl: (env.CONDUCTOR_PUBLIC_URL?.trim() ?? "").replace(/\/+$/, ""),
    webUrl: (env.CONDUCTOR_GITHUB_WEB_URL?.trim() || "https://github.com").replace(/\/+$/, ""),
    apiUrl: (env.CONDUCTOR_GITHUB_API_URL?.trim() || "https://api.github.com").replace(/\/+$/, ""),
    runsPerDay: integer(env.CONDUCTOR_PLAYGROUND_RUNS_PER_DAY, 5, "CONDUCTOR_PLAYGROUND_RUNS_PER_DAY", 0),
    runMaxDollars,
    run: agentRun(env, "CONDUCTOR_PLAYGROUND_MODEL", "anthropic:claude-haiku-5-5"),
  };
}

/** The PEM from CONDUCTOR_GITHUB_PRIVATE_KEY, or from the file CONDUCTOR_GITHUB_PRIVATE_KEY_FILE names. */
function privateKey(env: NodeJS.ProcessEnv): string {
  const path = env.CONDUCTOR_GITHUB_PRIVATE_KEY_FILE?.trim();
  if (path) {
    try {
      return readFileSync(path, "utf8").trim();
    } catch {
      throw new ConfigError("CONDUCTOR_GITHUB_PRIVATE_KEY_FILE cannot be read");
    }
  }
  return env.CONDUCTOR_GITHUB_PRIVATE_KEY ?? "";
}

function list(raw: string | undefined): string[] {
  return (raw ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item !== "");
}

function dollars(raw: string | undefined, fallback: string, name: string): string {
  const value = raw?.trim() || fallback;
  if (!/^\d+(\.\d+)?$/.test(value)) {
    throw new ConfigError(`${name} must be a non-negative decimal, got ${JSON.stringify(value)}`);
  }
  return value;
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
