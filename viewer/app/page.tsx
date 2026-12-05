import { listRuns } from "@/lib/runs";

export const dynamic = "force-dynamic";

export default async function HomePage() {
  let runs;
  try {
    runs = await listRuns();
  } catch {
    return (
      <p className="error">
        Could not read Postgres. Set DATABASE_URL and start the database with
        docker compose up -d --wait.
      </p>
    );
  }

  return (
    <>
      <h1>Runs</h1>
      <p className="meta">Latest 100. This page only reads the event log.</p>
      {runs.length === 0 ? (
        <p>No runs yet.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Created</th>
              <th>Status</th>
              <th>Task</th>
              <th>Provider</th>
              <th>Cost USD</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((run) => (
              <tr key={run.id}>
                <td>{run.created_at.toISOString()}</td>
                <td>{run.status}</td>
                <td className="task">
                  <a href={`/runs/${run.id}`} title={run.task}>
                    {run.task}
                  </a>
                </td>
                <td>
                  {run.provider ?? "unknown"} / {run.model ?? "unknown"}
                </td>
                <td>{run.cost_usd}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}
