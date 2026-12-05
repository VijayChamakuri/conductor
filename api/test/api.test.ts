/** The HTTP API against a real Postgres (DATABASE_URL, default: docker compose). */

import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { buildApp } from "../src/app.js";
import { createPool, type Pool } from "../src/db.js";
import { loadSystemPrompt } from "../src/defaults.js";
import { DATABASE_URL, assertValid, cancelCreated, testPool, track } from "./support.js";

let pool: Pool;
let app: ReturnType<typeof buildApp>;

beforeAll(async () => {
  pool = await testPool();
  app = buildApp({ pool, systemPrompt: loadSystemPrompt() });
  await app.ready();
});

afterAll(async () => {
  await app.close();
  await cancelCreated(pool);
  await pool.end();
});

interface Created {
  run_id: string;
  job: { id: number; state: string; attempts: number; max_attempts: number };
}

async function create(body: Record<string, unknown> = {}): Promise<Created> {
  const response = await app.inject({
    method: "POST",
    url: "/runs",
    payload: { task: `api test ${String(Math.random())}`, ...body },
  });
  expect(response.statusCode, response.body).toBe(201);
  const created = response.json<Created>();
  assertValid("api/create_run_response.json", created);
  track(created.run_id);
  return created;
}

describe("POST /runs", () => {
  it("writes the run, RunStarted, and a queued job in one transaction", async () => {
    const created = await create({ max_attempts: 2 });
    expect(created.job).toMatchObject({ state: "queued", attempts: 0, max_attempts: 2 });
    const run = await pool.query<{ status: string; config: unknown }>(
      "SELECT status, config FROM runs WHERE id = $1",
      [created.run_id],
    );
    expect(run.rows[0]?.status).toBe("running");
    assertValid("run_config.json", run.rows[0]?.config);
    const events = await pool.query<{ seq: number; type: string; payload: unknown }>(
      "SELECT seq, type, payload FROM events WHERE run_id = $1 ORDER BY seq",
      [created.run_id],
    );
    expect(events.rows.map((row) => [row.seq, row.type])).toEqual([[1, "RunStarted"]]);
    assertValid("run_started.json", events.rows[0]?.payload);
  });

  it("leaves nothing behind when the job insert fails", async () => {
    const task = `rollback ${String(Math.random())}`;
    // Its own pool: the patched client goes back into it, not the shared one.
    const own = createPool(DATABASE_URL);
    const failing = new Proxy(own, {
      get(target, property, receiver) {
        if (property !== "connect") {
          return Reflect.get(target, property, receiver) as unknown;
        }
        return async () => {
          const client = await target.connect();
          const query = client.query.bind(client);
          (client as { query: unknown }).query = (text: unknown, ...rest: unknown[]) => {
            if (typeof text === "string" && text.includes("INSERT INTO run_jobs")) {
              return Promise.reject(new Error("injected failure"));
            }
            return (query as (...args: unknown[]) => unknown)(text, ...rest);
          };
          return client;
        };
      },
    });
    const broken = buildApp({ pool: failing, systemPrompt: loadSystemPrompt() });
    const response = await broken.inject({ method: "POST", url: "/runs", payload: { task } });
    await broken.close();
    await own.end();
    expect(response.statusCode).toBe(500);
    const left = await pool.query("SELECT id FROM runs WHERE task = $1", [task]);
    expect(left.rowCount).toBe(0);
  });

  it("rejects a bad body with 400 and the error shape", async () => {
    for (const payload of [{}, { task: "" }, { task: "x", provider: "nope" }, { task: "x", openai_api_key: "k" }]) {
      const response = await app.inject({ method: "POST", url: "/runs", payload });
      expect(response.statusCode, JSON.stringify(payload)).toBe(400);
      assertValid("api/error_response.json", response.json());
    }
  });
});

describe("POST /runs pricing", () => {
  it("rejects an unpriced model up front and writes nothing", async () => {
    const task = `unpriced ${String(Math.random())}`;
    for (const payload of [
      { task, provider: "openai", model: "any-model" },
      { task, provider: "gemini", model: "any-model" },
      { task, provider: "openai_compat", model: "m", base_url: "http://127.0.0.1:9/v1" },
      { task, provider: "anthropic", model: "claude-not-in-the-table" },
      { task, provider: "fake", model: "fake-model", fallback: "openai:any-model" },
      { task, provider: "fake", model: "fake-model", fallback: "nope:model" },
    ]) {
      const response = await app.inject({ method: "POST", url: "/runs", payload });
      expect(response.statusCode, JSON.stringify(payload)).toBe(400);
      assertValid("api/error_response.json", response.json());
    }
    const message = (
      await app.inject({
        method: "POST",
        url: "/runs",
        payload: { task, provider: "openai", model: "any-model" },
      })
    ).json<{ error: string }>().error;
    expect(message).toContain("openai:any-model");
    expect(message).toContain("price");
    const left = await pool.query("SELECT id FROM runs WHERE task = $1", [task]);
    expect(left.rowCount).toBe(0);
  });

  it("accepts priced, free, and explicitly priced models", async () => {
    await create({ provider: "anthropic", model: "claude-haiku-5-5" });
    await create({ provider: "fake", model: "fake-model", fallback: "groq:some-model" });
    await create({
      provider: "openai",
      model: "any-model",
      price: { input_per_million: "1", output_per_million: "2" },
    });
  });
});

describe("GET /runs", () => {
  it("returns the run with its events and job", async () => {
    const created = await create();
    const response = await app.inject({ method: "GET", url: `/runs/${created.run_id}` });
    expect(response.statusCode).toBe(200);
    const detail = response.json<{ events: { type: string }[]; job: { id: number } }>();
    assertValid("api/run_detail_response.json", detail);
    expect(detail.events.map((event) => event.type)).toEqual(["RunStarted"]);
    expect(detail.job.id).toBe(created.job.id);

    const listed = await app.inject({ method: "GET", url: "/runs?limit=500" });
    assertValid("api/list_runs_response.json", listed.json());
    const ids = listed.json<{ runs: { run_id: string }[] }>().runs.map((run) => run.run_id);
    expect(ids).toContain(created.run_id);
  });

  it("404s an unknown run and 400s a malformed id", async () => {
    const missing = await app.inject({ method: "GET", url: "/runs/00000000-0000-0000-0000-000000000000" });
    expect(missing.statusCode).toBe(404);
    assertValid("api/error_response.json", missing.json());
    const malformed = await app.inject({ method: "GET", url: "/runs/not-a-uuid" });
    expect(malformed.statusCode).toBe(400);
  });
});

describe("POST /runs/:id/cancel", () => {
  it("appends RunFailed, cancels the job, and refuses a second cancel", async () => {
    const created = await create();
    const response = await app.inject({ method: "POST", url: `/runs/${created.run_id}/cancel` });
    expect(response.statusCode).toBe(200);
    const body = response.json<{ status: string; job: { state: string } }>();
    assertValid("api/cancel_response.json", body);
    expect(body).toMatchObject({ status: "failed", job: { state: "canceled" } });
    const events = await pool.query<{ seq: number; type: string }>(
      "SELECT seq, type FROM events WHERE run_id = $1 ORDER BY seq",
      [created.run_id],
    );
    expect(events.rows.map((row) => [row.seq, row.type])).toEqual([
      [1, "RunStarted"],
      [2, "RunFailed"],
    ]);
    const again = await app.inject({ method: "POST", url: `/runs/${created.run_id}/cancel` });
    expect(again.statusCode).toBe(409);
  });
});

describe("POST /runs/:id/resume", () => {
  it("keeps a live job, requeues after the job gave up, and refuses a closed run", async () => {
    const created = await create();
    const live = await app.inject({ method: "POST", url: `/runs/${created.run_id}/resume` });
    expect(live.statusCode).toBe(200);
    assertValid("api/resume_response.json", live.json());
    expect(live.json()).toMatchObject({ requeued: false, job: { id: created.job.id } });

    await pool.query(
      "UPDATE run_jobs SET state = 'failed', attempts = max_attempts, last_error = 'test' WHERE id = $1",
      [created.job.id],
    );
    const requeued = await app.inject({ method: "POST", url: `/runs/${created.run_id}/resume` });
    expect(requeued.statusCode).toBe(202);
    const body = requeued.json<{ requeued: boolean; job: { id: number; state: string; attempts: number } }>();
    expect(body.requeued).toBe(true);
    expect(body.job.id).not.toBe(created.job.id);
    expect(body.job).toMatchObject({ state: "queued", attempts: 0 });

    await app.inject({ method: "POST", url: `/runs/${created.run_id}/cancel` });
    const closed = await app.inject({ method: "POST", url: `/runs/${created.run_id}/resume` });
    expect(closed.statusCode).toBe(409);
  });
});

describe("GET /healthz", () => {
  it("reports the database", async () => {
    const response = await app.inject({ method: "GET", url: "/healthz" });
    expect(response.statusCode).toBe(200);
    assertValid("api/health_response.json", response.json());
  });
});
