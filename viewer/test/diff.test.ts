import { describe, expect, it } from "vitest";
import { diffRuns } from "../lib/diff";
import fake from "./fixtures/fake.json";
import fallback from "./fixtures/fallback.json";

describe("run diff", () => {
  it("finds no divergence in identical recorded logs", () => {
    expect(diffRuns(fake, fake)).toMatchObject({
      firstDivergentStep: null,
      delta: { steps: 0, tokens: 0, cost_usd: 0, wall_ms: 0 },
    });
  });

  it("aligns independent recordings and isolates the fallback with retries", () => {
    const diff = diffRuns(fake, fallback);
    expect(diff.firstDivergentStep).toBe(2);
    expect(diff.steps[0].changed).toEqual([]);
    expect(diff.steps[1]).toMatchObject({
      changed: ["model"],
      a: { model: { model: "fake-model", attempts: 1 } },
      b: { model: { model: "fake-fallback", fallback_from: "fake", attempts: 3 } },
    });
    expect(diff.delta).toMatchObject({ steps: 0, tokens: 0, cost_usd: 0 });
    expect(diff.delta.wall_ms).toBe(-diffRuns(fallback, fake).delta.wall_ms);
  });

  it("compares tool arguments and observations, including an unfinished turn", () => {
    const unfinished = fake.slice(0, 3).map((event) => {
      if (event.type !== "ModelResponded") return event;
      const tool = { name: "file", arguments: { path: "other.txt", operation: "write" } };
      return { ...event, payload: { ...event.payload, tool_calls: [tool] } };
    });
    const diff = diffRuns(fake, unfinished);
    expect(diff.firstDivergentStep).toBe(1);
    expect(diff.steps[0].changed).toEqual(["tools", "observations"]);
    expect(diff.steps[0].a?.observations[0].output).toContain("hello.txt");
    expect(diff.steps[1].b).toBeNull();
    expect(diff.delta).toMatchObject({ steps: -1, tokens: -30 });
  });
});
