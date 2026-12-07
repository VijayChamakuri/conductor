/**
 * HTTP routes. The handlers validate with zod and call runs.ts; nothing here
 * decides a job transition on its own.
 *
 *   POST /runs              create a run, its RunStarted event, and a queued job
 *                           (400 for a model without a price, ADR 0012)
 *   GET  /runs              recent runs with their latest job state
 *   GET  /runs/:id          the run, its latest job, and every event
 *   POST /runs/:id/cancel   append RunFailed and cancel the live job
 *   POST /runs/:id/resume   queue a new job unless one is live
 *   GET  /healthz           database reachable and migrated
 *   POST /github/webhook    GitHub App deliveries (github.ts), when configured
 *   *    /playground/api/*  playground sessions and runs (playground.ts)
 *
 * With CONDUCTOR_API_TOKEN set, every route except the webhook and the
 * playground needs `Authorization: Bearer TOKEN` (auth.ts).
 */

import Fastify, { LogController, type FastifyInstance, type FastifyReply } from "fastify";
import type { z } from "zod";

import { registerTokenAuth } from "./auth.js";
import type { GithubConfig, PlaygroundConfig } from "./config.js";
import type { Pool } from "./db.js";
import { registerGithubWebhook } from "./github.js";
import type { Fetch, GithubClient } from "./githubClient.js";
import { registerPlayground } from "./playground.js";
import { loadPricing, type Pricing } from "./defaults.js";
import { instrumentRoutes, submittedTraceparent, type Telemetry } from "./otel.js";
import { priceProblem } from "./pricing.js";
import { Conflict, NotFound, cancelRun, createRun, getRun, listRuns, resumeRun } from "./runs.js";
import {
  CancelResponse,
  CreateRunRequest,
  CreateRunResponse,
  ListRunsQuery,
  ListRunsResponse,
  ResumeResponse,
  RunDetailResponse,
  RunId,
} from "./schemas.js";

export interface AppOptions {
  pool: Pool;
  systemPrompt: string;
  pricing?: Pricing;
  logger?: boolean;
  telemetry?: Telemetry | undefined;
  /** Empty or absent: no auth (the local default). */
  apiToken?: string;
  github?: { config: GithubConfig; client: GithubClient } | undefined;
  playground?: { config: PlaygroundConfig; fetch?: Fetch } | undefined;
}

export function buildApp({
  pool,
  systemPrompt,
  pricing = loadPricing(),
  logger = false,
  telemetry,
  apiToken = "",
  github,
  playground,
}: AppOptions): FastifyInstance {
  const app = Fastify({
    logger,
    bodyLimit: 1_048_576,
    logController: new LogController({ disableRequestLogging: true }),
  });
  if (telemetry) instrumentRoutes(app, telemetry.tracer);
  registerTokenAuth(app, apiToken);
  if (github) registerGithubWebhook(app, pool, github.config, github.client, systemPrompt);
  if (playground) registerPlayground(app, pool, playground.config, systemPrompt, playground.fetch);

  app.setErrorHandler(async (err, _request, reply) => {
    if (err instanceof NotFound) {
      return reply.code(404).send({ error: err.message });
    }
    if (err instanceof Conflict) {
      return reply.code(409).send({ error: err.message });
    }
    const status =
      typeof (err as { statusCode?: unknown }).statusCode === "number"
        ? (err as { statusCode: number }).statusCode
        : 500;
    if (status >= 500) {
      app.log.error({ status }, "request failed");
      return reply.code(status).send({ error: "internal error" });
    }
    return reply.code(status).send({ error: err instanceof Error ? err.message : String(err) });
  });

  app.get("/healthz", async (_request, reply) => {
    try {
      await pool.query("SELECT 1 FROM run_jobs LIMIT 0");
      return { ok: true, database: "ok" };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return reply.code(503).send({ ok: false, database: message });
    }
  });

  app.post("/runs", async (request, reply) => {
    const spec = parse(CreateRunRequest, request.body ?? {}, reply);
    if (!spec) {
      return reply;
    }
    let problem: string | null;
    try {
      problem = priceProblem(spec, pricing);
    } catch (err) {
      problem = err instanceof Error ? err.message : String(err);
    }
    if (problem !== null) {
      return reply.code(400).send({ error: problem });
    }
    const created = await createRun(pool, spec, systemPrompt, submittedTraceparent(request));
    submittedTraceparent(request, created.runId);
    return reply
      .code(201)
      .send(CreateRunResponse.parse({ run_id: created.runId, job: created.job }));
  });

  app.get("/runs", async (request, reply) => {
    const query = parse(ListRunsQuery, request.query ?? {}, reply);
    if (!query) {
      return reply;
    }
    const runs = await listRuns(pool, query.limit);
    return ListRunsResponse.parse({
      runs: runs.map((run) => ({
        run_id: run.run_id,
        task: run.task,
        status: run.status,
        job_state: run.job_state,
        created_at: run.created_at,
        updated_at: run.updated_at,
      })),
    });
  });

  app.get<{ Params: { id: string } }>("/runs/:id", async (request, reply) => {
    const id = parse(RunId, request.params.id, reply);
    if (!id) {
      return reply;
    }
    submittedTraceparent(request, id);
    return RunDetailResponse.parse(await getRun(pool, id));
  });

  app.post<{ Params: { id: string } }>("/runs/:id/cancel", async (request, reply) => {
    const id = parse(RunId, request.params.id, reply);
    if (!id) {
      return reply;
    }
    submittedTraceparent(request, id);
    const canceled = await cancelRun(pool, id);
    if (canceled.terminalSeconds !== null) telemetry?.failRun(canceled.terminalSeconds);
    return CancelResponse.parse({ run_id: id, status: canceled.status, job: canceled.job });
  });

  app.post<{ Params: { id: string } }>("/runs/:id/resume", async (request, reply) => {
    const id = parse(RunId, request.params.id, reply);
    if (!id) {
      return reply;
    }
    const resumed = await resumeRun(pool, id, submittedTraceparent(request, id));
    return reply
      .code(resumed.requeued ? 202 : 200)
      .send(ResumeResponse.parse({ run_id: id, job: resumed.job, requeued: resumed.requeued }));
  });

  return app;
}

/** Parse or send a 400 with zod's message. Returns undefined when it sent the 400. */
function parse<S extends z.ZodType>(
  schema: S,
  input: unknown,
  reply: FastifyReply,
): z.output<S> | undefined {
  const result = schema.safeParse(input);
  if (result.success) {
    return result.data;
  }
  const detail = result.error.issues
    .map((issue) => `${issue.path.join(".") || "body"}: ${issue.message}`)
    .join("; ");
  void reply.code(400).send({ error: `invalid request: ${detail}` });
  return undefined;
}
