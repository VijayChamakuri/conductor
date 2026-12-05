/**
 * The first event of a run and the runs.config snapshot, built from a
 * validated request. These must match what conductor.loop.prepare_run
 * writes for the same settings: the worker folds them with the same code.
 * schemas/run_started.json and schemas/run_config.json are the contract, and
 * both languages validate their own output against them.
 */

import type { CreateRunRequest } from "./schemas.js";

export interface RunStart {
  workspaceDir: string;
  payload: Record<string, unknown>;
  config: Record<string, unknown>;
}

export function buildRunStart(spec: CreateRunRequest, runId: string, systemPrompt: string): RunStart {
  const workspaceDir = `${spec.workspace_root.replace(/\/+$/, "")}/${runId}`;
  const payload = {
    run_id: runId,
    task: spec.task,
    provider: spec.provider,
    model: spec.model,
    workspace: workspaceDir,
    system: systemPrompt,
    budget: {
      max_dollars: spec.budget.max_dollars,
      max_tokens: spec.budget.max_tokens,
      max_wall_seconds: spec.budget.max_wall_seconds,
      max_steps: spec.budget.max_steps,
    },
    temperature: spec.temperature,
    max_output_tokens: spec.max_output_tokens,
    thinking: spec.thinking,
    effort: spec.effort,
    cache_enabled: spec.cache_enabled,
    cache_salt: spec.cache_salt,
    base_url: spec.base_url,
    price: spec.price,
    response_schema: spec.response_schema,
  };
  // Settings.public_dict(): the non-secret fields a resume reads back.
  const config = {
    provider: spec.provider,
    model: spec.model,
    max_dollars: spec.budget.max_dollars,
    max_tokens: spec.budget.max_tokens,
    max_wall_seconds: spec.budget.max_wall_seconds,
    max_steps: spec.budget.max_steps,
    max_output_tokens: spec.max_output_tokens,
    temperature: spec.temperature,
    cache_enabled: spec.cache_enabled,
    thinking: spec.thinking,
    effort: spec.effort,
    sandbox: spec.sandbox,
    sandbox_allow: spec.sandbox_allow,
    cache_salt: spec.cache_salt,
    fallback: spec.fallback,
    mcp_command: spec.mcp_command,
    retry_attempts: spec.retry_attempts,
    sandbox_runtime: spec.sandbox_runtime,
    allow_hosts: spec.allow_hosts,
    sandbox_timeout: spec.sandbox_timeout,
    sandbox_browser: spec.sandbox_browser,
  };
  return { workspaceDir, payload, config };
}
