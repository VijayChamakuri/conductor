import { describe, expect, it } from "vitest";

import { newJob, transition, type Job, type JobEvent } from "../src/machine.js";

function step(job: Job, event: JobEvent): Job {
  const result = transition(job, event);
  if (!result.ok) {
    throw new Error(result.reason);
  }
  return result.job;
}

const claim = (owner: string, now = 0): JobEvent => ({ type: "claim", owner, now, leaseMs: 1000 });

describe("job state machine", () => {
  it("claims a queued job and counts the attempt", () => {
    const job = step(newJob(3), claim("w1", 10));
    expect(job).toMatchObject({ state: "running", attempts: 1, leaseOwner: "w1", leaseExpiresAt: 1010 });
  });

  it("requeues an expired lease while attempts remain, then fails", () => {
    let job = newJob(2);
    job = step(job, claim("w1", 0));
    job = step(job, { type: "lease_expired", now: 5000 });
    expect(job.state).toBe("queued");
    expect(job.lastError).toContain("w1");
    job = step(job, claim("w2", 6000));
    job = step(job, { type: "lease_expired", now: 9000 });
    expect(job).toMatchObject({ state: "failed", attempts: 2, leaseOwner: null });
  });

  it("does not expire a lease early", () => {
    const job = step(newJob(), claim("w1", 0));
    expect(transition(job, { type: "lease_expired", now: 999 }).ok).toBe(false);
  });

  it("only the lease owner can finish or renew", () => {
    const job = step(newJob(), claim("w1"));
    expect(transition(job, { type: "succeed", owner: "w2" }).ok).toBe(false);
    expect(transition(job, { type: "heartbeat", owner: "w2", now: 1, leaseMs: 10 }).ok).toBe(false);
    expect(step(job, { type: "succeed", owner: "w1" }).state).toBe("succeeded");
  });

  it("release refunds the attempt so a drained job can always be claimed again", () => {
    let job = newJob(1);
    job = step(job, claim("w1"));
    job = step(job, { type: "release", owner: "w1" });
    expect(job).toMatchObject({ state: "queued", attempts: 0 });
    expect(transition(job, claim("w2")).ok).toBe(true);
  });

  it("cancel ends a queued or running job and nothing follows", () => {
    const canceled = step(step(newJob(), claim("w1")), { type: "cancel", reason: "stop" });
    expect(canceled).toMatchObject({ state: "canceled", leaseOwner: null });
    expect(transition(canceled, claim("w2")).ok).toBe(false);
    expect(transition(canceled, { type: "cancel", reason: "again" }).ok).toBe(false);
  });
});
