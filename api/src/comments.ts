/**
 * One issue comment per accepted GitHub delivery (ADR 0018). The
 * orchestrator calls `postFinishedComments` on every sweep. For each
 * delivery whose triage run has finished, the comment is rendered from the
 * run's structured report and either stored (dry run, the default) or
 * posted. `posting` is committed before the GitHub call, so a crash between
 * the call and the update leaves the row in `posting`: at most one comment.
 */

import { transaction, type Pool } from "./db.js";
import type { GithubClient } from "./githubClient.js";

const COMMENT_LIMIT = 60_000;
const BATCH = 20;

export interface TriageReport {
  summary: string;
  repro_attempted: boolean;
  reproduced: boolean;
  repro_command: string;
  details: string;
}

function asReport(answer: unknown): TriageReport | null {
  if (typeof answer !== "string") {
    return null;
  }
  try {
    const parsed = JSON.parse(answer) as Partial<TriageReport>;
    if (
      typeof parsed.summary === "string" &&
      typeof parsed.repro_attempted === "boolean" &&
      typeof parsed.reproduced === "boolean" &&
      typeof parsed.repro_command === "string" &&
      typeof parsed.details === "string"
    ) {
      return parsed as TriageReport;
    }
  } catch {
    // Not JSON: rendered as an unfinished triage below.
  }
  return null;
}

/** The model's text cannot @-mention anyone or close the details block. */
export function neutralize(text: string): string {
  return text.replace(/@(?=[A-Za-z0-9-])/g, "@​").replace(/<\/?details>/gi, "");
}

function fence(text: string): string {
  return text.replace(/`/g, "'");
}

export function renderComment(
  runId: string,
  status: string,
  answer: unknown,
  failure: string | null,
): string {
  const report = status === "completed" ? asReport(answer) : null;
  const footer =
    `\n\n---\nAutomated triage by Conductor with a read-only checkout in a sandbox. ` +
    `Run \`${runId}\`.`;
  if (report === null) {
    const why = failure ?? (status === "completed" ? "the report was not valid" : status);
    return `**Conductor triage could not finish** (${neutralize(fence(why))}).${footer}`;
  }
  const repro = !report.repro_attempted
    ? "not attempted"
    : report.reproduced
      ? "attempted, reproduced"
      : "attempted, not reproduced";
  const lines = [
    "**Conductor triage**",
    "",
    neutralize(report.summary),
    "",
    `**Reproduction:** ${repro}`,
  ];
  if (report.repro_command.trim() !== "") {
    lines.push("", "```", fence(neutralize(report.repro_command)), "```");
  }
  if (report.details.trim() !== "") {
    lines.push("", "<details><summary>Details</summary>", "", neutralize(report.details), "", "</details>");
  }
  return `${lines.join("\n")}${footer}`.slice(0, COMMENT_LIMIT);
}

function text(value: unknown, fallback: string): string {
  return typeof value === "string" ? value : fallback;
}

interface PendingRow {
  delivery_id: string;
  repo: string;
  issue_number: number;
  installation_id: string;
  run_id: string;
  status: string;
}

export interface CommentResult {
  deliveryId: string;
  state: "dry_run" | "posted" | "failed";
}

export async function postFinishedComments(
  pool: Pool,
  client: GithubClient,
  dryRun: boolean,
): Promise<CommentResult[]> {
  const claimed = await transaction(pool, async (db) => {
    const pending = await db.query<PendingRow>(
      `SELECT d.delivery_id, d.repo, d.issue_number, d.installation_id, d.run_id, r.status
       FROM github_deliveries d JOIN runs r ON r.id = d.run_id
       WHERE d.comment_state = 'pending' AND r.status <> 'running'
       ORDER BY d.received_at
       LIMIT ${String(BATCH)}
       FOR UPDATE OF d SKIP LOCKED`,
    );
    const rendered: (PendingRow & { body: string })[] = [];
    for (const row of pending.rows) {
      const last = await db.query<{ type: string; payload: Record<string, unknown> }>(
        `SELECT type, payload FROM events WHERE run_id = $1 ORDER BY seq DESC LIMIT 1`,
        [row.run_id],
      );
      const terminal = last.rows[0];
      const failure =
        terminal?.type === "RunFailed"
          ? text(terminal.payload.error_type, "failed")
          : terminal?.type === "BudgetExceeded"
            ? `budget: ${text(terminal.payload.reason, "")}`
            : null;
      const body = renderComment(row.run_id, row.status, terminal?.payload.answer, failure);
      await db.query(
        `UPDATE github_deliveries SET comment_state = $2, comment_body = $3,
           commented_at = CASE WHEN $2 = 'dry_run' THEN now() ELSE NULL END
         WHERE delivery_id = $1`,
        [row.delivery_id, dryRun ? "dry_run" : "posting", body],
      );
      rendered.push({ ...row, body });
    }
    return rendered;
  });

  const results: CommentResult[] = [];
  for (const row of claimed) {
    if (dryRun) {
      results.push({ deliveryId: row.delivery_id, state: "dry_run" });
      continue;
    }
    try {
      const url = await client.postComment(
        Number(row.installation_id),
        row.repo,
        row.issue_number,
        row.body,
      );
      await pool.query(
        `UPDATE github_deliveries SET comment_state = 'posted', comment_url = $2, commented_at = now()
         WHERE delivery_id = $1`,
        [row.delivery_id, url],
      );
      results.push({ deliveryId: row.delivery_id, state: "posted" });
    } catch (err) {
      await pool.query(
        `UPDATE github_deliveries SET comment_state = 'failed', comment_error = $2 WHERE delivery_id = $1`,
        [row.delivery_id, err instanceof Error ? err.message : String(err)],
      );
      results.push({ deliveryId: row.delivery_id, state: "failed" });
    }
  }
  return results;
}
