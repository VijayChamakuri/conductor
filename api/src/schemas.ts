/**
 * Request and response shapes. zod validates requests at runtime; the same
 * definitions are written to schemas/api/*.json (`npm run schemas`), which
 * the Python client's contract test reads. test/contracts.test.ts fails when
 * the committed files drift from these definitions.
 */

import { z } from "zod";

import { JOB_STATES } from "./machine.js";

// conductor.config.PROVIDERS. schemas/run_started.json lists the same names.
export const PROVIDERS = [
  "anthropic",
  "openai",
  "gemini",
  "openai_compat",
  "groq",
  "ollama",
  "fake",
] as const;

// Accepts any RFC 4122 layout, including the nil UUID a client may probe with.
export const RunId = z
  .string()
  .regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i, "must be a UUID");

const Decimal = z.string().regex(/^\d+(\.\d+)?$/, "must be a non-negative decimal string");

// Defaults match conductor.config.Settings, except provider and model: an
// API caller that names neither gets the free fake provider, not a paid one.
export const CreateRunRequest = z
  .strictObject({
    task: z.string().min(1).max(100_000),
    provider: z.enum(PROVIDERS).default("fake"),
    model: z.string().min(1).default("fake-model"),
    budget: z
      .strictObject({
        max_dollars: Decimal.default("0.05"),
        max_tokens: z.int().min(1).default(50_000),
        max_wall_seconds: z.number().min(0).default(120),
        max_steps: z.int().min(0).default(8),
      })
      .prefault({}),
    temperature: z.number().min(0).default(0),
    max_output_tokens: z.int().min(1).default(1024),
    thinking: z.enum(["disabled", "adaptive"]).default("disabled"),
    effort: z.enum(["low", "medium", "high", "xhigh", "max"]).default("low"),
    cache_enabled: z.boolean().default(true),
    cache_salt: z.string().default(""),
    sandbox: z.enum(["local", "docker"]).default("local"),
    sandbox_allow: z.string().default(""),
    fallback: z.string().default(""),
    mcp_command: z.string().default(""),
    workspace_root: z.string().min(1).default("workspaces"),
    max_attempts: z.int().min(1).max(10).default(3),
    // Milestone 3 (ADR 0012). base_url is the openai_compat endpoint; price
    // prices a model the Python table does not know; response_schema is the
    // JSON Schema the final answer must match. API keys are never accepted.
    base_url: z.string().default(""),
    retry_attempts: z.int().min(1).max(10).default(3),
    price: z
      .strictObject({ input_per_million: Decimal, output_per_million: Decimal })
      .nullable()
      .default(null),
    response_schema: z.record(z.string(), z.unknown()).nullable().default(null),
    // Milestone 4 (ADR 0013): the sandbox the worker builds for this run.
    sandbox_runtime: z.enum(["docker", "gvisor"]).default("docker"),
    allow_hosts: z
      .array(z.string().regex(/^(\*\.)?[a-z0-9.-]+$/, "must be a lower-case hostname"))
      .max(50)
      .default([]),
    sandbox_timeout: z.number().min(1).max(600).default(60),
    sandbox_browser: z.boolean().default(false),
  })
  .meta({ title: "CreateRunRequest" });
export type CreateRunRequest = z.output<typeof CreateRunRequest>;

export const Job = z
  .strictObject({
    id: z.int(),
    run_id: RunId,
    kind: z.enum(["run", "eval"]),
    state: z.enum(JOB_STATES),
    attempts: z.int().min(0),
    max_attempts: z.int().min(1),
    lease_owner: z.string().nullable(),
    lease_expires_at: z.iso.datetime({ offset: true }).nullable(),
    last_error: z.string().nullable(),
    created_at: z.iso.datetime({ offset: true }),
    updated_at: z.iso.datetime({ offset: true }),
  })
  .meta({ title: "Job" });
export type Job = z.infer<typeof Job>;

export const RunStatus = z.enum(["running", "completed", "failed", "budget_exceeded"]);

export const Run = z
  .strictObject({
    run_id: RunId,
    task: z.string(),
    status: RunStatus,
    workspace_dir: z.string(),
    config: z.record(z.string(), z.unknown()),
    created_at: z.iso.datetime({ offset: true }),
    updated_at: z.iso.datetime({ offset: true }),
  })
  .meta({ title: "Run" });
export type Run = z.infer<typeof Run>;

export const EventType = z.enum([
  "RunStarted",
  "ModelRequested",
  "ModelResponded",
  "ToolCalled",
  "Observation",
  "BudgetExceeded",
  "RunCompleted",
  "RunFailed",
]);

export const Event = z
  .strictObject({
    seq: z.int().min(1),
    type: EventType,
    payload: z.record(z.string(), z.unknown()),
    idempotency_key: z.string().nullable(),
    created_at: z.iso.datetime({ offset: true }),
  })
  .meta({ title: "Event" });
export type Event = z.infer<typeof Event>;

export const CreateRunResponse = z
  .strictObject({ run_id: RunId, job: Job })
  .meta({ title: "CreateRunResponse" });

export const RunDetailResponse = z
  .strictObject({ run: Run, job: Job.nullable(), events: z.array(Event) })
  .meta({ title: "RunDetailResponse" });

export const RunSummary = z.strictObject({
  run_id: RunId,
  task: z.string(),
  status: RunStatus,
  job_state: z.enum(JOB_STATES).nullable(),
  created_at: z.iso.datetime({ offset: true }),
  updated_at: z.iso.datetime({ offset: true }),
});

export const ListRunsQuery = z.strictObject({
  limit: z.coerce.number().int().min(1).max(500).default(50),
});

export const ListRunsResponse = z
  .strictObject({ runs: z.array(RunSummary) })
  .meta({ title: "ListRunsResponse" });

export const ResumeResponse = z
  .strictObject({ run_id: RunId, job: Job, requeued: z.boolean() })
  .meta({ title: "ResumeResponse" });

export const CancelResponse = z
  .strictObject({ run_id: RunId, status: RunStatus, job: Job.nullable() })
  .meta({ title: "CancelResponse" });

export const ErrorResponse = z.strictObject({ error: z.string() }).meta({ title: "ErrorResponse" });

export const HealthResponse = z
  .strictObject({ ok: z.boolean(), database: z.string() })
  .meta({ title: "HealthResponse" });

/** Every shape written to schemas/api/, by file name. Requests use the input side. */
export const API_SCHEMAS = {
  create_run_request: { schema: CreateRunRequest, io: "input" },
  create_run_response: { schema: CreateRunResponse, io: "output" },
  run_detail_response: { schema: RunDetailResponse, io: "output" },
  list_runs_response: { schema: ListRunsResponse, io: "output" },
  resume_response: { schema: ResumeResponse, io: "output" },
  cancel_response: { schema: CancelResponse, io: "output" },
  error_response: { schema: ErrorResponse, io: "output" },
  health_response: { schema: HealthResponse, io: "output" },
  job: { schema: Job, io: "output" },
  run: { schema: Run, io: "output" },
  event: { schema: Event, io: "output" },
} as const;

export function jsonSchemaOf(name: keyof typeof API_SCHEMAS): Record<string, unknown> {
  const entry = API_SCHEMAS[name];
  return z.toJSONSchema(entry.schema, { io: entry.io, target: "draft-2020-12" });
}
