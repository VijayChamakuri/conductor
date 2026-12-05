/**
 * What the API reads from schemas/run_defaults.json, which Python writes
 * (`python -m conductor.contracts`): the system prompt a new run starts with
 * (src/conductor/prompts.py) and which models have a price
 * (src/conductor/pricing.py). Tests in both languages fail if the file and
 * the Python modules disagree.
 */

import { readFileSync } from "node:fs";

export const RUN_DEFAULTS_PATH = new URL("../../schemas/run_defaults.json", import.meta.url);

export interface Pricing {
  freeProviders: string[];
  priced: Record<string, string[]>;
}

interface RunDefaults {
  system_prompt?: unknown;
  pricing?: { free_providers?: unknown; priced?: unknown };
}

function read(path: URL): RunDefaults {
  const parsed: unknown = JSON.parse(readFileSync(path, "utf8"));
  if (typeof parsed !== "object" || parsed === null) {
    throw new Error(`${path.pathname} is not a JSON object`);
  }
  return parsed;
}

export function loadSystemPrompt(path: URL = RUN_DEFAULTS_PATH): string {
  const prompt = read(path).system_prompt;
  if (typeof prompt !== "string" || prompt === "") {
    throw new Error(`${path.pathname} has no system_prompt string`);
  }
  return prompt;
}

export function loadPricing(path: URL = RUN_DEFAULTS_PATH): Pricing {
  const pricing = read(path).pricing;
  const free = pricing?.free_providers;
  const priced = pricing?.priced;
  if (!Array.isArray(free) || typeof priced !== "object" || priced === null) {
    throw new Error(`${path.pathname} has no pricing table`);
  }
  return {
    freeProviders: free.map(String),
    priced: Object.fromEntries(
      Object.entries(priced as Record<string, unknown>).map(([provider, models]) => [
        provider,
        Array.isArray(models) ? models.map(String) : [],
      ]),
    ),
  };
}
