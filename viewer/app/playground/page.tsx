"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { usage } from "@/lib/playground";

type Config = { auth: "off" | "github" | "invite"; model: string; max_dollars: string; runs_per_day: number };
type Me = { user: string; runs_today: number; runs_per_day: number };
type RunRow = { run_id: string; task: string; status: string; created_at: string };

const API = "/playground/api";

export default function PlaygroundPage() {
  const [config, setConfig] = useState<Config | null>(null);
  const [me, setMe] = useState<Me | null>(null);
  const [runs, setRuns] = useState<RunRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [task, setTask] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    const who = await fetch(`${API}/me`);
    if (!who.ok) {
      setMe(null);
      return;
    }
    setMe((await who.json()) as Me);
    const mine = await fetch(`${API}/runs`);
    if (mine.ok) setRuns(((await mine.json()) as { runs: RunRow[] }).runs);
  }, []);

  useEffect(() => {
    void (async () => {
      const response = await fetch(`${API}/config`);
      if (!response.ok) {
        setError("The playground API is not reachable.");
        return;
      }
      const loaded = (await response.json()) as Config;
      setConfig(loaded);
      if (loaded.auth !== "off") await refresh();
    })();
  }, [refresh]);

  async function signIn(event: FormEvent) {
    event.preventDefault();
    setError(null);
    const response = await fetch(`${API}/login/invite`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ code }),
    });
    if (!response.ok) {
      setError("That invite code was not accepted.");
      return;
    }
    setCode("");
    await refresh();
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    const response = await fetch(`${API}/runs`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ task }),
    });
    setBusy(false);
    const body = (await response.json()) as { run_id?: string; error?: string };
    if (!response.ok || !body.run_id) {
      setError(body.error ?? "The run could not be started.");
      return;
    }
    window.location.href = `/playground/runs/${body.run_id}`;
  }

  async function signOut() {
    await fetch(`${API}/logout`, { method: "POST" });
    setMe(null);
    setRuns([]);
  }

  if (error && !config) return <p className="error">{error}</p>;
  if (!config) return <p className="meta">Loading…</p>;
  if (config.auth === "off") {
    return (
      <>
        <h1>Playground</h1>
        <p>The playground is not open on this deployment.</p>
      </>
    );
  }

  return (
    <>
      <h1>Playground</h1>
      <p className="meta">
        Each run uses <code>{config.model}</code> in a sandbox with no network access, capped at{" "}
        {config.max_dollars} USD. {config.runs_per_day} runs per user per day.
      </p>
      {error && <p className="error">{error}</p>}
      {!me ? (
        config.auth === "github" ? (
          <p>
            <a href={`${API}/login/github`}>Sign in with GitHub</a>
          </p>
        ) : (
          <form onSubmit={(event) => void signIn(event)}>
            <label>
              Invite code{" "}
              <input value={code} onChange={(event) => setCode(event.target.value)} autoComplete="off" />
            </label>{" "}
            <button type="submit">Sign in</button>
          </form>
        )
      ) : (
        <>
          <p className="meta">
            Signed in as {me.user}. {usage(me.runs_today, me.runs_per_day)}.{" "}
            <button type="button" onClick={() => void signOut()}>
              Sign out
            </button>
          </p>
          <form onSubmit={(event) => void submit(event)}>
            <textarea
              value={task}
              onChange={(event) => setTask(event.target.value)}
              rows={4}
              maxLength={4000}
              placeholder="Describe a small task, for example: write fizzbuzz.py and run it"
              style={{ width: "100%" }}
            />
            <p>
              <button type="submit" disabled={busy || task.trim() === ""}>
                {busy ? "Starting…" : "Run"}
              </button>
            </p>
          </form>
          {runs.length > 0 && (
            <table>
              <thead>
                <tr>
                  <th>Created</th>
                  <th>Status</th>
                  <th>Task</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((run) => (
                  <tr key={run.run_id}>
                    <td>{run.created_at}</td>
                    <td>{run.status}</td>
                    <td className="task">
                      <a href={`/playground/runs/${run.run_id}`}>{run.task}</a>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}
    </>
  );
}
