/**
 * The GitHub App webhook and its one comment per run, against a real
 * Postgres and a mocked GitHub API (fixtures in test/fixtures/github/).
 */

import { createHmac, generateKeyPairSync, randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";

import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";

import { buildApp } from "../src/app.js";
import { postFinishedComments, renderComment } from "../src/comments.js";
import { loadGithubConfig, type GithubConfig } from "../src/config.js";
import type { Pool } from "../src/db.js";
import { loadSystemPrompt } from "../src/defaults.js";
import { decide, TRIAGE_ALLOW_HOSTS } from "../src/github.js";
import { GithubClient, type Fetch } from "../src/githubClient.js";
import { cancelCreated, testPool, track } from "./support.js";

const SECRET = "webhook-secret-for-tests";
const REPO = `conductor-test/demo-${randomUUID().slice(0, 8)}`;
const { privateKey } = generateKeyPairSync("rsa", {
  modulusLength: 2048,
  privateKeyEncoding: { type: "pkcs8", format: "pem" },
  publicKeyEncoding: { type: "spki", format: "pem" },
});

interface Call {
  url: string;
  method: string;
  body: unknown;
}

/** A GitHub that answers the App's calls and records them. */
function mockGithub(permission: string): { fetch: Fetch; calls: Call[] } {
  const calls: Call[] = [];
  const handler = (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const method = init?.method ?? "GET";
    const body: unknown = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    calls.push({ url, method, body });
    if (url.endsWith("/access_tokens")) {
      return Promise.resolve(Response.json({ token: "installation-token", expires_at: "2999-01-01T00:00:00Z" }));
    }
    if (url.includes("/collaborators/")) {
      return Promise.resolve(Response.json({ permission, role_name: permission }));
    }
    if (url.endsWith("/comments") && method === "POST") {
      return Promise.resolve(Response.json({ html_url: "https://github.com/x/y/issues/42#issuecomment-1" }, { status: 201 }));
    }
    return Promise.resolve(new Response("not found", { status: 404 }));
  };
  return { fetch: handler, calls };
}

function fixture(name: string, repo = REPO): Record<string, unknown> {
  const payload = JSON.parse(
    readFileSync(new URL(`./fixtures/github/${name}.json`, import.meta.url), "utf8"),
  ) as Record<string, unknown>;
  payload.repository = { full_name: repo, private: false };
  return payload;
}

function sign(raw: string, secret = SECRET): string {
  return `sha256=${createHmac("sha256", secret).update(raw).digest("hex")}`;
}

let pool: Pool;

function config(overrides: Record<string, string> = {}): GithubConfig {
  return loadGithubConfig({
    CONDUCTOR_GITHUB_APP_ID: "12345",
    CONDUCTOR_GITHUB_PRIVATE_KEY: privateKey,
    CONDUCTOR_GITHUB_WEBHOOK_SECRET: SECRET,
    CONDUCTOR_GITHUB_REPOS: REPO,
    CONDUCTOR_GITHUB_REPO_DAILY_LIMIT: "3",
    CONDUCTOR_WORKSPACE_ROOT: "/tmp/conductor-test-workspaces",
    ...overrides,
  });
}

function app(cfg: GithubConfig, fetchImpl: Fetch) {
  const client = new GithubClient(cfg.apiUrl, cfg.appId, cfg.privateKey, fetchImpl);
  return buildApp({ pool, systemPrompt: loadSystemPrompt(), github: { config: cfg, client } });
}

async function deliver(
  target: ReturnType<typeof buildApp>,
  event: string,
  payload: unknown,
  options: { delivery?: string; signature?: string | null } = {},
) {
  const raw = JSON.stringify(payload);
  const headers: Record<string, string> = {
    "content-type": "application/json",
    "x-github-event": event,
    "x-github-delivery": options.delivery ?? randomUUID(),
  };
  if (options.signature !== null) {
    headers["x-hub-signature-256"] = options.signature ?? sign(raw);
  }
  const response = await target.inject({ method: "POST", url: "/github/webhook", headers, payload: raw });
  const body = response.json<{ outcome?: string; run_id?: string }>();
  if (body.run_id) track(body.run_id);
  return { status: response.statusCode, body };
}

beforeAll(async () => {
  pool = await testPool();
});

beforeEach(async () => {
  await pool.query("DELETE FROM github_deliveries WHERE repo LIKE 'conductor-test/%'");
});

afterAll(async () => {
  await pool.query("DELETE FROM github_deliveries WHERE repo LIKE 'conductor-test/%'");
  await cancelCreated(pool);
  await pool.end();
});

describe("signature", () => {
  it("rejects a bad or missing signature and answers 503 without a secret", async () => {
    const target = app(config(), mockGithub("write").fetch);
    const payload = fixture("issues.opened");
    expect((await deliver(target, "issues", payload, { signature: sign("other body") })).status).toBe(401);
    expect((await deliver(target, "issues", payload, { signature: sign(JSON.stringify(payload), "wrong") })).status).toBe(401);
    expect((await deliver(target, "issues", payload, { signature: null })).status).toBe(401);
    const unconfigured = app(config({ CONDUCTOR_GITHUB_WEBHOOK_SECRET: "" }), mockGithub("write").fetch);
    expect((await deliver(unconfigured, "issues", payload)).status).toBe(503);
    const stored = await pool.query("SELECT 1 FROM github_deliveries WHERE repo = $1", [REPO]);
    expect(stored.rowCount).toBe(0);
  });
});

describe("issues.opened", () => {
  it("starts one sandboxed triage run and dedupes the delivery id", async () => {
    const target = app(config(), mockGithub("write").fetch);
    const delivery = randomUUID();
    const first = await deliver(target, "issues", fixture("issues.opened"), { delivery });
    expect(first.status).toBe(202);
    expect(first.body.outcome).toBe("accepted");
    const again = await deliver(target, "issues", fixture("issues.opened"), { delivery });
    expect(again).toEqual({ status: 200, body: { outcome: "duplicate" } });

    const runs = await pool.query<{ config: Record<string, unknown>; payload: Record<string, unknown> }>(
      `SELECT r.config, e.payload FROM github_deliveries d
       JOIN runs r ON r.id = d.run_id JOIN events e ON e.run_id = r.id AND e.seq = 1
       WHERE d.repo = $1`,
      [REPO],
    );
    expect(runs.rowCount).toBe(1);
    const run = runs.rows[0];
    expect(run?.config).toMatchObject({
      provider: "anthropic",
      model: "claude-haiku-5-5",
      sandbox: "docker",
      allow_hosts: TRIAGE_ALLOW_HOSTS,
      max_dollars: "0.05",
    });
    expect(run?.payload.response_schema).toMatchObject({ title: "TriageReport" });
    expect(String(run?.payload.task)).toContain(`git clone --depth 1 https://github.com/${REPO}.git`);
    expect(String(run?.payload.task)).toContain("must be self-contained and start with the clone command");
  });

  it("ignores pull requests, bots, other repositories, and plain comments", async () => {
    const target = app(config(), mockGithub("write").fetch);
    const cases: [string, Record<string, unknown>, string][] = [
      ["issue_comment", fixture("issue_comment.pull_request"), "ignored:pull_request"],
      ["issues", fixture("issues.opened.bot"), "ignored:bot"],
      ["issues", fixture("issues.opened", "conductor-test/not-allowed"), "ignored:repo_not_allowed"],
      ["pull_request", fixture("issues.opened"), "ignored:event:pull_request"],
    ];
    const plain = fixture("issue_comment.command");
    plain.comment = { body: "thanks!", user: { login: "octo-maintainer", type: "User" } };
    cases.push(["issue_comment", plain, "ignored:no_command"]);
    for (const [event, payload, outcome] of cases) {
      const result = await deliver(target, event, payload);
      expect(result, outcome).toEqual({ status: 200, body: { outcome } });
    }
  });

  it("stops at the per-repository daily limit", async () => {
    const target = app(config({ CONDUCTOR_GITHUB_REPO_DAILY_LIMIT: "2" }), mockGithub("write").fetch);
    const outcomes = [];
    for (let i = 0; i < 3; i++) {
      outcomes.push((await deliver(target, "issues", fixture("issues.opened"))).body.outcome);
    }
    expect(outcomes).toEqual(["accepted", "accepted", "ignored:repo_daily_limit"]);
  });
});

describe("/conductor triage", () => {
  it("runs for a user with write access, checked through the installation", async () => {
    const github = mockGithub("write");
    const result = await deliver(app(config(), github.fetch), "issue_comment", fixture("issue_comment.command"));
    expect(result.body.outcome).toBe("accepted");
    expect(github.calls.map((call) => `${call.method} ${new URL(call.url).pathname}`)).toEqual([
      "POST /app/installations/1001/access_tokens",
      `GET /repos/${REPO}/collaborators/octo-maintainer/permission`,
    ]);
  });

  it("ignores users without write access, and refuses when it cannot check", async () => {
    const reader = await deliver(app(config(), mockGithub("read").fetch), "issue_comment", fixture("issue_comment.command"));
    expect(reader.body.outcome).toBe("ignored:no_write_access");
    const noKey = await deliver(
      app(config({ CONDUCTOR_GITHUB_PRIVATE_KEY: "" }), mockGithub("write").fetch),
      "issue_comment",
      fixture("issue_comment.command"),
    );
    expect(noKey.body.outcome).toBe("ignored:permission_unverified");
  });

  it("only the first line counts as the command", () => {
    const payload = fixture("issue_comment.command");
    payload.comment = { body: "see below\n/conductor triage", user: { login: "a", type: "User" } };
    expect(decide("issue_comment", payload, [REPO])).toEqual({ kind: "ignore", reason: "no_command" });
  });
});

describe("comments", () => {
  async function finish(runId: string, type: "RunCompleted" | "RunFailed", payload: unknown): Promise<void> {
    await pool.query(
      `INSERT INTO events (run_id, seq, type, payload) VALUES ($1, 2, $2, $3)`,
      [runId, type, payload],
    );
    await pool.query("UPDATE runs SET status = $2 WHERE id = $1", [
      runId,
      type === "RunCompleted" ? "completed" : "failed",
    ]);
  }

  const report = {
    summary: "parse('') indexes s[0] without a length check. Ping @someone.",
    repro_attempted: true,
    reproduced: true,
    repro_command: "python -c 'from demo import parse; parse(\"\")'",
    details: "IndexError: string index out of range",
  };

  it("renders and stores the comment in dry run, posting nothing", async () => {
    const github = mockGithub("write");
    const target = app(config(), github.fetch);
    const { body } = await deliver(target, "issues", fixture("issues.opened"));
    const runId = String(body.run_id);
    expect(await postFinishedComments(pool, new GithubClient("https://api.github.test", "1", privateKey, github.fetch), true)).toEqual([]);
    await finish(runId, "RunCompleted", { answer: JSON.stringify(report) });
    const client = new GithubClient("https://api.github.test", "1", privateKey, github.fetch);
    const done = await postFinishedComments(pool, client, true);
    expect(done.filter((row) => row.state === "dry_run")).toHaveLength(1);
    expect(github.calls).toHaveLength(0);
    const stored = await pool.query<{ comment_state: string; comment_body: string }>(
      "SELECT comment_state, comment_body FROM github_deliveries WHERE run_id = $1",
      [runId],
    );
    const row = stored.rows[0];
    expect(row?.comment_state).toBe("dry_run");
    expect(row?.comment_body).toContain("**Reproduction:** attempted, reproduced");
    expect(row?.comment_body).toContain(runId);
    expect(row?.comment_body).toContain("@​someone");
    expect(await postFinishedComments(pool, client, true)).toEqual([]);
  });

  it("posts exactly one comment when dry run is off", async () => {
    const github = mockGithub("write");
    const target = app(config(), github.fetch);
    const { body } = await deliver(target, "issues", fixture("issues.opened"));
    const runId = String(body.run_id);
    await finish(runId, "RunFailed", { error: "budget", error_type: "price_unknown" });
    const client = new GithubClient("https://api.github.test", "1", privateKey, github.fetch);
    const posted = await postFinishedComments(pool, client, false);
    expect(posted.filter((row) => row.state === "posted")).toHaveLength(1);
    expect(await postFinishedComments(pool, client, false)).toEqual([]);
    const comments = github.calls.filter((call) => call.url.endsWith("/issues/42/comments"));
    expect(comments).toHaveLength(1);
    expect((comments[0]?.body as { body: string }).body).toContain("could not finish");
  });

  it("neutralizes the model's text", () => {
    const text = renderComment("RUN", "completed", JSON.stringify({ ...report, details: "</details>@x" }), null);
    expect(text).not.toContain("</details>@x");
    expect(text).toContain("@​x");
  });
});

describe("App manifest", () => {
  it("asks for issues write, contents read, metadata read, and nothing else", () => {
    const manifest = JSON.parse(
      readFileSync(new URL("../../docs/github-app/manifest.json", import.meta.url), "utf8"),
    ) as { default_permissions: Record<string, string>; default_events: string[] };
    expect(manifest.default_permissions).toEqual({ issues: "write", contents: "read", metadata: "read" });
    expect([...manifest.default_events].sort()).toEqual(["issue_comment", "issues"]);
  });
});
