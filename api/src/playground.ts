/**
 * Playground routes under /playground/api (ADR 0018). Public: they carry
 * their own session cookie instead of the API token.
 *
 *   GET  /playground/api/config                   auth mode, model, limits
 *   POST /playground/api/login/invite             {code} -> session cookie
 *   GET  /playground/api/login/github             redirect to GitHub OAuth
 *   GET  /playground/api/login/github/callback    OAuth code -> session cookie
 *   POST /playground/api/logout
 *   GET  /playground/api/me                       user and runs used today
 *   POST /playground/api/runs                     {task} -> 201 {run_id}
 *   GET  /playground/api/runs                     the user's runs
 *   GET  /playground/api/runs/:id                 one of the user's runs and its trace
 *
 * Every run uses the configured model, a per-run cap of at most 0.05 USD, no
 * sandbox egress, and counts against the user's daily limit (UTC day),
 * checked under a per-user advisory lock. The worker's global daily spend
 * guard applies on top.
 */

import { createHash, randomBytes } from "node:crypto";

import type { FastifyInstance, FastifyReply, FastifyRequest } from "fastify";
import { z } from "zod";

import { sameSecret } from "./auth.js";
import type { PlaygroundConfig } from "./config.js";
import { transaction, type Pool } from "./db.js";
import type { Fetch } from "./githubClient.js";
import { agentRunSpec } from "./github.js";
import { getRun, insertRun } from "./runs.js";
import { RunId } from "./schemas.js";

export const SESSION_COOKIE = "conductor_session";
const STATE_COOKIE = "conductor_oauth_state";
const SESSION_SECONDS = 7 * 24 * 3600;
const TaskBody = z.strictObject({ task: z.string().trim().min(1).max(4000) });
const InviteBody = z.strictObject({ code: z.string().min(1).max(200) });

interface User {
  id: string;
  name: string;
}

export function cookies(header: string | undefined): Record<string, string> {
  const found: Record<string, string> = {};
  for (const part of (header ?? "").split(";")) {
    const index = part.indexOf("=");
    if (index > 0) {
      found[part.slice(0, index).trim()] = decodeURIComponent(part.slice(index + 1).trim());
    }
  }
  return found;
}

function digest(token: string): string {
  return createHash("sha256").update(token).digest("hex");
}

export function registerPlayground(
  app: FastifyInstance,
  pool: Pool,
  config: PlaygroundConfig,
  systemPrompt: string,
  fetchImpl: Fetch = fetch,
): void {
  const secure = config.publicUrl.startsWith("https://") ? "; Secure" : "";
  const cookie = (name: string, value: string, maxAge: number): string =>
    `${name}=${encodeURIComponent(value)}; Path=/playground; HttpOnly; SameSite=Lax; Max-Age=${String(maxAge)}${secure}`;

  async function startSession(reply: FastifyReply, user: User): Promise<void> {
    const token = randomBytes(32).toString("base64url");
    await pool.query(
      `INSERT INTO playground_sessions (token_hash, user_id, user_name, expires_at)
       VALUES ($1, $2, $3, now() + make_interval(secs => $4))`,
      [digest(token), user.id, user.name, SESSION_SECONDS],
    );
    void reply.header("set-cookie", cookie(SESSION_COOKIE, token, SESSION_SECONDS));
  }

  async function currentUser(request: FastifyRequest): Promise<User | null> {
    const token = cookies(request.headers.cookie)[SESSION_COOKIE];
    if (!token) {
      return null;
    }
    const found = await pool.query<{ user_id: string; user_name: string }>(
      "SELECT user_id, user_name FROM playground_sessions WHERE token_hash = $1 AND expires_at > now()",
      [digest(token)],
    );
    const row = found.rows[0];
    return row ? { id: row.user_id, name: row.user_name } : null;
  }

  async function runsToday(userId: string, db: { query: Pool["query"] } = pool): Promise<number> {
    const counted = await db.query<{ n: string }>(
      `SELECT count(*) AS n FROM playground_runs
       WHERE user_id = $1
         AND created_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'`,
      [userId],
    );
    return Number(counted.rows[0]?.n ?? 0);
  }

  app.get("/playground/api/config", () => ({
    auth: config.auth,
    model: `${config.run.provider}:${config.run.model}`,
    max_dollars: config.runMaxDollars,
    runs_per_day: config.runsPerDay,
  }));

  // Everything below needs the playground switched on.
  app.addHook("onRequest", async (request, reply) => {
    const path = request.url.split("?", 1)[0] ?? "";
    if (path.startsWith("/playground/api/") && path !== "/playground/api/config" && config.auth === "off") {
      return reply.code(404).send({ error: "the playground is off" });
    }
  });

  app.post("/playground/api/login/invite", async (request, reply) => {
    if (config.auth !== "invite") {
      return reply.code(404).send({ error: "invite sign-in is off" });
    }
    const body = InviteBody.safeParse(request.body);
    const code = body.success ? body.data.code : "";
    const match = config.inviteCodes.find((candidate) => sameSecret(code, candidate));
    if (match === undefined) {
      return reply.code(401).send({ error: "unknown invite code" });
    }
    // The user id is a digest of the code: invite users never share limits.
    await startSession(reply, { id: `invite:${digest(match).slice(0, 16)}`, name: "invited user" });
    return reply.code(204).send();
  });

  app.get("/playground/api/login/github", async (_request, reply) => {
    if (config.auth !== "github") {
      return reply.code(404).send({ error: "GitHub sign-in is off" });
    }
    const state = randomBytes(16).toString("base64url");
    const target = new URL(`${config.webUrl}/login/oauth/authorize`);
    target.searchParams.set("client_id", config.oauthClientId);
    target.searchParams.set("redirect_uri", `${config.publicUrl}/playground/api/login/github/callback`);
    target.searchParams.set("state", state);
    // No scope: the public profile is all the playground needs.
    return reply.header("set-cookie", cookie(STATE_COOKIE, state, 600)).redirect(target.toString());
  });

  app.get<{ Querystring: { code?: string; state?: string } }>(
    "/playground/api/login/github/callback",
    async (request, reply) => {
      if (config.auth !== "github") {
        return reply.code(404).send({ error: "GitHub sign-in is off" });
      }
      const expected = cookies(request.headers.cookie)[STATE_COOKIE] ?? "";
      const { code, state } = request.query;
      if (!code || !state || expected === "" || !sameSecret(state, expected)) {
        return reply.code(400).send({ error: "OAuth state mismatch" });
      }
      try {
        const exchanged = await fetchImpl(`${config.webUrl}/login/oauth/access_token`, {
          method: "POST",
          headers: { accept: "application/json", "content-type": "application/json" },
          body: JSON.stringify({
            client_id: config.oauthClientId,
            client_secret: config.oauthClientSecret,
            code,
          }),
        });
        const tokenBody = (await exchanged.json()) as { access_token?: unknown };
        if (!exchanged.ok || typeof tokenBody.access_token !== "string") {
          return await reply.code(401).send({ error: "GitHub token exchange failed" });
        }
        const profile = await fetchImpl(`${config.apiUrl}/user`, {
          headers: {
            accept: "application/vnd.github+json",
            authorization: `Bearer ${tokenBody.access_token}`,
            "user-agent": "conductor-playground",
          },
        });
        const user = (await profile.json()) as { id?: unknown; login?: unknown };
        if (!profile.ok || typeof user.id !== "number" || typeof user.login !== "string") {
          return await reply.code(401).send({ error: "GitHub profile fetch failed" });
        }
        await startSession(reply, { id: `github:${String(user.id)}`, name: user.login });
      } catch {
        return reply.code(502).send({ error: "GitHub unreachable" });
      }
      void reply.header("set-cookie", cookie(STATE_COOKIE, "", 0));
      return reply.redirect("/playground");
    },
  );

  app.post("/playground/api/logout", async (request, reply) => {
    const token = cookies(request.headers.cookie)[SESSION_COOKIE];
    if (token) {
      await pool.query("DELETE FROM playground_sessions WHERE token_hash = $1", [digest(token)]);
    }
    return reply.header("set-cookie", cookie(SESSION_COOKIE, "", 0)).code(204).send();
  });

  app.get("/playground/api/me", async (request, reply) => {
    const user = await currentUser(request);
    if (!user) {
      return reply.code(401).send({ error: "sign in first" });
    }
    return { user: user.name, runs_today: await runsToday(user.id), runs_per_day: config.runsPerDay };
  });

  app.post("/playground/api/runs", async (request, reply) => {
    const user = await currentUser(request);
    if (!user) {
      return reply.code(401).send({ error: "sign in first" });
    }
    const body = TaskBody.safeParse(request.body);
    if (!body.success) {
      return reply.code(400).send({ error: "task must be 1 to 4000 characters" });
    }
    const created = await transaction(pool, async (db) => {
      await db.query("SELECT pg_advisory_xact_lock(hashtext($1))", [`playground:${user.id}`]);
      if ((await runsToday(user.id, db)) >= config.runsPerDay) {
        return null;
      }
      const spec = agentRunSpec(body.data.task, config.run, config.runMaxDollars, {
        allow_hosts: [],
        budget: { max_dollars: config.runMaxDollars, max_steps: 8, max_wall_seconds: 120 },
      });
      const run = await insertRun(db, spec, systemPrompt);
      await db.query("INSERT INTO playground_runs (run_id, user_id) VALUES ($1, $2)", [
        run.runId,
        user.id,
      ]);
      return run;
    });
    if (created === null) {
      return reply
        .code(429)
        .send({ error: `daily limit reached: ${String(config.runsPerDay)} runs per day` });
    }
    return reply.code(201).send({ run_id: created.runId });
  });

  app.get("/playground/api/runs", async (request, reply) => {
    const user = await currentUser(request);
    if (!user) {
      return reply.code(401).send({ error: "sign in first" });
    }
    const runs = await pool.query<{ run_id: string; task: string; status: string; created_at: Date }>(
      `SELECT r.id AS run_id, r.task, r.status, r.created_at
       FROM playground_runs p JOIN runs r ON r.id = p.run_id
       WHERE p.user_id = $1 ORDER BY r.created_at DESC LIMIT 50`,
      [user.id],
    );
    return {
      runs: runs.rows.map((row) => ({ ...row, created_at: row.created_at.toISOString() })),
    };
  });

  app.get<{ Params: { id: string } }>("/playground/api/runs/:id", async (request, reply) => {
    const user = await currentUser(request);
    if (!user) {
      return reply.code(401).send({ error: "sign in first" });
    }
    const id = RunId.safeParse(request.params.id);
    if (!id.success) {
      return reply.code(404).send({ error: "no such run" });
    }
    const owned = await pool.query("SELECT 1 FROM playground_runs WHERE run_id = $1 AND user_id = $2", [
      id.data,
      user.id,
    ]);
    if (!owned.rowCount) {
      // Same answer as a missing run: ids of other users' runs are not confirmed.
      return reply.code(404).send({ error: "no such run" });
    }
    const detail = await getRun(pool, id.data);
    return { run: detail.run, events: detail.events };
  });
}
