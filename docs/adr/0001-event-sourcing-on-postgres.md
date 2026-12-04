# ADR 0001: Event sourcing on Postgres

## Status

Accepted

## Context

An agent run is a sequence of paid model calls and side effects. The process
that is driving the run will be killed: a laptop sleeps, a request times out,
someone hits Ctrl-C. When it starts again it has to know which steps already
happened, because repeating a model call spends money and repeating a tool
call can do the work twice.

A workflow engine (Temporal, Inngest, a queue plus a worker) already solves
"resume after a crash". It also adds a server, its own storage, and its own
vocabulary for a project that does not have those yet. The thing we actually
need to keep is a log: what the model said, what we ran, what came back.

## Decision

A run is an append-only `events` table in Postgres.

- Rows are inserted. Triggers reject `UPDATE`, `DELETE`, and `TRUNCATE`.
- `(run_id, seq)` is unique. `seq` increases by one for each event in that
  run. The allocator takes a row lock on the run, reads `max(seq)`, and
  inserts the next value. The unique constraint is what makes a race fail
  instead of silently forking the log.
- The agent loop does not remember the conversation in process memory. Every
  iteration loads the log and folds it into a `RunState`. A new process does
  the same fold and continues.
- `runs` is a header (id, task, workspace, a config snapshot without secrets).
  Its status column is updated when a terminal event is written so a future
  list view does not have to fold every log. `show` still prints the fold.
  If the header and the log ever disagree, the log wins.

Model responses are stored whole, including provider-specific blocks such as
Anthropic thinking signatures. Replay mode is not built yet. The log is
already shaped so a later mode can answer "what did the model say?" from the
table instead of calling the model again. `conductor/replay.py` reads those
payloads back into the same `ModelResponse` the loop uses.

## Consequences

- Resume is a query, not a special recovery protocol. `conductor resume`
  folds the log and enters the same loop `run` uses.
- We operate Postgres, which we were going to operate anyway (the response
  cache lives there, and embeddings will too). We do not operate a workflow
  engine.
- The fold has to stay pure. A fold that reads the clock or the database
  would make a replay disagree with the process that crashed. Time and money
  are written into the events when they happen; the fold only adds them up.
- Readers must not update events to "fix" a bad step. A correction is a new
  event, or a new run.
