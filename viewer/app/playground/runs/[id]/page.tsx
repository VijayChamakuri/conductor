"use client";

import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { summarize, type PlaygroundEvent } from "@/lib/playground";

type Detail = { run: { run_id: string; task: string; status: string }; events: PlaygroundEvent[] };

export default function PlaygroundRunPage() {
  const params = useParams<{ id: string }>();
  const [detail, setDetail] = useState<Detail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      const response = await fetch(`/playground/api/runs/${params.id}`);
      if (!response.ok) {
        setError(response.status === 401 ? "Sign in on the playground page first." : "No such run.");
        return;
      }
      const loaded = (await response.json()) as Detail;
      if (stopped) return;
      setDetail(loaded);
      if (!summarize(loaded.events).finished) timer = setTimeout(() => void poll(), 2000);
    };
    void poll();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [params.id]);

  if (error) return <p className="error">{error}</p>;
  if (!detail) return <p className="meta">Loading…</p>;
  const summary = summarize(detail.events);

  return (
    <>
      <p>
        <a href="/playground">Back to the playground</a>
      </p>
      <h1>Run</h1>
      <p className="meta">
        {detail.run.run_id}
        <br />
        {summary.outcome} · {summary.modelCalls} model calls · {summary.toolCalls} tool calls ·{" "}
        {summary.costUsd.toFixed(6)} USD
      </p>
      <p>{detail.run.task}</p>
      {summary.answer !== null && (
        <section>
          <h2>Answer</h2>
          <pre>{summary.answer}</pre>
        </section>
      )}
      <h2>Trace</h2>
      {detail.events.map((event) => (
        <section key={event.seq}>
          <h3>
            {event.seq}. {event.type}
          </h3>
          <pre>{JSON.stringify(event.payload, null, 2)}</pre>
        </section>
      ))}
    </>
  );
}
