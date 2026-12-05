/**
 * The system prompt a new run is started with. Python owns the text
 * (src/conductor/prompts.py) and writes it to schemas/run_defaults.json;
 * tests in both languages fail if the file and the module disagree.
 */

import { readFileSync } from "node:fs";

export const RUN_DEFAULTS_PATH = new URL("../../schemas/run_defaults.json", import.meta.url);

export function loadSystemPrompt(path: URL = RUN_DEFAULTS_PATH): string {
  const parsed: unknown = JSON.parse(readFileSync(path, "utf8"));
  if (
    typeof parsed !== "object" ||
    parsed === null ||
    !("system_prompt" in parsed) ||
    typeof parsed.system_prompt !== "string" ||
    parsed.system_prompt === ""
  ) {
    throw new Error(`${path.pathname} has no system_prompt string`);
  }
  return parsed.system_prompt;
}
