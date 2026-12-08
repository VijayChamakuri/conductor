# AGENTS.md

Guide for coding agents (Claude Code, Codex, Cursor, and others) working in this repository. `CLAUDE.md` imports this file. Read section 7 before you change anything.

## 1. What Conductor is

An open-source runtime that runs LLM agents like production jobs: crash-safe, replayable, sandboxed, traced, scored on benchmarks on every PR, and used to post-train a small open model.

The problem it solves: teams can't tell whether a change made the agent better, why run N failed, or how to resume after a crash without redoing paid work.

## 2. Target architecture (the blueprint; this is the source of truth)

This is where the project is going. Section 4 says what exists today. When the code and this section disagree, the code is the current state and this section is the target.

### Components

- **CLI / GitHub App**: start, resume, and replay runs. Goes through the API.
- **API + Orchestrator**: TypeScript. Owns the run state machine.
- **Postgres event log**: append-only, with pgvector. Also the job queue (`FOR UPDATE SKIP LOCKED`).
- **Python workers**: pull jobs from the queue. Run agent steps, evals, and RL.
- **Model router**: OpenAI, Anthropic, Gemini, and any OpenAI-compatible endpoint (including a self-hosted server). Structured output, retries, budgets, response cache.
- **Sandbox manager**: Docker, then gVisor or Firecracker. CPU, memory, and time limits, a network allowlist, a warm pool. Tools: shell, file edit, HTTP, browser (Playwright), MCP tools.
- **MCP**: client, and an MCP server mode.
- **Hybrid code retrieval**: BM25 plus embeddings, with a recall@k eval.
- **OpenTelemetry**: a span per step with tokens, cost, and latency, sent to Grafana + Tempo + Prometheus.
- **Trace viewer**: Next.js, React, Tailwind. Run-to-run diffs.
- **Eval runner**: pass@k, cost per solved task, flake detection, a bootstrap-CI PR gate.
- **Trajectory store**: Parquet on S3.
- **GRPO trainer**: LoRA on a small open model, held-out eval, and the checkpoint served and routed through the router (vLLM for now).

### Data flow

- CLI to API.
- API to Postgres (events), to the router (prompts), to the sandbox (tool calls), and to OTel.
- OTel to the viewer.
- Eval runner to API (task batches).
- Postgres to Parquet export.
- Trajectories to GRPO.
- New checkpoint to the router.

### Run lifecycle

1. **Submit**: a `RunStarted` event.
2. **Loop**: rebuild state from events, ask the router, append model events.
3. **Act**: run the tool in a fresh sandbox, append an `Observation` event. Every tool call has an idempotency key.
4. **Crash or finish**: any worker resumes from the last event. Replay serves recorded responses.
5. **Score**.
6. **Learn**.

### Architecture decision

The API and orchestrator are TypeScript and the workers are Python, as this blueprint says. [ADR 0011](docs/adr/0011-typescript-api-python-workers.md) records this and supersedes [ADR 0002](docs/adr/0002-python-first.md).

## 3. Quality bar

- Property tests: replaying any event prefix reproduces identical state. A `kill -9` at random steps loses zero completed steps.
- Sandbox tests: egress denied by default. Fork bombs and disk fills contained. Secrets never in prompts or traces.
- Contract tests for every tool schema. Per-run budgets (tokens, dollars, wall time). Idempotent tool calls.
- Evals in CI on every PR with a regression gate. Flake detection by re-running failures.
- A docs site, ADRs, semver releases, and `BENCHMARKS.md` with raw JSON and exact commands.

## 4. Current state

Current capabilities and measured results.

### Done

**Milestone 0, the fast path.** Released as `v0.1.0` (git tag `v0.1.0`; see `CHANGELOG.md` and `docs/release-notes-v0.1.0.md`).

- Python 3.12 event-sourced loop on Postgres 16 + pgvector: `src/conductor/loop.py`, `fold.py`, `store.py`, migrations in `src/conductor/migrations/`. `conductor run`, `conductor resume`, `conductor show`.
- Response cache and per-run caps (dollars, tokens, wall time, steps): `budget.py`, `pricing.py`, `models/`.
- Docker sandbox: `src/conductor/sandbox/`, image in `docker/`. Local executor is the default; `--sandbox docker` opts in.
- 20-task eval in `src/conductor/evaldata/tasks/` with a CI gate (`.github/workflows/eval-gate.yml` compares against `evals/baseline.json`).
- Read-only Next.js trace viewer in `viewer/`: a runs list and one run's events, querying Postgres directly. It is not a TypeScript API.
- `conductor replay` (re-folds the log, no model or tool calls).
- Chaos test: `conductor chaos` and `scripts/chaos.sh`, which SIGKILL fake-provider runs at commit boundaries and resume them.
- MCP client for one stdio server (`--mcp`, `src/conductor/mcp/`).
- Router fallback (`--fallback`), recorded as `fallback_from` on `ModelResponded`.
- Optional OpenTelemetry tracing. Milestone 5 extends it to distributed traces and metrics.
- Postgres connection reuse, with retry of a dead connection and of a dropped first handshake.

**Milestone 1, evals (PR #7).**

- SWE-bench Lite 10-instance subset (`src/conductor/swebench/pinned.json`), `conductor swebench estimate` (a dollar ceiling, no model call), and a local fixture grader. No paid run yet.
- `tau` and `triage` suites (`--suite tau`, `--suite triage`), off by default so the core gate is unchanged.
- `conductor eval compare --significance`: paired bootstrap CI (`src/conductor/eval/bootstrap.py`).
- Flake reruns: `--rerun-failures`.
- Hybrid retrieval (BM25 + local hash embeddings in pgvector, `src/conductor/retrieval/`) with `conductor retrieval eval` for recall@k.
- `eval_jobs` table (`src/conductor/migrations/002_eval_jobs.sql`) with a Python `FOR UPDATE SKIP LOCKED` claim (`src/conductor/eval/jobs.py`). No worker daemon and no TypeScript orchestrator yet.
- Quiet OTLP when the collector is down: one warning per process, then traces are dropped.

**Milestone 2, architecture switch.** [ADR 0011](docs/adr/0011-typescript-api-python-workers.md) supersedes ADR 0002.

- TypeScript API + orchestrator in `api/` (Node 22, Fastify, pg, zod): `POST /runs` writes the run, `RunStarted`, and a queued job in one transaction; `GET /runs`, `GET /runs/:id`, `POST /runs/:id/cancel`, `POST /runs/:id/resume`, `GET /healthz`. The orchestrator requeues expired leases or fails them at `max_attempts`, deciding with the pure state machine in `api/src/machine.ts`.
- `run_jobs` queue (`src/conductor/migrations/003_run_jobs.sql`). `conductor worker --id WORKER_ID --concurrency N` (`src/conductor/worker.py`, `src/conductor/runqueue.py`) claims with `FOR UPDATE SKIP LOCKED`, heartbeats the lease, and releases on SIGTERM.
- The CLI's `run`, `resume`, `show`, and `cancel` call the API (`CONDUCTOR_API_URL`). `--direct` keeps the in-process path for tests, eval internals, process chaos, and the demo. `conductor eval run` is unchanged.
- Cancel appends `RunFailed`; the store refuses appends to a closed run (`RunClosed`).
- Contracts in `schemas/` (tool schemas, `RunStarted`, run config, API shapes), validated from Python (`tests/test_contracts.py`) and TypeScript (`api/test/contracts.test.ts`).
- Property tests: fold and replay on recorded runs (`tests/test_fold_recorded.py`), the job state machine with fast-check (`api/test/machine.property.test.ts`). `conductor replay-suite --n N` and `conductor chaos --mode worker`.
- `docker compose --profile api up -d --wait` starts the API. `docker compose up -d` alone still starts only Postgres.

**Milestone 3, router and MCP server mode.** [ADR 0012](docs/adr/0012-model-router.md).

- Adapters in `src/conductor/models/`: `anthropic.py`, `openai_compat.py` (dialects `openai` and `compat`), `gemini.py` (native `generateContent`), and the fake. `--model PROVIDER:MODEL`; `openai_compat` takes `--base-url` or `CONDUCTOR_OPENAI_COMPAT_BASE_URL`. Keys only from env. Tool calls normalized to `schemas/tools/`.
- Structured output (`--response-schema FILE`): each provider's native mechanism, then `jsonschema` validation with one repair (`models/structured.py`); a second failure is `RunFailed` with `error_type: structured_output`.
- Retries (`models/retry.py`): backoff with full jitter on 429, 5xx, timeouts, and connection errors; `Retry-After` honored; `--retries` (default 3). `ModelResponded.attempts` and `repaired` are recorded (`schemas/events/model_responded.json`).
- A worst-case budget check before every uncached call (`budget.py`): a call that could cross the dollar or token cap is refused with `BudgetExceeded`. Only Anthropic models have rows in the price table. For an ordinary `conductor run`, an OpenAI, Gemini, or OpenAI-compatible model needs `--price-in` and `--price-out` or the run refuses to start. `conductor swebench generate --provider gemini` sets the price to $0 (free tier) itself, and records a list-price equivalent from `GEMINI_LIST_PRICES` in `src/conductor/swebench/requests.py`.
- Cache key covers provider, model, request, and, when set, the response schema and base URL. `--fallback` is a chain across providers.
- `conductor mcp serve` (`src/conductor/mcp/server.py`, `tools.py`): `start_run`, `get_run`, `list_runs`, `cancel_run`, `resume_run` over stdio, through the API, with schemas in `schemas/mcp/`. `docs/mcp-server.md`.
- Tests: adapter contracts against fixtures in `tests/fixtures/providers/` (`tests/test_router.py`), retries with a fake clock, repair, budget refusal, cache collisions, fallback across providers, `openai_compat` end to end against `python -m conductor.models.stub_server`, and the MCP server against a stub API (`tests/test_mcp_server.py`) and the real API (`tests/test_api_e2e.py`). Optional `live` tests skip without keys.
- Carry-over from M2: the orchestrator closes a run whose last lease expired (`RunFailed`, `error_type: lease_exhausted`, same transaction); the worker fails a job at once for a missing or unstarted run.

**Milestone 4, sandbox.** [ADR 0013](docs/adr/0013-sandbox.md), `docs/sandbox.md`.

- Runtime: `--sandbox-runtime docker|gvisor` (`src/conductor/sandbox/factory.py`); gvisor adds `--runtime runsc` and fails clearly when runsc is not registered. No Firecracker (ADR 0013 says why).
- Limits on every container (`sandbox/policy.py`): read-only root, writable workspace only, non-root, `--cap-drop ALL` (SETUID/SETGID only for the uid drop), no-new-privileges, pids, memory with no swap, CPU, `--ulimit fsize`, per-call timeout.
- Egress: none by default; `--allow-host` (repeatable, stored on the run) puts sandboxes on an internal network whose only way out is a proxy (`sandbox/egress.py`, `egress_proxy.py`). Decisions are recorded on the Observation as `egress`.
- Warm pool (`sandbox/pool.py`, `CONDUCTOR_SANDBOX_POOL`, default 2): started containers, one `docker exec` per call, one fresh container per call, background refill, orphan cleanup by owner label.
- `browser` tool (opt-in `--browser`): Playwright in `docker/browser.Dockerfile` (arm64 + amd64), steps goto/click/fill/text/screenshot, schema `schemas/tools/browser.json`.
- Tests: `tests/test_sandbox_security.py` (parametrized over available runtimes), `tests/test_browser_tool.py`. Benches: `conductor bench warm-start`, `conductor bench load`.
- Carry-over from M3: CI pytest runs `-m "not live"`; the test env clears the openai_compat variables; MCP `start_run` needs both prices or neither; `POST /runs` returns 400 for an unpriced model.

**Milestone 5, observability.** [ADR 0014](docs/adr/0014-observability.md), `docs/otel.md`.

- The Compose `observe` profile runs the OpenTelemetry Collector, Tempo, Prometheus, and Grafana. API and workers export on opt-in via `OTEL_EXPORTER_OTLP_ENDPOINT`. Workers resume the submit trace using the context persisted on the job.
- Grafana provisions a run and step dashboard, Tempo search, and exemplar links. `scripts/grafana-screenshot.sh` captures the dashboard and trace from an isolated fake-provider demo.
- The read-only viewer compares run logs at `/diff?a=RUN_A&b=RUN_B`. `conductor diff RUN_A RUN_B` compares the same steps and totals from the CLI.

**Milestone 6, SWE-bench Lite harness.** [Run guide](docs/swebench.md), [generated results](docs/benchmarks.md).

- The pinned test split contains 20 seeded instances. Local generation writes one official predictions JSONL per seed. The x86 GitHub Actions workflow grades those instances using the pinned dataset and official harness.
- The Gemini benchmark uses shared RPM and TPM buckets and a persistent Pacific-day request counter. A daily limit defers the job until reset. Haiku requests reserve spend before dispatch.
- The single-request Gemini wiring smoke has a recorded prediction and grading report.
- Both full campaigns are complete and graded: `claude-haiku-5-5` and `gemini-3.1-flash-lite`, 20 instances x 3 seeds (`evals/swebench-lite-20.json`, rendered to `docs/benchmarks.md` with end reasons, caveats, and limitations). Campaign folders are `CAMPAIGN_DIRS` in `src/conductor/swebench/estimate.py`.

**Milestone 7a, RL gym pipeline ($0).** [ADR 0015](docs/adr/0015-rl-gym.md), `docs/rl.md`.

- `src/conductor/rl/`: seeded code-fix task gym, 12 families with 2-3 bug variants each, three committed splits pinned by seed 7: `evals/rl/train.jsonl` (200) and `heldout.jsonl` (50, stratified by family and bug variant) from the same 9 families, and `heldout_unseen.jsonl` (30) from `palindrome`, `index_of_max`, and `long_words`, which never appear in training. `training_tasks()` refuses any held-out task and any unseen family; tests check no id or source is in two splits.
- Sandboxed verifiable reward (1.0 correct + 0.1 format; timeouts and crashes 0; expected values stay on the host), episodes recorded as `hf` runs with rewards in `rl_rewards` (migrations 006 and 007), idempotent Parquet export to `trajectories/`, GRPO + LoRA trainer (TRL, PEFT; `configs/rl/*.toml`; CUDA then MPS then CPU; model and sandbox-scoring time recorded separately), and serving through `openai_compat` (vLLM `--enable-lora`; tested against a stub in CI, and on a GPU in M7, [ADR 0017](docs/adr/0017-vllm-serving-check.md)).
- `conductor rl eval --split heldout|heldout_unseen|both` scores each held-out set separately, base and adapter, each with its own paired bootstrap 95% CI over tasks (10,000 resamples, seed 1). Seen and unseen results are never pooled.
- `conductor rl gym|train|eval|export|smoke`; `rl gym --check` regenerates all three splits and compares. Dependencies in the optional `rl` extra.
- `scripts/rl-gpu-run.sh` completed one full M7b run on 2026-12-06 on Lambda Cloud 1x NVIDIA RTX A6000 48 GB. By default the script runs a pilot (`RL_PILOT_STEPS=10`) and prints throughput and projected wall hours. `RL_PILOT_STEPS=0` selects the full run.

**Milestone 8a, deploy pipeline ($0).** [ADR 0018](docs/adr/0018-single-node-ec2-deploy.md), [docs/deploy.md](docs/deploy.md), [docs/github-app.md](docs/github-app.md). Built and tested only: no `terraform apply`, no AWS call, no registered App.

- `infra/terraform/`: one EC2 node (default `t3.large`, standard credits, IMDSv2, encrypted 40 GB gp3, Ubuntu 24.04 from an AMI data source) in the default VPC, an Elastic IP, 80/443 public and 22 only from `ssh_cidr` (required, never `/0`), a private versioned S3 bucket for trajectories, an instance role limited to that bucket and SSM `/conductor/*`, daily DLM snapshots keeping 7, and AWS Budgets email alerts at 20, 50, and 80 USD. AWS provider pinned exactly; local state, gitignored. No ALB, no NAT.
- Bootstrap: cloud-init installs Docker and gVisor `runsc` as a Docker runtime and starts `conductor.service`; `ops/deploy/start.sh` reads secrets from SSM SecureString parameters at every start. `docker-compose.prod.yml`: Caddy (automatic HTTPS, domain or `IP.sslip.io`) is the only service with published ports; Grafana and the full viewer are reached by SSH tunnel.
- API auth: with `CONDUCTOR_API_TOKEN` set, every route except `/github/webhook`, `/playground/*`, and `/leaderboard` needs the bearer token; the CLI sends it from env.
- Global daily spend guard: `CONDUCTOR_DAILY_SPEND_CAP_USD` (default 1.00) checked before every uncached paid model call against the UTC day's ledger (`spend_ledger`, migration 008) under an advisory lock; over the cap the run ends BudgetExceeded `daily_spend_cap`.
- GitHub App (`api/src/github.ts`, migration 009): HMAC-verified webhook, delivery dedupe, `issues.opened` and `/conductor triage` from users with write access, per-repo daily limit (10), one sandboxed read-only triage run per event with a structured report, one comment per run, dry run on by default. Manifest `docs/github-app/manifest.json` (issues write, contents read, metadata read).
- Playground (`api/src/playground.ts`, `viewer/app/playground/`, migration 010): GitHub OAuth or invite codes, fixed model, 0.05 USD per run, 5 runs per user per day, no sandbox egress, trace view.
- `conductor rl export --dest s3://BUCKET/PREFIX` (content-hash keys, existing objects skipped; `deploy` extra). `scripts/leaderboard.py` builds `site/leaderboard/index.html` from committed eval JSON. `conductor deploy report` (tested on fake data only). `scripts/deploy.sh` and `scripts/teardown.sh` (never run in CI).

**Milestone 8b, live window.** Ran on Dec 8 2026 and torn down; results in [docs/deploy.md](docs/deploy.md#m8b-results) (`evals/deploy/`). Fixes from the deployed node:

- The tool sandbox image has `git` and `ca-certificates`; `tests/test_sandbox_security.py` clones from GitHub through the triage allowlist and checks another host is refused.
- `conductor bench load` honors `CONDUCTOR_WORKSPACE_ROOT` and the rest of the environment.
- A root worker chowns each run workspace to the sandbox uid before mounting it (`sandbox/policy.py` `mount_args`).
- `ops/deploy/set-dry-run.sh on|off` flips the App's dry run on the node; changing a user-data Terraform variable replaces the instance.
- Runbook: zsh-safe ssh quoting, `-i SSH_KEY_PATH`, `--profile AWS_PROFILE`, a 5-day cost example, and "Update the running node".

### Not done (gaps to the blueprint)

- `eval_jobs` is still separate from `run_jobs`; the eval runner still drives runs in-process (ADR 0011 says how it moves).
- Provider request shapes are pinned by hand-written fixtures. The test suite and CI use fixtures. The Milestone 6 smoke made one local Gemini request; CI graded its saved patch.
- No price rows for OpenAI or Gemini models: an ordinary run on one needs `--price-in` and `--price-out`. Only the SWE-bench harness prices Gemini (at the free tier) itself.
- The API has token auth only when `CONDUCTOR_API_TOKEN` is set (production sets it); locally it binds to localhost without auth. There are no per-user API accounts.
- No Firecracker (gVisor is the stronger runtime). gVisor is verified only in CI; it does not run on the Mac.
- Egress is HTTP(S) through a proxy only; raw TCP to an allowlisted host is not possible.
- The SWE-bench results predate PR #16 (quota waits no longer count toward the time budget); `docs/benchmarks.md` states the effect. M7b improved pass@1 on new tasks from training families. The unseen-family evaluation showed no measurable transfer ([ADR 0016](docs/adr/0016-m7b-results.md)). vLLM serving and routing are verified on a GPU; agentic tool use with this adapter is not verified ([ADR 0017](docs/adr/0017-vllm-serving-check.md)). M8b ran on one test repo with 3 planted bugs, not 3-5 open-source repositories. The docs site (`mkdocs.yml`) builds in CI; it deploys only once GitHub Pages uses GitHub Actions as its source.
- `results/` is gitignored. Raw JSON behind a published number has to be added on purpose; ADR 0010 copies it under `evals/`.

### Verified numbers

Only these numbers may appear in any doc, README, PR, or resume text until new ones are measured:

- Fake-provider eval: 20/20 solved, $0, 1260 tokens (the ceilings in `evals/baseline.json`).
- Chaos: 20/20 seeded `kill -9` runs with zero lost steps.
- Replay determinism: 20/20 recorded fake-provider runs with identical state hashes (`evals/replay-determinism.json`, `uv run conductor replay-suite --n 20`).
- Worker-kill chaos through the API: 20/20 seeded worker SIGKILLs resumed by a second worker, 2 attempts each, zero lost or duplicated steps (`evals/chaos-worker.json`, `CHAOS_MODE=worker CHAOS_N=20 CHAOS_SEED=1 ./scripts/chaos.sh`).
- Warm start, Apple M2 (8 cores, 8 GiB), macOS, Docker Desktop 29.10.1, docker runtime, n=50: no-op tool call cold p50 301.4 ms / p95 315.6 ms, warm pool p50 229.6 ms / p95 242.3 ms (`evals/warm-start.json`, `uv run conductor bench warm-start --n 50 --runtime docker`).
- Load, same machine: 100/100 fake-provider runs through the API with 4 workers, 0 failed, 0 lost or duplicated steps, 68.16 runs/s, run latency p50 616.7 ms / p95 972.1 ms (`evals/load.json`, `uv run conductor bench load --runs 100 --workers 4`).
- RL smoke pipeline, Apple M2 (MPS), tiny random model: 2 GRPO steps in 2.677 s (44.826 steps/min), eval on 5 `heldout` and 5 `heldout_unseen` tasks, 44 episodes exported. Pipeline overhead only, not a learning or GPU result (`evals/rl/smoke-m2.json`, `uv run conductor rl smoke --sandbox docker`).
- SWE-bench Lite, 20 pinned instances x 3 seeds, graded by the official harness: `claude-haiku-5-5` mean pass@1 53.3% (32/60), 95% CI [33.3%, 71.7%], $0.309561 total; `gemini-3.1-flash-lite` 5.0% (3/60), $0 on the free tier (`evals/swebench-lite-20.json`, `docs/benchmarks.md`, `uv run python scripts/swebench-results.py`).

### CI today

`.github/workflows/ci.yml` runs ruff check, ruff format check, mypy, the sandbox and browser image builds, `pytest -m "not live"` (including the sandbox security and browser tests on the docker runtime), the property tests, `conductor replay-suite --n 20`, the schema drift check, and a fake eval smoke. A second job builds, typechecks, and runs Vitest in `viewer/`. The `observe-config` job validates Collector, Prometheus, and Tempo config and checks the provisioned dashboard metric references. A third job (`api`) runs `npm ci`, typecheck, lint, and vitest in `api/`, builds it, starts it, and runs `tests/test_api_e2e.py` and worker-kill chaos at N=4 against it. A fourth job (`sandbox-gvisor`) installs runsc from the gVisor apt repository, registers it with Docker, runs `tests/test_sandbox_security.py` under gVisor, and uploads a `bench warm-start --n 20 --runtime gvisor` JSON as an artifact (not a headline result). A fifth job (`rl-smoke`) installs the `rl` extra with CPU-only torch, checks all three `evals/rl` splits against the gym seed, runs the RL tests (including the S3 export against moto), and runs `conductor rl smoke` through the Docker sandbox (a tiny random model; it proves the pipeline, not learning). A sixth job (`terraform`) runs `terraform fmt -check`, `init -backend=false`, and `validate` on `infra/terraform` with no AWS credentials; `tests/test_deploy_static.py` in the main job asserts standard credits, IMDSv2, an encrypted volume, no `/0` on port 22, a blocked-public bucket, the budget alerts, and that only Caddy publishes ports. `.github/workflows/eval-gate.yml` runs the 20-task fake eval in Docker and compares against `evals/baseline.json`. `.github/workflows/eval-anthropic.yml` is manual only (`workflow_dispatch`) and capped at $2. Every third-party action in every workflow is pinned to a full commit SHA.

### Verify on the Mac

```zsh
docker compose up -d --wait
uv sync --all-groups
uv run ruff check .
uv run ruff format --check .
uv run mypy
docker build -t conductor-sandbox:local docker
uv run pytest -m "not live"
uv run conductor eval run --provider fake --model fake-model --sandbox docker --k 1 --concurrency 1 --results-dir results
uv run conductor eval compare evals/baseline.json EVAL_JSON
CHAOS_N=20 CHAOS_SEED=1 ./scripts/chaos.sh
uv run conductor replay-suite --n 20
docker build -t conductor-browser:local -f docker/browser.Dockerfile docker
uv run pytest -m "not live" tests/test_sandbox_security.py tests/test_browser_tool.py
uv run conductor bench warm-start --n 50 --runtime docker
```

`EVAL_JSON` is the `json:` path the eval run prints. For the API (stop any running worker before `uv run pytest` and before worker chaos):

```zsh
cd api
npm ci
npm run typecheck
npm run lint
npm test
cd ..
docker compose --profile api up -d --wait
uv run conductor worker --id w1 --concurrency 2
uv run conductor run --provider fake --model fake-model "Create hello.txt"
uv run conductor show RUN_ID
CHAOS_MODE=worker CHAOS_N=20 CHAOS_SEED=1 ./scripts/chaos.sh
uv run conductor bench load --runs 100 --workers 4
```

Run the worker in one terminal and `run` and `show` in a second. Stop the worker (Ctrl-C) before the chaos and load lines; both need an empty queue. For the viewer:

```zsh
cd viewer
npm ci
npm run build
npm run typecheck
```

On macOS, `tests/test_docker.py::test_disk_fill_is_contained` skips because it requires Linux `mkfs.ext4` and a loop mount. CI runs it on Ubuntu.

For the Milestone 4 sandbox and Milestone 5 observability:

~~~zsh
docker build -t conductor-sandbox:local docker
docker build -t conductor-browser:local -f docker/browser.Dockerfile docker
uv run pytest -m "not live" tests/test_sandbox_security.py tests/test_browser_tool.py
docker compose --profile observe up -d --wait
open http://127.0.0.1:3001/d/conductor/conductor-observability
scripts/grafana-screenshot.sh
uv run conductor diff RUN_A RUN_B
~~~

For Milestone 6, verify plans and rendering without any model calls:

~~~zsh
uv run conductor swebench estimate --provider gemini
uv run conductor swebench estimate --provider anthropic --eval-max-dollars 3.00
uv run --extra swebench python -m conductor.swebench.subset
uv run python scripts/swebench-results.py
~~~

For Milestone 8a, the deploy pipeline at $0 (no AWS call; install Terraform with `brew install hashicorp/tap/terraform`):

~~~zsh
uv sync --all-groups --extra deploy
uv run pytest -m "not live" tests/test_spend.py tests/test_api_token.py tests/test_rl_s3.py tests/test_deploy_report.py tests/test_deploy_static.py tests/test_leaderboard.py
uv run python scripts/leaderboard.py --check
python3 scripts/deploy_cost.py
terraform -chdir=infra/terraform fmt -check -recursive
terraform -chdir=infra/terraform init -backend=false
terraform -chdir=infra/terraform validate
CONDUCTOR_PG_PASSWORD=x CONDUCTOR_API_TOKEN=x ANTHROPIC_API_KEY=x CONDUCTOR_SITE_ADDRESS=example.sslip.io docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile observe config -q
~~~

The API tests (`cd api` then `npm test`) cover token auth, the GitHub webhook, and the playground limits.

For Milestone 7a, the RL pipeline at $0 (a tiny random model; no learning):

~~~zsh
uv sync --all-groups --extra rl
uv run conductor rl gym --check
uv run pytest -m "not live" tests/test_rl_gym.py tests/test_rl_reward.py tests/test_rl_pipeline.py tests/test_rl_smoke.py
docker compose up -d --wait
docker build -t conductor-sandbox:local docker
uv run conductor rl smoke --sandbox docker
~~~

The [SWE-bench run guide](docs/swebench.md) gives the generation, x86 grading,
and artifact download steps. Follow the standing cost rule before generating with Haiku.

`uv run pytest` without `-m "not live"` also runs the `live` tests for any provider whose key is in your shell or `.env`. Each makes one real call (a fraction of a cent). That is a paid step: run it only on purpose.

## 5. Milestones

In order. One PR each. Each needs Vijay's merge.

1. **Evals**: done (PR #7).
2. **Architecture switch**: done (PR #9). Superseding ADR; TypeScript API + orchestrator; Postgres `SKIP LOCKED` queue with Python workers; CLI through the API; property and contract tests; replay-determinism suite in CI.
3. **Router**: done (PR #10). OpenAI, Anthropic, Gemini, OpenAI-compatible; structured output, retries, budgets, cache; MCP server mode.
4. **Sandbox**: done (PR #11). gVisor runtime (Firecracker considered and skipped, see ADR 0013), limits, egress allowlist, warm pool, Playwright tool, sandbox security tests, warm-start p50, load test.
5. **Observability**: done. OpenTelemetry through the Collector to Tempo and Prometheus, a Grafana dashboard and demo screenshots, and viewer and CLI run diffs.
6. **SWE-bench Lite**: done (PRs #13 to #17). Harness, Gemini wiring smoke, and both full campaigns graded; results in `docs/benchmarks.md`.
7. **RL gym** done. M7a (PR #19) built the reward, trainer, separate held-out sets, and local Parquet export. M7b ran on one GPU and published the two results ([ADR 0016](docs/adr/0016-m7b-results.md)). vLLM serving and routing verified on GPU; agentic tool use with this adapter not verified ([ADR 0017](docs/adr/0017-vllm-serving-check.md)). Parquet on S3 is built in M8a (`rl export --dest s3://`).
8. **Deploy**: done. 8a ($0): Terraform for one EC2 node, cloud-init with gVisor, the Caddy compose overlay, API token auth, the global daily spend guard, the GitHub App in dry run, the playground, the leaderboard, S3 trajectory export, and `conductor deploy report`, built and tested without any AWS call ([ADR 0018](docs/adr/0018-single-node-ec2-deploy.md)). 8b (**COSTS MONEY**, needs Vijay's OK and the estimate in `docs/deploy.md`): `scripts/deploy.sh`, register the App on 3-5 OSS repositories, the live window, the report and its numbers, `scripts/teardown.sh`, and the write-up. 8b done: the live window, its results, and teardown (fixes in section 4).
9. **Docs site, ADR cleanup, semver release**: done in `v0.3.0` (prepared, not tagged).

## 6. Targets

Fill these only with measured results, each with its raw JSON and the exact command. Until then the placeholders stay.

| Target | Result |
| --- | --- |
| Replay determinism | 100% identical state on 20 recorded runs (`evals/replay-determinism.json`) |
| Crash recovery | 0 lost steps across 20 worker kills (`evals/chaos-worker.json`) |
| Warm start | p50 229.6 ms with the warm pool vs 301.4 ms cold, no-op tool call, Apple M2 + Docker Desktop (`evals/warm-start.json`) |
| Concurrency | 100 runs, 4 workers, 0 lost steps, 68.16 runs/s on an Apple M2 laptop (`evals/load.json`); cloud INSTANCE_TYPE node not measured |
| Agent quality | SWE-bench Lite (20 instances, 3 seeds): `claude-haiku-5-5` 53.3% [33.3%, 71.7%], `gemini-3.1-flash-lite` 5.0% (`evals/swebench-lite-20.json`) |
| RL gain | Seen families (50 tasks × 4 samples), 67.5% → 93.0%, gain +25.5 points (95% CI 15.5 to 36.5 points). Unseen families (30 tasks × 4 samples), 70.8% → 68.3%, gain -2.5 points (95% CI -12.5 to 6.7 points). (`evals/rl/m7b/summary.json`) |

## 7. Standing rules (non-negotiable)

- **Never merge, tag, or release.** Only Vijay merges, on his explicit word. Open a PR and stop.
- **No secrets anywhere.** No keys, tokens, or secrets in the repo, commits, logs, prompts, traces, or PR text. Read them from env vars. Keep `.env` gitignored (it is; `.env.example` is the committed template).
- **Never invent numbers.** Benchmarks, README, and resume text use only measured results with raw JSON in `results/`. Otherwise leave placeholders like N.
- **zsh commands:** use ALL_CAPS placeholders (`PR_NUMBER`, `RUN_ID`, `EVAL_JSON`), never angle brackets. One command per line.
- **Mac first.** Test on Vijay's Mac (Apple Silicon, Docker Desktop, uv) first. Every PR body lists the exact Mac commands to verify it.
- **Low cost.** No paid model, GPU, or cloud calls unless the task says so. Any real-money step needs a written estimate and Vijay's OK first. Use `--provider fake` by default.
- **One PR per milestone.** Batch each milestone into one PR. Keep the default eval gate ($0, fake provider) green.
- **Clean room.** Do not copy code or ideas from any of the owner's other repositories.
- **Pin actions.** New workflows, and new steps in existing ones, pin every third-party action to a full commit SHA with the version in a trailing comment (`uses: actions/checkout@SHA # v4.4.0`), and declare least-privilege `permissions` (`contents: read` unless a job needs more). Resolve the SHA with `git ls-remote`; never guess one.
