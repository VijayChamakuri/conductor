import Link from "next/link";
import { diffRuns } from "@/lib/diff";
import { getRun, isUuid, listEvents } from "@/lib/runs";

export const dynamic = "force-dynamic";

type Step = ReturnType<typeof diffRuns>["steps"][number]["a"];
const labels = { model: "Model output", tools: "Tool calls", observations: "Observations" };

function summary(output: string) {
  const chars = Array.from(output);
  return chars.length > 240 ? `${chars.slice(0, 240).join("")}…` : output;
}

function StepColumn({ step }: { step: Step }) {
  if (!step) return <p className="meta">No recorded step</p>;
  return (
    <div>
      {step.model && (
        <>
          <h3>Model output</h3>
          <p className="meta">
            {step.model.provider ?? "unknown"} / {step.model.model ?? "unknown"} ·{" "}
            {step.model.attempts} attempts
            {step.model.cached && " · cache hit"}
            {step.model.repaired && " · repaired"}
            {step.model.fallback_from && ` · fallback from ${step.model.fallback_from}`}
          </p>
          {step.model.content && <pre>{step.model.content}</pre>}
        </>
      )}
      {step.tools.length > 0 && (
        <>
          <h3>Tool calls</h3>
          <pre>{JSON.stringify(step.tools, null, 2)}</pre>
        </>
      )}
      {step.observations.length > 0 && (
        <>
          <h3>Observations</h3>
          {step.observations.map((item) => (
            <pre key={item.index}>
              {item.is_error ? "Error" : "OK"} · {summary(item.output)}
            </pre>
          ))}
        </>
      )}
    </div>
  );
}

export default async function DiffPage({
  searchParams,
}: {
  searchParams: Promise<{ a?: string | string[]; b?: string | string[] }>;
}) {
  const { a, b } = await searchParams;
  const validA = typeof a === "string" && isUuid(a);
  const validB = typeof b === "string" && isUuid(b);
  const [runA, runB, eventsA, eventsB] = validA && validB
    ? await Promise.all([getRun(a), getRun(b), listEvents(a), listEvents(b)])
    : [null, null, [], []] as const;
  const result = runA && runB ? diffRuns(eventsA, eventsB) : null;
  return (
    <>
      <h1>Compare runs</h1>
      <form action="/diff" className="compare-form">
        <label>Run A <input name="a" defaultValue={typeof a === "string" ? a : ""} required /></label>
        <label>Run B <input name="b" defaultValue={typeof b === "string" ? b : ""} required /></label>
        <button type="submit">Compare</button>
      </form>
      {!result && (b || !validA) && (
        <p className="meta">
          {validA && validB ? "One or both runs could not be found." : "Enter two run UUIDs."}
        </p>
      )}
      {result && runA && runB && (
        <>
          <h2>Totals delta (B − A)</h2>
          <p>
            {result.delta.steps} steps · {result.delta.tokens} tokens ·{" "}
            {result.delta.cost_usd.toFixed(8)} USD · {result.delta.wall_ms} ms wall time
          </p>
          {result.firstDivergentStep === null
            ? <p>No divergent step.</p>
            : <a href={`#step-${result.firstDivergentStep}`}>
                Jump to first divergence (step {result.firstDivergentStep})
              </a>}
          <div className="diff-columns diff-runs">
            {[runA, runB].map((run, index) => (
              <div key={index}>
                <Link href={`/runs/${run.id}`}>Run {index === 0 ? "A" : "B"}</Link>
                <p className="meta">{run.id} · {run.status}</p>
                <p>{run.task}</p>
              </div>
            ))}
          </div>
          {result.steps.map((row) => (
            <section key={row.step} id={`step-${row.step}`} className="diff-step">
              <h2>Step {row.step}</h2>
              {row.changed.length > 0 && (
                <p className="diff-changed">Changed · {row.changed.map((field) => labels[field]).join(", ")}</p>
              )}
              <div className="diff-columns">
                <StepColumn step={row.a} />
                <StepColumn step={row.b} />
              </div>
            </section>
          ))}
        </>
      )}
    </>
  );
}
