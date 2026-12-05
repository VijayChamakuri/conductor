/**
 * Property tests for the job state machine: random event sequences from a
 * queued job, checking every accepted step against the invariants the
 * run_jobs CHECK constraints also enforce.
 */

import fc from "fast-check";
import { describe, expect, it } from "vitest";

import {
  JOB_STATES,
  isTerminal,
  newJob,
  transition,
  type Job,
  type JobEvent,
  type JobState,
} from "../src/machine.js";

const LEGAL: ReadonlySet<string> = new Set([
  "queued->running",
  "queued->canceled",
  "running->running",
  "running->queued",
  "running->succeeded",
  "running->failed",
  "running->canceled",
]);

const owner = fc.constantFrom("w1", "w2", "w3");
const now = fc.integer({ min: 0, max: 100_000 });
const leaseMs = fc.integer({ min: -5, max: 5_000 });

const event: fc.Arbitrary<JobEvent> = fc.oneof(
  fc.record({ type: fc.constant("claim" as const), owner, now, leaseMs }),
  fc.record({ type: fc.constant("heartbeat" as const), owner, now, leaseMs }),
  fc.record({ type: fc.constant("succeed" as const), owner }),
  fc.record({ type: fc.constant("fail" as const), owner, error: fc.string() }),
  fc.record({ type: fc.constant("error" as const), owner, error: fc.string() }),
  fc.record({ type: fc.constant("release" as const), owner }),
  fc.record({ type: fc.constant("lease_expired" as const), now }),
  fc.record({ type: fc.constant("cancel" as const), reason: fc.string() }),
);

function checkInvariants(job: Job): void {
  expect(JOB_STATES).toContain(job.state);
  expect(job.attempts).toBeGreaterThanOrEqual(0);
  expect(job.attempts).toBeLessThanOrEqual(job.maxAttempts);
  const leased = job.leaseOwner !== null && job.leaseExpiresAt !== null;
  expect(leased).toBe(job.state === "running");
  if (job.state !== "running") {
    expect(job.leaseOwner).toBeNull();
    expect(job.leaseExpiresAt).toBeNull();
  }
}

describe("job state machine properties", () => {
  it("accepts only legal edges, keeps terminal states terminal, and never exceeds max attempts", () => {
    fc.assert(
      fc.property(fc.integer({ min: 1, max: 5 }), fc.array(event, { maxLength: 60 }), (max, events) => {
        let job = newJob(max);
        checkInvariants(job);
        for (const next of events) {
          const result = transition(job, next);
          if (isTerminal(job.state)) {
            expect(result.ok).toBe(false);
            continue;
          }
          if (!result.ok) {
            continue;
          }
          const from: JobState = job.state;
          const to: JobState = result.job.state;
          expect(LEGAL.has(`${from}->${to}`)).toBe(true);
          if (next.type === "claim") {
            expect(job.attempts).toBeLessThan(job.maxAttempts);
            expect(result.job.attempts).toBe(job.attempts + 1);
          } else if (next.type === "release") {
            expect(result.job.attempts).toBe(job.attempts - 1);
          } else {
            expect(result.job.attempts).toBe(job.attempts);
          }
          expect(result.job.maxAttempts).toBe(job.maxAttempts);
          job = result.job;
          checkInvariants(job);
        }
      }),
      { numRuns: 2000 },
    );
  });

  it("a job whose leases keep expiring fails after exactly max_attempts claims", () => {
    fc.assert(
      fc.property(fc.integer({ min: 1, max: 10 }), (max) => {
        let job = newJob(max);
        let claims = 0;
        while (!isTerminal(job.state)) {
          const claimed = transition(job, { type: "claim", owner: "w", now: claims * 10, leaseMs: 1 });
          expect(claimed.ok).toBe(true);
          if (!claimed.ok) {
            return;
          }
          claims += 1;
          const expired = transition(claimed.job, { type: "lease_expired", now: claims * 10 + 5 });
          expect(expired.ok).toBe(true);
          if (!expired.ok) {
            return;
          }
          job = expired.job;
        }
        expect(job.state).toBe("failed");
        expect(claims).toBe(max);
      }),
    );
  });

  it("no event moves a terminal job", () => {
    fc.assert(
      fc.property(fc.constantFrom<JobState>("succeeded", "failed", "canceled"), event, (state, next) => {
        const job: Job = { ...newJob(3), state, attempts: 1 };
        expect(transition(job, next).ok).toBe(false);
      }),
    );
  });
});
