/** Align committed work by model turn and tool index. Run-specific IDs and time
 * are excluded from step equality. Usage and elapsed time are compared separately. */
type Payload = Record<string, unknown>;

export type DiffEvent = {
  type: string;
  payload: unknown;
  created_at: string | Date | null;
};

type Model = {
  content: string;
  provider: string | null;
  model: string | null;
  fallback_from: string | null;
  cached: boolean;
  attempts: number;
  repaired: boolean;
};

type Tool = { name: string; arguments: unknown };
type Observation = { index: number; is_error: boolean; output: string };
type Step = { model: Model | null; tools: Tool[]; observations: Observation[] };
type Totals = { steps: number; tokens: number; cost_usd: number; wall_ms: number };

const fields = ["model", "tools", "observations"] as const;

function tool(payload: Payload): Tool {
  return { name: String(payload.name ?? ""), arguments: payload.arguments ?? {} };
}

function summarize(events: readonly DiffEvent[]) {
  const steps = new Map<number, Step>();
  const totals: Totals = { steps: 0, tokens: 0, cost_usd: 0, wall_ms: 0 };
  for (const event of events) {
    if (!["ModelResponded", "ToolCalled", "Observation"].includes(event.type)) continue;
    const payload = event.payload as Payload;
    const number = Number(payload.step ?? 0);
    const step = steps.get(number) ?? { model: null, tools: [], observations: [] };
    steps.set(number, step);
    switch (event.type) {
      case "ModelResponded": {
        const cached = Boolean(payload.cached);
        step.model = {
          content: String(payload.content ?? ""),
          provider: (payload.provider as string | undefined) ?? null,
          model: (payload.model as string | undefined) ?? null,
          fallback_from: (payload.fallback_from as string | undefined) ?? null,
          cached,
          attempts: Number(payload.attempts ?? (cached ? 0 : 1)),
          repaired: Boolean(payload.repaired),
        };
        step.tools = ((payload.tool_calls ?? []) as Payload[]).map(tool);
        const usage = (payload.usage ?? {}) as Payload;
        totals.steps += 1;
        totals.tokens += Number(usage.input_tokens ?? 0) + Number(usage.output_tokens ?? 0);
        totals.cost_usd += Number(usage.estimated_cost_usd ?? 0);
        break;
      }
      case "ToolCalled":
        step.tools[Number(payload.index ?? 0)] = tool(payload);
        break;
      case "Observation": {
        const index = Number(payload.index ?? 0);
        step.tools[index] ??= tool(payload);
        step.observations.push({
          index,
          is_error: Boolean(payload.is_error),
          output: String(payload.output ?? ""),
        });
        break;
      }
    }
  }
  for (const step of steps.values()) step.observations.sort((a, b) => a.index - b.index);
  const first = events[0]?.created_at;
  const last = events.at(-1)?.created_at;
  if (first && last) totals.wall_ms = Math.max(0, +new Date(last) - +new Date(first));
  return { steps, totals };
}

// Tool arguments are JSON objects. Property insertion order carries no meaning.
function canonical(value: unknown): string {
  return JSON.stringify(value, (_, child: unknown) =>
    child && typeof child === "object" && !Array.isArray(child)
      ? Object.fromEntries(Object.entries(child).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0))
      : child,
  );
}

export function diffRuns(a: readonly DiffEvent[], b: readonly DiffEvent[]) {
  const left = summarize(a);
  const right = summarize(b);
  const numbers = [...new Set([...left.steps.keys(), ...right.steps.keys()])].sort((x, y) => x - y);
  const steps = numbers.map((step) => {
    const a = left.steps.get(step) ?? null;
    const b = right.steps.get(step) ?? null;
    const changed = fields.filter((field) => canonical(a?.[field] ?? null) !== canonical(b?.[field] ?? null));
    return { step, a, b, changed };
  });
  const delta = {
    steps: right.totals.steps - left.totals.steps,
    tokens: right.totals.tokens - left.totals.tokens,
    cost_usd: Number((right.totals.cost_usd - left.totals.cost_usd).toFixed(8)),
    wall_ms: right.totals.wall_ms - left.totals.wall_ms,
  };
  return {
    firstDivergentStep: steps.find((step) => step.changed.length)?.step ?? null,
    steps,
    delta,
  };
}
