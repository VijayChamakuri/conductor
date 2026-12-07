/** Bearer-token auth (CONDUCTOR_API_TOKEN) and its public routes. */

import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { isPublic, sameSecret } from "../src/auth.js";
import { buildApp } from "../src/app.js";
import { loadPlaygroundConfig } from "../src/config.js";
import type { Pool } from "../src/db.js";
import { loadSystemPrompt } from "../src/defaults.js";
import { testPool } from "./support.js";

const TOKEN = "api-token-for-tests";
let pool: Pool;
let locked: ReturnType<typeof buildApp>;
let open: ReturnType<typeof buildApp>;

beforeAll(async () => {
  pool = await testPool();
  const playground = { config: loadPlaygroundConfig({}) };
  locked = buildApp({ pool, systemPrompt: loadSystemPrompt(), apiToken: TOKEN, playground });
  open = buildApp({ pool, systemPrompt: loadSystemPrompt(), playground });
});

afterAll(async () => {
  await locked.close();
  await open.close();
  await pool.end();
});

describe("with CONDUCTOR_API_TOKEN set", () => {
  it("rejects requests without the bearer token", async () => {
    for (const authorization of [undefined, "Bearer wrong", `Basic ${TOKEN}`, TOKEN, "Bearer "]) {
      for (const [method, url] of [
        ["GET", "/runs"],
        ["GET", "/healthz"],
        ["POST", "/runs"],
        ["GET", "/runs/00000000-0000-0000-0000-000000000000"],
      ] as const) {
        const response = await locked.inject({
          method,
          url,
          headers: authorization === undefined ? {} : { authorization },
        });
        expect(response.statusCode, `${method} ${url} ${String(authorization)}`).toBe(401);
        expect(response.json()).toEqual({ error: "unauthorized" });
      }
    }
  });

  it("allows requests with the token", async () => {
    const headers = { authorization: `Bearer ${TOKEN}` };
    expect((await locked.inject({ method: "GET", url: "/runs", headers })).statusCode).toBe(200);
    expect((await locked.inject({ method: "GET", url: "/healthz", headers })).statusCode).toBe(200);
  });

  it("leaves the webhook, playground, and leaderboard routes public", async () => {
    expect((await locked.inject({ method: "GET", url: "/playground/api/config" })).statusCode).toBe(200);
    // No webhook route is registered here: 404 from routing, not 401 from auth.
    expect((await locked.inject({ method: "POST", url: "/github/webhook" })).statusCode).toBe(404);
    expect((await locked.inject({ method: "GET", url: "/leaderboard" })).statusCode).toBe(404);
    expect(isPublic("/playground/api/runs?x=1")).toBe(true);
    expect(isPublic("/playgroundx")).toBe(false);
    expect(isPublic("/runs?next=/playground")).toBe(false);
  });
});

describe("without a token", () => {
  it("keeps the local behaviour: no auth", async () => {
    expect((await open.inject({ method: "GET", url: "/runs" })).statusCode).toBe(200);
  });

  it("compares secrets by digest", () => {
    expect(sameSecret("a", "a")).toBe(true);
    expect(sameSecret("a", "ab")).toBe(false);
  });
});
