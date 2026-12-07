import { describe, expect, it } from "vitest";
import { summarize, usage, type PlaygroundEvent } from "../lib/playground";

function event(seq: number, type: string, payload: Record<string, unknown> = {}): PlaygroundEvent {
  return { seq, type, payload, created_at: "2026-12-07T00:00:00Z" };
}

describe("playground trace summary", () => {
  it("reports a running trace as unfinished", () => {
    expect(summarize([event(1, "RunStarted")])).toMatchObject({ finished: false, outcome: "running" });
  });

  it("sums model cost and reads the final answer", () => {
    const summary = summarize([
      event(1, "RunStarted"),
      event(2, "ModelResponded", { usage: { estimated_cost_usd: "0.0010" } }),
      event(3, "ToolCalled"),
      event(4, "ModelResponded", { usage: { estimated_cost_usd: "0.0005" } }),
      event(5, "RunCompleted", { answer: "done" }),
    ]);
    expect(summary).toMatchObject({ finished: true, outcome: "completed", answer: "done", modelCalls: 2, toolCalls: 1 });
    expect(summary.costUsd).toBeCloseTo(0.0015);
  });

  it("names the budget that stopped a run", () => {
    expect(summarize([event(1, "RunStarted"), event(2, "BudgetExceeded", { reason: "daily_spend_cap" })]).outcome).toBe(
      "budget: daily_spend_cap",
    );
  });

  it("counts runs left without going negative", () => {
    expect(usage(2, 5)).toBe("3 of 5 runs left today (UTC)");
    expect(usage(7, 5)).toBe("0 of 5 runs left today (UTC)");
  });
});
