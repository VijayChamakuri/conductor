/**
 * Pure helpers for the playground pages. The pages talk only to the API's
 * /playground/api routes (same origin behind Caddy; a Next rewrite in dev).
 */

export type PlaygroundEvent = {
  seq: number;
  type: string;
  payload: Record<string, unknown>;
  created_at: string;
};

export type TraceSummary = {
  finished: boolean;
  outcome: string;
  answer: string | null;
  modelCalls: number;
  toolCalls: number;
  costUsd: number;
};

const TERMINAL = new Set(["RunCompleted", "RunFailed", "BudgetExceeded"]);

function cost(payload: Record<string, unknown>): number {
  const usage = payload.usage;
  if (typeof usage !== "object" || usage === null) return 0;
  const value = Number((usage as Record<string, unknown>).estimated_cost_usd);
  return Number.isFinite(value) ? value : 0;
}

export function summarize(events: PlaygroundEvent[]): TraceSummary {
  const last = events.at(-1);
  const finished = last !== undefined && TERMINAL.has(last.type);
  let outcome = "running";
  let answer: string | null = null;
  if (finished && last) {
    if (last.type === "RunCompleted") {
      outcome = "completed";
      answer = typeof last.payload.answer === "string" ? last.payload.answer : null;
    } else if (last.type === "BudgetExceeded") {
      outcome = `budget: ${String(last.payload.reason ?? "")}`;
    } else {
      outcome = `failed: ${String(last.payload.error_type ?? "")}`;
    }
  }
  return {
    finished,
    outcome,
    answer,
    modelCalls: events.filter((event) => event.type === "ModelResponded").length,
    toolCalls: events.filter((event) => event.type === "ToolCalled").length,
    costUsd: events
      .filter((event) => event.type === "ModelResponded")
      .reduce((total, event) => total + cost(event.payload), 0),
  };
}

export function usage(runsToday: number, runsPerDay: number): string {
  const left = Math.max(runsPerDay - runsToday, 0);
  return `${left} of ${runsPerDay} runs left today (UTC)`;
}
