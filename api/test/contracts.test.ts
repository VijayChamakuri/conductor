/**
 * Contracts shared with Python. Set WRITE_SCHEMAS=1 (`npm run schemas`) to
 * rewrite schemas/api/ from the zod definitions; otherwise any drift fails.
 */

import { readFileSync, readdirSync, writeFileSync, mkdirSync } from "node:fs";

import { describe, expect, it } from "vitest";

import { loadPricing, loadSystemPrompt } from "../src/defaults.js";
import { buildRunStart } from "../src/runStarted.js";
import { API_SCHEMAS, CreateRunRequest, jsonSchemaOf } from "../src/schemas.js";
import { SCHEMAS_ROOT, assertValid, makeAjv, readSchema } from "./support.js";

const API_DIR = new URL("api/", SCHEMAS_ROOT);

function render(document: unknown): string {
  return `${JSON.stringify(document, null, 2)}\n`;
}

const names = Object.keys(API_SCHEMAS) as (keyof typeof API_SCHEMAS)[];

// `npm run schemas` writes before collection, so the checks below then pass
// against what was just written and the rest of the file still runs.
if (process.env.WRITE_SCHEMAS === "1") {
  mkdirSync(API_DIR, { recursive: true });
  for (const name of names) {
    writeFileSync(new URL(`${name}.json`, API_DIR), render(jsonSchemaOf(name)));
  }
}

describe("schemas/api", () => {
  it.each(names)("%s.json matches the zod definition", (name) => {
    const committed = readFileSync(new URL(`${name}.json`, API_DIR), "utf8");
    expect(committed, `run: cd api && npm run schemas`).toBe(render(jsonSchemaOf(name)));
  });

  it("has no file without a definition behind it", () => {
    const files = readdirSync(API_DIR).filter((file) => file.endsWith(".json"));
    expect(files.sort()).toEqual(names.map((name) => `${name}.json`).sort());
  });
});

describe("every schema in schemas/ compiles", () => {
  const files = [
    "run_started.json",
    "run_config.json",
    ...readdirSync(new URL("tools/", SCHEMAS_ROOT)).map((file) => `tools/${file}`),
    ...readdirSync(API_DIR).map((file) => `api/${file}`),
    ...readdirSync(new URL("mcp/", SCHEMAS_ROOT)).map((file) => `mcp/${file}`),
    ...readdirSync(new URL("events/", SCHEMAS_ROOT)).map((file) => `events/${file}`),
  ];
  it.each(files)("%s", (file) => {
    expect(() => makeAjv().compile(readSchema(file))).not.toThrow();
  });

  it.each(readdirSync(new URL("tools/", SCHEMAS_ROOT)))(
    "tools/%s is a flat object schema (providers reject top-level combinators)",
    (file) => {
      const schema = readSchema(`tools/${file}`);
      expect(schema.type).toBe("object");
      for (const key of ["oneOf", "anyOf", "allOf"]) {
        expect(schema).not.toHaveProperty(key);
      }
    },
  );
});

describe("RunStarted written by the API", () => {
  const runId = "4b0c7f1e-6a43-4b8e-9f51-2f8e7a6c1d22";

  it("matches schemas/run_started.json and schemas/run_config.json with defaults", () => {
    const spec = CreateRunRequest.parse({ task: "Create hello.txt" });
    const start = buildRunStart(spec, runId, loadSystemPrompt());
    assertValid("run_started.json", start.payload);
    assertValid("run_config.json", start.config);
    expect(start.workspaceDir).toBe(`workspaces/${runId}`);
  });

  it("matches with every field set, as the Python CLI sends it", () => {
    const body = {
      task: "Create hello.txt",
      provider: "anthropic",
      model: "claude-haiku-5-5",
      budget: { max_dollars: "0.05", max_tokens: 50000, max_wall_seconds: 120.5, max_steps: 8 },
      temperature: 0,
      max_output_tokens: 1024,
      thinking: "disabled",
      effort: "low",
      cache_enabled: true,
      cache_salt: "salt",
      sandbox: "docker",
      sandbox_allow: "example.com",
      fallback: "groq",
      mcp_command: "python -m conductor.mcp.demo_server",
      workspace_root: "/tmp/workspaces/",
      base_url: "http://127.0.0.1:8000/v1",
      retry_attempts: 4,
      price: { input_per_million: "0.5", output_per_million: "1.5" },
      response_schema: { type: "object", properties: { ok: { type: "boolean" } } },
      sandbox_runtime: "gvisor",
      allow_hosts: ["example.com", "*.example.org"],
      sandbox_timeout: 90,
      sandbox_browser: true,
    };
    assertValid("api/create_run_request.json", body);
    const start = buildRunStart(CreateRunRequest.parse(body), runId, loadSystemPrompt());
    assertValid("run_started.json", start.payload);
    assertValid("run_config.json", start.config);
    expect(start.workspaceDir).toBe(`/tmp/workspaces/${runId}`);
  });

  it("reads the price table Python wrote", () => {
    const pricing = loadPricing();
    expect(pricing.freeProviders).toContain("fake");
    expect(pricing.priced.anthropic).toContain("claude-haiku-5-5");
  });

  it("uses the system prompt Python wrote", () => {
    expect(loadSystemPrompt()).toContain("You are an agent running inside Conductor.");
  });

  it("rejects a request that tries to carry a key", () => {
    const result = CreateRunRequest.safeParse({ task: "x", anthropic_api_key: "nope" });
    expect(result.success).toBe(false);
  });
});
