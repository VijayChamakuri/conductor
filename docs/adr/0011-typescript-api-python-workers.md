# ADR 0011: TypeScript API and orchestrator, Python workers, Postgres as the queue

## Status

Accepted. Supersedes [ADR 0002](0002-python-first.md). Extended by [ADR 0018](0018-single-node-ec2-deploy.md) (API token auth).

## Context

ADR 0002 kept the whole runtime in one Python process: `conductor run` created the run, drove the loop, and printed the log. That was right for the milestone that had to make the event log correct. It leaves three gaps the blueprint in `AGENTS.md` needs closed:

- Nothing owns a run between processes. If the process that started a run dies, the run waits until a human types `conductor resume`.
- Eval batches, a GitHub App, and a playground all need to submit work over HTTP and read it back. A CLI cannot be that interface.
- The worker pool has to scale apart from whatever accepts requests. Agent steps, evals, and RL are Python work (provider SDKs, the sandbox, the trainer). Accepting requests, validating them, and keeping job state are not.

The event log itself is not in question. It stays the source of truth (ADR 0001), and resume stays "fold the log and continue" (ADR 0003).

## Decision

**A TypeScript service in `api/` owns the run state machine.** Node 22, TypeScript strict, Fastify, `pg`, and zod. `POST /runs` validates a task spec and, in one transaction, inserts the `runs` row, its `RunStarted` event, and a queued `run_jobs` row. `GET /runs`, `GET /runs/:id`, `POST /runs/:id/cancel`, `POST /runs/:id/resume`, and `GET /healthz` complete the surface. The same process runs the orchestrator: every `CONDUCTOR_ORCHESTRATOR_INTERVAL_MS` (default 2000) it finds running jobs whose lease expired, and either requeues them or fails them at `max_attempts`, recording `last_error`. The decision is a pure function, `transition(job, event)` in `api/src/machine.ts`, kept apart from I/O so fast-check can test it.

**Python workers execute.** `conductor worker --id WORKER_ID --concurrency N` claims a job with a single `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1)` that also sets `lease_owner`, `lease_expires_at`, and `attempts + 1`. It drives the run with the existing loop, under the existing per-run advisory lock, renewing the lease every third of its length. Every write after the claim is guarded by `state = 'running' AND lease_owner = $me`, so a worker that lost its job changes nothing. SIGTERM stops the run at its next step boundary and releases the job (the attempt is refunded, because a clean shutdown is not a failure). Evals and RL will be job kinds on the same workers.

**Postgres is both the event log and the queue.** Migration `003_run_jobs.sql` adds `run_jobs` (id, run_id, kind, state, attempts, max_attempts, lease_owner, lease_expires_at, last_error, timestamps). CHECK constraints hold the state machine's invariants in the database as well: `attempts <= max_attempts`, and a lease exists exactly while `state = 'running'`. A partial unique index allows at most one queued or running job per run.

**A killed worker loses nothing.** Its lease runs out, the orchestrator requeues the job, and another worker folds the log and continues. Committed observations are found by idempotency key and are not run again; a model response that reached the cache is not paid for again. The one tool that was mid-flight can run twice, which is the same at-least-once window ADR 0003 already documents. `conductor chaos --mode worker` SIGKILLs a real worker process at each commit boundary and checks the result.

**Cancel is an event.** `POST /runs/:id/cancel` appends `RunFailed` (`"canceled via API"`) under the same row lock the Python store takes for an append, and marks the live job `canceled`. The store now refuses an append to a run that is not `running` (`RunClosed`). A worker inside a tool finds the run closed at its next append, folds the log, and stops. No event type was added.

**The CLI goes through the API.** `run`, `resume`, `show`, and `cancel` call `CONDUCTOR_API_URL` (default `http://127.0.0.1:8787`). `run` and `resume` wait for the run to stop unless `--wait 0`. `--direct` drives the loop in-process against Postgres, as before; tests, the eval runner, process-mode chaos, and the demo use it. `conductor eval run` is unchanged and still drives runs in-process, so the default eval gate is the same command with the same baseline.

**Contracts live in `schemas/`.** Tool argument schemas and the system prompt are generated from Python (`python -m conductor.contracts`). API request and response shapes are generated from zod (`cd api && npm run schemas`). `schemas/run_started.json` and `schemas/run_config.json` are written by hand, because both languages write a `RunStarted`. Tests in each language validate their own output against these files and fail when a file drifts from the code that owns it.

**Migrations stay in `src/conductor/migrations/`.** Both the Python runner and the API apply them, recording versions in `schema_migrations` under the same transaction advisory lock, so whichever starts first applies them and the other waits.

**`eval_jobs` stays separate for now.** A `run_jobs` row points at a run that already exists. An `eval_jobs` row is a task and an attempt whose run does not exist until a worker starts it, and it has no lease. Folding it in now would mean either a nullable `run_id` or creating eval runs before anyone claims them. Nothing enqueues `eval_jobs` yet, and the eval gate must not change in this milestone. When the eval runner moves onto the API, each attempt becomes a run created by `POST /runs` with `kind = 'eval'`, the column this migration already allows, and `eval_jobs` is dropped in that change.

## Alternatives considered

**Stay Python-only (an HTTP layer on the current package).** Least new code, and one language. Rejected because the blueprint puts request handling and job state in TypeScript next to the viewer, and because one process that both serves requests and runs agent steps couples API latency to tool and model latency. Keeping the state machine in TypeScript also makes the boundary explicit: the API never imports agent code, and the worker never decides a job's fate except through its guarded updates.

**Redis with Celery (or RQ).** A mature queue with retries. Rejected because it adds a second stateful service, and its job state would live outside the transaction that writes the run and its first event. A crash between "run created" and "job enqueued" would need a reconciler. Here they commit together. `FOR UPDATE SKIP LOCKED` gives concurrent claims without double delivery at the volumes this project runs.

**Temporal.** Durable workflows, retries, and timers built in. Rejected for now: it would be a second source of truth for what a run did, beside the event log the whole design rests on, and it is a heavy service to run on a laptop and in CI. Its durability guarantees are what the event log plus leases already provide for this workload. If workflows grow branching and long timers, this is the alternative to revisit.

## Consequences

- Two languages in the repository, each with its own lint, typecheck, and test job in CI. The contract files and tests are what keeps them honest.
- Running a task needs Postgres, the API, and at least one worker. `docker compose --profile api up -d --wait` starts the API; `docker compose up -d` alone still starts only Postgres. `--direct` keeps the single-process path for tests and the demo.
- A run is no longer owned by the terminal that started it. Closing the terminal does not stop the run.
- Locally the API has no authentication and binds to `127.0.0.1`. [ADR 0018](0018-single-node-ec2-deploy.md) added bearer-token auth (`CONDUCTOR_API_TOKEN`) for the deployed node.
- `RunStarted` is written in two places. `schemas/run_started.json` is the contract, and both writers are tested against it.
