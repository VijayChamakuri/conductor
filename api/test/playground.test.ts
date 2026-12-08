/** Playground sessions and limits, against a real Postgres and a mocked GitHub OAuth. */

import { randomUUID } from "node:crypto";

import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { buildApp } from "../src/app.js";
import { ConfigError, loadPlaygroundConfig } from "../src/config.js";
import type { Pool } from "../src/db.js";
import { loadSystemPrompt } from "../src/defaults.js";
import type { Fetch } from "../src/githubClient.js";
import { SESSION_COOKIE } from "../src/playground.js";
import { cancelCreated, testPool, track } from "./support.js";

const CODES = [`invite-${randomUUID()}`, `invite-${randomUUID()}`];
let pool: Pool;

function app(env: Record<string, string>, fetchImpl?: Fetch) {
  const config = loadPlaygroundConfig({
    CONDUCTOR_PLAYGROUND_INVITE_CODES: CODES.join(","),
    CONDUCTOR_WORKSPACE_ROOT: "/tmp/conductor-test-workspaces",
    ...env,
  });
  return buildApp({
    pool,
    systemPrompt: loadSystemPrompt(),
    apiToken: "the playground does not need this",
    playground: fetchImpl ? { config, fetch: fetchImpl } : { config },
  });
}

function sessionCookie(setCookie: string | string[] | undefined): string {
  const header = Array.isArray(setCookie) ? setCookie.join(";") : (setCookie ?? "");
  const match = new RegExp(`${SESSION_COOKIE}=([^;]+)`).exec(header);
  if (!match?.[1]) {
    throw new Error(`no session cookie in ${header}`);
  }
  return `${SESSION_COOKIE}=${match[1]}`;
}

async function signIn(target: ReturnType<typeof buildApp>, code: string): Promise<string> {
  const response = await target.inject({
    method: "POST",
    url: "/playground/api/login/invite",
    payload: { code },
  });
  expect(response.statusCode).toBe(204);
  return sessionCookie(response.headers["set-cookie"]);
}

async function submit(target: ReturnType<typeof buildApp>, cookie: string | undefined, task = "say hi") {
  const response = await target.inject({
    method: "POST",
    url: "/playground/api/runs",
    headers: cookie ? { cookie } : {},
    payload: { task },
  });
  const body = response.json<{ run_id?: string; error?: string }>();
  if (body.run_id) track(body.run_id);
  return { status: response.statusCode, body };
}

beforeAll(async () => {
  pool = await testPool();
});

afterAll(async () => {
  await cancelCreated(pool);
  await pool.end();
});

describe("invite sign-in", () => {
  it("refuses unknown codes and unsigned requests", async () => {
    const target = app({ PLAYGROUND_AUTH: "invite" });
    const bad = await target.inject({ method: "POST", url: "/playground/api/login/invite", payload: { code: "nope" } });
    expect(bad.statusCode).toBe(401);
    expect((await submit(target, undefined)).status).toBe(401);
    expect((await submit(target, `${SESSION_COOKIE}=forged`)).status).toBe(401);
  });

  it("runs the fixed model with a 0.05 USD cap and no egress", async () => {
    const target = app({ PLAYGROUND_AUTH: "invite" });
    const cookie = await signIn(target, CODES[0] ?? "");
    const created = await submit(target, cookie);
    expect(created.status).toBe(201);
    const started = await pool.query<{ payload: Record<string, unknown>; config: Record<string, unknown> }>(
      `SELECT e.payload, r.config FROM events e JOIN runs r ON r.id = e.run_id
       WHERE e.run_id = $1 AND e.seq = 1`,
      [created.body.run_id],
    );
    const row = started.rows[0];
    expect(row?.payload).toMatchObject({
      provider: "anthropic",
      model: "claude-haiku-5-5",
      budget: { max_dollars: "0.05" },
    });
    expect(row?.config).toMatchObject({ allow_hosts: [], sandbox: "docker" });

    const trace = await target.inject({
      method: "GET",
      url: `/playground/api/runs/${String(created.body.run_id)}`,
      headers: { cookie },
    });
    expect(trace.statusCode).toBe(200);
    expect(trace.json<{ events: { type: string }[] }>().events[0]?.type).toBe("RunStarted");
  });

  it("limits each user to 5 runs per UTC day, per user", async () => {
    const target = app({ PLAYGROUND_AUTH: "invite" });
    const code = `invite-${randomUUID()}`;
    const limited = app({ PLAYGROUND_AUTH: "invite", CONDUCTOR_PLAYGROUND_INVITE_CODES: code });
    const cookie = await signIn(limited, code);
    const statuses = [];
    for (let i = 0; i < 6; i++) {
      statuses.push((await submit(limited, cookie, `task ${String(i)}`)).status);
    }
    expect(statuses).toEqual([201, 201, 201, 201, 201, 429]);
    const me = await limited.inject({ method: "GET", url: "/playground/api/me", headers: { cookie } });
    expect(me.json()).toMatchObject({ runs_today: 5, runs_per_day: 5 });
    // Another user is not affected.
    const other = await signIn(target, CODES[1] ?? "");
    expect((await submit(target, other)).status).toBe(201);
  });

  it("serializes racing submissions at the limit", async () => {
    const code = `invite-${randomUUID()}`;
    const target = app({
      PLAYGROUND_AUTH: "invite",
      CONDUCTOR_PLAYGROUND_INVITE_CODES: code,
      CONDUCTOR_PLAYGROUND_RUNS_PER_DAY: "2",
    });
    const cookie = await signIn(target, code);
    const results = await Promise.all(
      Array.from({ length: 5 }, (_, i) => submit(target, cookie, `race ${String(i)}`)),
    );
    expect(results.filter((result) => result.status === 201)).toHaveLength(2);
    expect(results.filter((result) => result.status === 429)).toHaveLength(3);
  });

  it("shows a user only their own runs", async () => {
    const target = app({ PLAYGROUND_AUTH: "invite" });
    const owner = await signIn(target, CODES[0] ?? "");
    const created = await submit(target, owner);
    const stranger = await signIn(target, CODES[1] ?? "");
    const response = await target.inject({
      method: "GET",
      url: `/playground/api/runs/${String(created.body.run_id)}`,
      headers: { cookie: stranger },
    });
    expect(response.statusCode).toBe(404);
  });
});

describe("configuration", () => {
  it("is off by default and caps the per-run budget at 0.05 USD", async () => {
    const target = app({});
    expect((await submit(target, undefined)).status).toBe(404);
    expect((await target.inject({ method: "GET", url: "/playground/api/config" })).json()).toMatchObject({
      auth: "off",
      max_dollars: "0.05",
      runs_per_day: 5,
    });
    expect(() => loadPlaygroundConfig({ CONDUCTOR_PLAYGROUND_RUN_MAX_USD: "0.06" })).toThrow(ConfigError);
    expect(() => loadPlaygroundConfig({ PLAYGROUND_AUTH: "password" })).toThrow(ConfigError);
  });

  it("refuses invite mode with an empty code list", () => {
    expect(() => loadPlaygroundConfig({ PLAYGROUND_AUTH: "invite" })).toThrow(ConfigError);
    expect(() =>
      loadPlaygroundConfig({ PLAYGROUND_AUTH: "invite", CONDUCTOR_PLAYGROUND_INVITE_CODES: " , " }),
    ).toThrow(ConfigError);
  });

  it("refuses one short code and does not name it", () => {
    const long = "a".repeat(24);
    const short = "b".repeat(23);
    let message = "";
    try {
      loadPlaygroundConfig({
        PLAYGROUND_AUTH: "invite",
        CONDUCTOR_PLAYGROUND_INVITE_CODES: `${long},${short}`,
      });
    } catch (err) {
      expect(err).toBeInstanceOf(ConfigError);
      message = err instanceof Error ? err.message : "";
    }
    expect(message).toContain("at least 24 characters");
    expect(message).not.toContain(short);
    expect(message).not.toContain(long);
  });

  it("accepts codes of 24 characters or more", () => {
    const codes = ["a".repeat(24), "c".repeat(32)];
    const valid = loadPlaygroundConfig({
      PLAYGROUND_AUTH: "invite",
      CONDUCTOR_PLAYGROUND_INVITE_CODES: codes.join(","),
    });
    expect(valid.inviteCodes).toEqual(codes);
  });
});

describe("GitHub OAuth", () => {
  const github: Fetch = ((input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.endsWith("/login/oauth/access_token")) {
      return Promise.resolve(Response.json({ access_token: "user-token" }));
    }
    if (url.endsWith("/user")) {
      return Promise.resolve(Response.json({ id: 4242, login: "octo-user" }));
    }
    return Promise.resolve(new Response("", { status: 404 }));
  });

  it("checks the state cookie and starts a session for the GitHub user", async () => {
    const target = app(
      { PLAYGROUND_AUTH: "github", CONDUCTOR_PUBLIC_URL: "https://203-0-113-7.sslip.io" },
      github,
    );
    const start = await target.inject({ method: "GET", url: "/playground/api/login/github" });
    expect(start.statusCode).toBe(302);
    const location = new URL(String(start.headers.location));
    expect(location.pathname).toBe("/login/oauth/authorize");
    expect(location.searchParams.get("redirect_uri")).toBe(
      "https://203-0-113-7.sslip.io/playground/api/login/github/callback",
    );
    const state = location.searchParams.get("state") ?? "";
    const stateCookie = String(start.headers["set-cookie"]).split(";", 1)[0] ?? "";
    expect(String(start.headers["set-cookie"])).toContain("Secure");

    const forged = await target.inject({
      method: "GET",
      url: `/playground/api/login/github/callback?code=c&state=other`,
      headers: { cookie: stateCookie },
    });
    expect(forged.statusCode).toBe(400);

    const callback = await target.inject({
      method: "GET",
      url: `/playground/api/login/github/callback?code=c&state=${state}`,
      headers: { cookie: stateCookie },
    });
    expect(callback.statusCode).toBe(302);
    const cookie = sessionCookie(callback.headers["set-cookie"]);
    const me = await target.inject({ method: "GET", url: "/playground/api/me", headers: { cookie } });
    expect(me.json()).toMatchObject({ user: "octo-user" });
  });

  it.each([
    ["/login/oauth/access_token", "GitHub token exchange failed"],
    ["/user", "GitHub profile fetch failed"],
  ])("returns 401 when %s fails", async (failing, error) => {
    const broken = ((input: string, init?: RequestInit) =>
      input.endsWith(failing)
        ? Promise.resolve(Response.json({ message: "Bad credentials" }, { status: 401 }))
        : github(input, init)) as Fetch;
    const target = app({ PLAYGROUND_AUTH: "github" }, broken);
    const start = await target.inject({ method: "GET", url: "/playground/api/login/github" });
    const state = new URL(String(start.headers.location)).searchParams.get("state") ?? "";
    const callback = await target.inject({
      method: "GET",
      url: `/playground/api/login/github/callback?code=c&state=${state}`,
      headers: { cookie: String(start.headers["set-cookie"]).split(";", 1)[0] ?? "" },
    });
    expect(callback.statusCode).toBe(401);
    expect(callback.json()).toEqual({ error });
  });
});
