import { query } from "./db";

export type RunRow = {
  id: string;
  status: string;
  task: string;
  provider: string | null;
  model: string | null;
  cost_usd: string;
  created_at: Date;
};

export type EventRow = {
  seq: number;
  type: string;
  payload: unknown;
  created_at: Date;
};

const UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isUuid(value: string): boolean {
  return UUID.test(value);
}

export async function listRuns(): Promise<RunRow[]> {
  return query<RunRow>(
    `
    SELECT
      r.id::text AS id,
      r.status,
      r.task,
      r.config->>'provider' AS provider,
      r.config->>'model' AS model,
      to_char(
        COALESCE((
          SELECT SUM((e.payload->'usage'->>'estimated_cost_usd')::numeric)
          FROM events e
          WHERE e.run_id = r.id AND e.type = 'ModelResponded'
        ), 0),
        'FM999990.00000000'
      ) AS cost_usd,
      r.created_at
    FROM runs r
    ORDER BY r.created_at DESC
    LIMIT 100
    `,
  );
}

export async function getRun(id: string): Promise<RunRow | null> {
  const rows = await query<RunRow>(
    `
    SELECT
      r.id::text AS id,
      r.status,
      r.task,
      r.config->>'provider' AS provider,
      r.config->>'model' AS model,
      to_char(
        COALESCE((
          SELECT SUM((e.payload->'usage'->>'estimated_cost_usd')::numeric)
          FROM events e
          WHERE e.run_id = r.id AND e.type = 'ModelResponded'
        ), 0),
        'FM999990.00000000'
      ) AS cost_usd,
      r.created_at
    FROM runs r
    WHERE r.id = $1::uuid
    `,
    [id],
  );
  return rows[0] ?? null;
}

export async function listEvents(id: string): Promise<EventRow[]> {
  return query<EventRow>(
    `
    SELECT seq, type, payload, created_at
    FROM events
    WHERE run_id = $1::uuid
    ORDER BY seq
    `,
    [id],
  );
}
