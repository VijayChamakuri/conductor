# ADR 0003: Idempotency keys

## Status

Accepted.

## Context

"Retry the run" and "do not do the work twice" pull in opposite directions.
A model call that was answered must not be paid for again. A tool whose
result was recorded must not run again. A tool that was in the middle of
running when the process died has no recorded result, and the shell command
may already have happened.

Exactly-once side effects against an arbitrary shell are not something this
process can promise. The shell does not participate in our transaction. We
can promise a smaller thing, and we should say it plainly.

## Decision

Every tool application has an idempotency key:

```text
sha256(canonical JSON of {version, run_id, step, index, tool name, arguments})
```

Canonical JSON sorts keys and drops insignificant whitespace, so a retry
hashes to the same key.

- The key is stored on the `Observation` event. A unique index on
  `(run_id, idempotency_key)` makes a second insert fail. The loop treats
  that conflict as "the result is already in the log" and moves on.
- Before executing, the loop looks the key up. If an observation exists, the
  tool is not called.
- `ToolCalled` and `Observation` are written in one transaction, after the
  tool returns. A crash before that commit leaves no observation. Resume
  runs that one tool again. That is at-least-once for the open step.
- Steps whose observation committed are not run again. That is the guarantee
  the crash test locks in.
- A session-level advisory lock on the run keeps two `resume` processes from
  both deciding the next step. The lock lives on a connection. When the
  process dies the connection dies and Postgres releases the lock, so a
  corpse cannot hold the run forever.
- The step index is part of the key. Two intentional `echo hello` steps are
  two applications. The run id is part of the key so two runs never share
  an observation.

Model calls use a different mechanism. The response cache is committed
before the loop returns from the provider, and the `ModelResponded` event
stores the response. See ADR 0004. A crash between the HTTP response and
the event append is a cache hit on resume, not a second bill.

## Consequences

- Completed work survives `kill -9` and a second `conductor resume`.
- The open tool can run twice. Tools that must not (a POST that charges a
  card, a migration) are unsafe on Day 1. Day 2's sandbox does not by
  itself fix that; the tool still has to be idempotent or the observation
  has to be recorded before the side effect, which we cannot do for a
  shell we do not control.
- Anyone changing the key formula must bump the version field inside the
  hashed document. Old rows keep their old keys.

## Amendment (2026-12-05)

`ModelRequested` and `ModelResponded` are one transaction. `ToolCalled` and `Observation` are one transaction. A crash cannot leave the first of a pair without the second. The boundaries that exist are between those transactions:

- `model`: the provider has returned and the cache row is committed, but the model events are not. Resume reads the cache and does not pay again.
- `model-responded`: both model events are committed and the tool has not run. Resume runs the tool once.
- `tool`: the tool has already run and the observation is not committed. Resume runs that tool again. This is at-least-once for the open step. The idempotency key stops a second observation from being inserted if the first one did commit.
- `observation`: the observation is committed. Resume does not run that tool again.

`conductor replay` re-folds the log and checks the fold against a straight walk. It does not call a model or a tool. A completed run must have one observation per tool call, and observation keys must be unique. That is the bound on at-least-once: the side effect may have happened twice, the log records it once.
