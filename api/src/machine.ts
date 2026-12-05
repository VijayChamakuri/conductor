/**
 * The job state machine, with no I/O.
 *
 *   queued --claim--> running --succeed--> succeeded
 *                       |  \--fail-----> failed          (the run ended, not completed)
 *                       |  \--error / lease_expired --> queued while attempts < max, else failed
 *                       |  \--release--> queued          (clean shutdown; attempt refunded)
 *   queued | running --cancel--> canceled
 *
 * succeeded, failed, and canceled are terminal. A claim counts an attempt, and
 * a job is never claimed once attempts reach max_attempts. A lease exists
 * exactly while the job is running.
 *
 * The orchestrator and the API decide with `transition`, then write the
 * result. The Python worker's SQL (src/conductor/runqueue.py) performs its
 * half of the same transitions, each guarded by `state = 'running' AND
 * lease_owner = $owner`. The table's CHECK constraints hold the invariants
 * below too, so a bug in either language fails loudly in Postgres.
 */

export const JOB_STATES = ["queued", "running", "succeeded", "failed", "canceled"] as const;
export type JobState = (typeof JOB_STATES)[number];

export const TERMINAL_STATES: ReadonlySet<JobState> = new Set(["succeeded", "failed", "canceled"]);

export interface Job {
  state: JobState;
  attempts: number;
  maxAttempts: number;
  leaseOwner: string | null;
  /** Milliseconds since the epoch, by the database clock. */
  leaseExpiresAt: number | null;
  lastError: string | null;
}

export type JobEvent =
  | { type: "claim"; owner: string; now: number; leaseMs: number }
  | { type: "heartbeat"; owner: string; now: number; leaseMs: number }
  | { type: "succeed"; owner: string }
  | { type: "fail"; owner: string; error: string }
  | { type: "error"; owner: string; error: string }
  | { type: "release"; owner: string }
  | { type: "lease_expired"; now: number }
  | { type: "cancel"; reason: string };

export type Transition = { ok: true; job: Job } | { ok: false; reason: string };

export function newJob(maxAttempts = 3): Job {
  return {
    state: "queued",
    attempts: 0,
    maxAttempts,
    leaseOwner: null,
    leaseExpiresAt: null,
    lastError: null,
  };
}

export function isTerminal(state: JobState): boolean {
  return TERMINAL_STATES.has(state);
}

const unleased = { leaseOwner: null, leaseExpiresAt: null } as const;

export function transition(job: Job, event: JobEvent): Transition {
  if (isTerminal(job.state)) {
    return reject(`job is ${job.state}`);
  }
  switch (event.type) {
    case "claim":
      if (job.state !== "queued") {
        return reject(`claim needs queued, job is ${job.state}`);
      }
      if (job.attempts >= job.maxAttempts) {
        return reject(`attempts ${job.attempts} reached max ${job.maxAttempts}`);
      }
      if (event.leaseMs <= 0) {
        return reject("lease must be positive");
      }
      return accept({
        ...job,
        state: "running",
        attempts: job.attempts + 1,
        leaseOwner: event.owner,
        leaseExpiresAt: event.now + event.leaseMs,
      });
    case "heartbeat":
      if (!owns(job, event.owner)) {
        return reject(`${event.owner} does not hold the lease`);
      }
      if (event.leaseMs <= 0) {
        return reject("lease must be positive");
      }
      return accept({ ...job, leaseExpiresAt: event.now + event.leaseMs });
    case "succeed":
      if (!owns(job, event.owner)) {
        return reject(`${event.owner} does not hold the lease`);
      }
      return accept({ ...job, ...unleased, state: "succeeded", lastError: null });
    case "fail":
      if (!owns(job, event.owner)) {
        return reject(`${event.owner} does not hold the lease`);
      }
      return accept({ ...job, ...unleased, state: "failed", lastError: event.error });
    case "error":
      if (!owns(job, event.owner)) {
        return reject(`${event.owner} does not hold the lease`);
      }
      return accept(retryOrFail(job, event.error));
    case "release":
      if (!owns(job, event.owner)) {
        return reject(`${event.owner} does not hold the lease`);
      }
      // Not a failure: give the attempt back so a restarted worker cannot
      // strand the job at max attempts while it is still queued.
      return accept({ ...job, ...unleased, state: "queued", attempts: job.attempts - 1 });
    case "lease_expired":
      if (job.state !== "running" || job.leaseExpiresAt === null) {
        return reject(`lease_expired needs a running job, job is ${job.state}`);
      }
      if (job.leaseExpiresAt > event.now) {
        return reject("the lease has not expired");
      }
      return accept(
        retryOrFail(
          job,
          `lease expired (owner ${job.leaseOwner ?? "unknown"}, attempt ${job.attempts}/${job.maxAttempts})`,
        ),
      );
    case "cancel":
      return accept({ ...job, ...unleased, state: "canceled", lastError: event.reason });
  }
}

function owns(job: Job, owner: string): boolean {
  return job.state === "running" && job.leaseOwner === owner;
}

function retryOrFail(job: Job, error: string): Job {
  const state: JobState = job.attempts < job.maxAttempts ? "queued" : "failed";
  return { ...job, ...unleased, state, lastError: error };
}

function accept(job: Job): Transition {
  return { ok: true, job };
}

function reject(reason: string): Transition {
  return { ok: false, reason };
}
