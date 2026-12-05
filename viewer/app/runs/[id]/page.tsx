import Link from "next/link";
import { notFound } from "next/navigation";
import { getRun, isUuid, listEvents } from "@/lib/runs";

export const dynamic = "force-dynamic";

export default async function RunPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  if (!isUuid(id)) {
    notFound();
  }

  let run;
  let events;
  try {
    run = await getRun(id);
    events = run ? await listEvents(id) : [];
  } catch {
    return (
      <p className="error">
        Could not read Postgres. Set DATABASE_URL and start the database with
        docker compose up -d --wait.
      </p>
    );
  }

  if (!run) {
    notFound();
  }

  return (
    <>
      <h1>Run</h1>
      <p className="meta">
        {run.id}
        <br />
        {run.status} · {run.provider ?? "unknown"} / {run.model ?? "unknown"} ·{" "}
        {run.cost_usd} USD · {run.created_at.toISOString()}
      </p>
      <p>{run.task}</p>
      <Link href={`/diff?a=${run.id}`}>Compare with…</Link>
      {events.map((event) => (
        <section key={event.seq}>
          <h2>
            {event.seq}. {event.type}
          </h2>
          <pre>{JSON.stringify(event.payload, null, 2)}</pre>
        </section>
      ))}
    </>
  );
}
