# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-12-08

Milestones 7 (RL gym), 8 (deploy and live window), and 9 (final write-up). The version in `pyproject.toml`, `src/conductor/__init__.py`, `api/package.json`, and `viewer/package.json` is `0.3.0`. Release notes: [docs/release-notes-v0.3.0.md](docs/release-notes-v0.3.0.md).

### Added

- M9: a docs site (`mkdocs.yml`, mkdocs-material, the `docs` dependency group) built with `mkdocs build --strict` on every pull request and deployed to GitHub Pages from `main` (`.github/workflows/docs.yml`); `docs/adr/README.md` indexes every ADR with its status.
- M8b live window results on one test repo: `evals/deploy/m8b-report.json`, `evals/deploy/m8b-load.json`, and the "M8b results" section of [docs/deploy.md](docs/deploy.md#m8b-results).
- Milestone 8a deploy pipeline, built and tested at $0 with no AWS call ([ADR 0018](docs/adr/0018-single-node-ec2-deploy.md), [docs/deploy.md](docs/deploy.md)):
  - `infra/terraform/`: one EC2 node (t3.large, standard credits, IMDSv2, encrypted gp3), an Elastic IP, SSH only from `ssh_cidr`, a private versioned S3 bucket, a least-privilege instance role, daily snapshots keeping 7, and budget alerts at 20, 50, and 80 USD. Local state.
  - cloud-init bootstrap with Docker and gVisor; secrets from SSM Parameter Store at start; `docker-compose.prod.yml` with Caddy as the only published service.
  - API bearer-token auth (`CONDUCTOR_API_TOKEN`); the CLI sends it.
  - A node-wide daily spend cap checked before every uncached paid model call (`CONDUCTOR_DAILY_SPEND_CAP_USD`, default 1.00 USD; BudgetExceeded `daily_spend_cap`; migration 008).
  - A GitHub App webhook that triages issues in a read-only sandbox and leaves one comment, dry run by default ([docs/github-app.md](docs/github-app.md), migration 009).
  - A playground with GitHub or invite sign-in, a 0.05 USD per-run cap, and 5 runs per user per day (migration 010).
  - `conductor rl export --dest s3://BUCKET/PREFIX` with content-hash keys (the `deploy` extra), `scripts/leaderboard.py`, `conductor deploy report`, `scripts/deploy.sh`, `scripts/teardown.sh`, and a `terraform` CI job.
- M7 vLLM GPU serving check: `evals/rl/m7b/vllm-eval.json`, `evals/rl/m7b/vllm-run.json`, a section in `evals/rl/m7b/README.md`, and [ADR 0017](docs/adr/0017-vllm-serving-check.md). Serving and routing are verified on GPU; agentic tool use with this adapter is not.
- M7b GPU run results. Seen families (50 tasks × 4 samples), 67.5% → 93.0%, gain +25.5 points (95% CI 15.5 to 36.5 points). Unseen families (30 tasks × 4 samples), 70.8% → 68.3%, gain -2.5 points (95% CI -12.5 to 6.7 points). [Run data](evals/rl/m7b/) · [ADR 0016](docs/adr/0016-m7b-results.md)
- RL gym pipeline (milestone 7a, ADR 0015, `docs/rl.md`): a seeded code-fix task gym with 2-3 bug variants per family and three committed splits (`train` 200 and `heldout` 50 from the same 9 families, `heldout_unseen` 30 from 3 families never trained on), a sandboxed verifiable reward, episodes recorded as runs with rewards in `rl_rewards` (migrations 006 and 007), idempotent Parquet export, a GRPO + LoRA trainer, held-out eval that scores each held-out set separately with its own paired bootstrap (10,000 resamples, seed 1), the vLLM serving path through `openai_compat`, `conductor rl gym|train|eval|export|smoke` (`rl eval --split heldout|heldout_unseen|both`), the optional `rl` extra, `scripts/rl-gpu-run.sh` (pilot mode with a wall-time projection by default), and a CPU `rl-smoke` CI job.

### Changed

- M9: README rewritten around a Results table for every milestone, a full architecture diagram, Status, and Limits. Every ADR has the same Status section with links between ADRs that extend or replace each other, and statements the code contradicted are corrected.
- The triage prompt requires a self-contained reproduction command that starts with the clone; each playground OAuth failure returns its own error.
- Every third-party GitHub Action in every workflow is pinned to a full commit SHA, with its version in a trailing comment.

### Removed

- `docs/demo.md`, `docs/demo.tape`, and the demo video link in the README. `scripts/demo.sh` stays.

### Fixed

- `scripts/teardown.sh` passes the operator key (`SSH_KEY`, default `~/.ssh/conductor_aws`) to ssh and scp, and its step labels all count to 5.
- A root worker chowns each run workspace to the sandbox uid before mounting it, so tools can write it without running as root.
- The tool sandbox image installs `git` and `ca-certificates`, so GitHub triage can clone through the egress proxy; a sandbox test clones from GitHub under the triage allowlist and checks another host is refused.
- `conductor bench load` builds its run settings from the process environment, so `CONDUCTOR_WORKSPACE_ROOT` is honored.
- `ops/deploy/set-dry-run.sh on|off` changes the GitHub App dry run on the node without replacing the instance.
- `docs/deploy.md` and `docs/github-app.md`: zsh-safe ssh quoting, `-i SSH_KEY_PATH`, `--profile AWS_PROFILE`, a 5-day cost example, a warning about user-data variables, and an "Update the running node" section.
- The `vllm serve` command in `docs/rl.md` adds `--max-lora-rank 16`, `--max-model-len 4096`, `--enable-auto-tool-choice`, and `--tool-call-parser hermes`.

## [0.2.0] - 2026-12-06

Second release candidate. The version in `pyproject.toml`, `src/conductor/__init__.py`, `api/package.json`, and `viewer/package.json` is `0.2.0`.

### Added

- SWE-bench Lite harness (`docs/swebench.md`):
  - A pinned 20-instance sample of the test split (`src/conductor/swebench/pinned.json`) and `conductor swebench generate`, which writes one official predictions JSONL per seed.
  - Grading on GitHub Actions x86 with the pinned official harness (`swebench-grade.yml`), and `scripts/swebench-download.sh`.
  - `scripts/swebench-results.py`, which joins generations with grading reports into `evals/swebench-lite-20.json` and `docs/benchmarks.md`.
- Durable quota pause: shared RPM and TPM buckets and a persistent Pacific-day request counter in Postgres. A job that hits the daily limit stays queued until reset and resumes its committed tool work (`--wait`).
- Per-attempt end reasons (`finished`, `step_budget`, `token_budget`, `time_budget`, `provider_error`, `quota_paused`) in each seed's `generation.json` and `predictions.meta.json`.
- Shared SWE-bench budgets for every model: 20 steps, 150,000 tokens, 4,096 output tokens per call, $0.05 per run, and 20 minutes of active time that excludes quota waits and retry backoff.
- SWE-bench Lite results for `claude-haiku-5-5` and `gemini-3.1-flash-lite`, three seeds each, in `evals/swebench-lite-20.json` and `docs/benchmarks.md`.
- `docs/benchmarks.md` now shows, all computed from the attempts in the JSON:
  - a per-model end-reason breakdown;
  - a Caveats section with each model's git sha, its time_budget count, and the best-case pass rate;
  - a Limitations section.
- Observability (ADR 0014, `docs/otel.md`): the Compose `observe` profile with the OpenTelemetry Collector, Tempo, Prometheus, and a provisioned Grafana dashboard; trace context carried from submit to worker; run diffs in the viewer (`/diff`) and `conductor diff`.
- Sandbox (ADR 0013, `docs/sandbox.md`):
  - `--sandbox-runtime gvisor`, which fails clearly without runsc.
  - Limits on every container: no swap, a 64 MiB file-size cap, and a per-call timeout (`CONDUCTOR_SANDBOX_TIMEOUT`).
  - `--allow-host` egress through a proxy on an internal network, with each decision recorded on the Observation as `egress`.
  - A warm pool (`CONDUCTOR_SANDBOX_POOL`, default 2) that still gives every call a fresh container, and removes orphans left by dead owners.
  - An opt-in Playwright `browser` tool (`--browser`, `docker/browser.Dockerfile`, `schemas/tools/browser.json`).
- `tests/test_sandbox_security.py` (parametrized over the available runtimes) and `tests/test_browser_tool.py`.
- `conductor bench warm-start` and `conductor bench load`, writing `evals/warm-start.json` and `evals/load.json` with the command, git sha, and machine.
- `CONDUCTOR_FAKE_SCRIPT` for deterministic fake-provider demos (`docs/examples/browser-demo.json`).
- CI job `sandbox-gvisor`: installs runsc, runs the security tests and a warm-start bench under gVisor, and uploads the bench JSON as an artifact.

- Model router (ADR 0012). Adapters for `anthropic`, `openai`, `gemini` (native `generateContent`), and `openai_compat` (any OpenAI-style server at `--base-url` / `CONDUCTOR_OPENAI_COMPAT_BASE_URL`). `--model PROVIDER:MODEL`. Tool calls normalized to `schemas/tools/`.
- Structured output: `--response-schema FILE`, mapped to each provider's native mechanism and validated with `jsonschema`, with one repair call before `RunFailed` (`error_type: structured_output`).
- Retries with exponential backoff and full jitter on 429, 5xx, timeouts, and connection errors, honoring `Retry-After` (`--retries`, `CONDUCTOR_RETRY_ATTEMPTS`). `ModelResponded.attempts` and `repaired` are recorded, with `schemas/events/model_responded.json`.
- A worst-case budget check before every model call that is not a cache hit. A call that could cross the dollar or token cap is refused with `BudgetExceeded` and the projection.
- `--price-in` / `--price-out` (`CONDUCTOR_PRICE_IN` / `CONDUCTOR_PRICE_OUT`) for models the price table does not know. Without them such a run refuses to start.
- `--fallback` takes a chain of `PROVIDER[:MODEL]` specs across providers.
- `conductor mcp serve`: a stdio MCP server with `start_run`, `get_run`, `list_runs`, `cancel_run`, and `resume_run`, through the API. Schemas in `schemas/mcp/`. See `docs/mcp-server.md`.
- `python -m conductor.models.stub_server`, an OpenAI-compatible stub for `openai_compat` checks.
- Optional `live` tests, one call per provider, skipped without that provider's key. Exclude with `-m "not live"`.

- TypeScript API and orchestrator in `api/` (Node 22, Fastify, pg, zod). `POST /runs` writes the run, `RunStarted`, and a queued job in one transaction. `GET /runs`, `GET /runs/:id`, `POST /runs/:id/cancel`, `POST /runs/:id/resume`, `GET /healthz`. The orchestrator requeues expired leases or fails them at `max_attempts`, through a pure state machine tested with fast-check. ADR 0011 supersedes ADR 0002.
- `run_jobs` queue (migration 003) and `conductor worker --id WORKER_ID --concurrency N`: SKIP LOCKED claims, lease heartbeats, guarded outcomes, SIGTERM drains and releases.
- `conductor run`, `resume`, `show`, and the new `cancel` go through the API (`CONDUCTOR_API_URL`). `--direct` keeps the in-process path. `--wait` bounds how long `run` and `resume` follow a run; exit 4 means still running.
- `schemas/`: JSON Schema contracts for tool arguments, `RunStarted`, the run config, and every API request and response, validated from both languages.
- `conductor replay-suite --n N` and `conductor chaos --mode worker`. `docker compose --profile api` builds and starts the API.

### Changed

- `docs/benchmarks.md`:
  - "Wall time" is now "Elapsed campaign time", with a note that it includes quota pauses.
  - The list-price column says "same as cost" for Haiku, which is billed at list rates, and explains Gemini's missing value instead of showing a bare dash.
- The SWE-bench campaign folder names live in one place (`CAMPAIGN_DIRS`). `swebench generate --help` lists them, and the command warns when a full campaign under `evals/swebench` uses any other name.
- `POST /runs` rejects a model with no price (in the primary or the fallback chain) with a 400 unless the request carries `price`. The table comes from Python via `schemas/run_defaults.json`.
- MCP `start_run` takes both `price_in` and `price_out` or neither.
- CI runs pytest with `-m "not live"`.
- Gemini uses its native API, not the OpenAI-compatible endpoint, and is no longer priced at zero.
- The orchestrator closes a run whose last attempt's lease expired: `RunFailed` (`error_type: lease_exhausted`) in the same transaction as the job's `failed`.
- A worker fails a job at once, without retrying, when its run is missing or has no `RunStarted`.
- `RunStarted` gained `base_url`, `price`, and `response_schema`; the run config gained `retry_attempts`.
- The store refuses an append to a run that already has a terminal event (`RunClosed`). The loop treats it as "someone closed this run" and returns the folded state.
- Migrations take a transaction advisory lock, shared with the API's runner.
- The demo, `docs/otel.md`, and process-mode chaos use `--direct`.

- SWE-bench Lite: 10 pinned instance ids, `conductor swebench estimate` (Haiku dollar ceiling, no model call), and `conductor swebench run --fixture` for FAIL_TO_PASS / PASS_TO_PASS on a local repo. Upstream amd64 images are not pulled in CI.
- Suites `tau` and `triage`, off by default so the 20-task baseline gate is unchanged. Tau checks a JSON database. Triage checks a label, a file list, and a one-line repro.
- `conductor eval compare --significance` reports a paired bootstrap 95% CI and fails only when that interval shows a real drop. The default compare is unchanged. `--rerun-failures` repeats a failed attempt.
- Each eval attempt is also written to `results/<stamp>/<run_id>.json`.
- `search` tool and `conductor retrieval eval`. recall@5 on the labeled set is 1.000 (4 queries, local hash embeddings, no API).
- `eval_jobs` table and `FOR UPDATE SKIP LOCKED` claim. A later TypeScript orchestrator can insert the same JSON. No worker daemon in this change.

- `conductor replay` re-folds a run and checks the final state without calling a model or a tool.
- `--crash-after` accepts `model`, `model-responded`, `tool`, and `observation`. `scripts/chaos.sh` SIGKILLs a fake-provider run at one of those boundaries and resumes it. A completed log has one observation per tool call. The open tool can still have run twice. See ADR 0003.
- Stdio MCP client (`--mcp`). A tiny `ping` server lives at `python -m conductor.mcp.demo_server`. See ADR 0008.
- `--fallback` calls one backup provider when the primary raises `ProviderError`, and records `fallback_from` on `ModelResponded`. See ADR 0005.
- OpenTelemetry spans, off by default. The current `observe` profile sends traces to Tempo for viewing in Grafana. See ADR 0014 and `docs/otel.md`.

### Fixed

- SWE-bench active time (PR #16): quota waits and retry backoff no longer count toward a run's time budget. They are excluded from the model duration recorded in `ModelResponded`, so a folded log charges only active work, and a tool call after a long quota wait still runs. Elapsed campaign time still includes the waits. The published SWE-bench results predate this fix; `docs/benchmarks.md` states the effect.
- `scripts/swebench-download.sh` accepts campaign names with dots (`gemini-3.1-flash-lite/seed-1`). It still rejects `..`, slashes, and anything else that could escape `evals/swebench`.
- A cached Postgres connection that dies mid-use (Docker Desktop's port proxy, or `pg_terminate_backend`) is discarded. Reads are retried. An append is retried only when an idempotency key makes a duplicate a no-op. Other writes are not retried. `eval run` names the task and attempt instead of printing only `consuming input failed`.
- The first connection of a process, including `store.migrate()`, retries a dropped handshake. Five attempts, backoff from 0.1s to just under 1s. The advisory lock and the viewer use the same policy. A handshake did not run a statement, so the retry cannot duplicate a write.
- An OTLP collector that is not listening no longer retries on the run thread. One warning per process, then traces are dropped. The event log is unchanged.

## [0.1.0] - 2026-12-05

First release candidate. The version in `pyproject.toml` and `src/conductor/__init__.py` is `0.1.0`.

### Added

- Event-sourced agent loop on Postgres. `conductor resume` folds the log and continues. A committed tool observation is not applied again. A response cache and per-run caps (dollars, tokens, active time, model calls) are on by default. See ADR 0001 through ADR 0005.
- Docker tool sandbox, local by default, and a 20-task eval whose checkers read the workspace. `pass@k` is the unbiased estimator. See ADR 0006 and ADR 0007.
- `conductor eval compare` and `conductor eval baseline`. GitHub Actions runs the 20 tasks with the fake provider in Docker on every pull request and every push to `main`, and fails when a previously passing task regresses, the solved count drops, or the fake run exceeds the committed cost or token ceiling.
- A manual Anthropic eval workflow. It does not run on pull requests or on pushes. It uses the existing 2 USD eval cap and does not call the API when the repository secret is missing.
- The Anthropic k=1 Docker run from commit `5561a89`, recorded in `BENCHMARKS.md`.
- `scripts/demo.sh`, `docs/demo.md`, and a VHS tape. `conductor run --crash-after observation` stops after a committed tool result so the demo can show resume without racing `kill`.
- Draft release notes in `docs/release-notes-v0.1.0.md`.
- A minimal read-only Next.js trace viewer in `viewer/`. It lists runs and prints one run's events. It does not write to Postgres. There is no TypeScript API yet.

### Notes

- The fake-provider gate replays each task's `gold.json`. That is a checker and sandbox regression test, not a model score.
- No git tag and no GitHub release are part of this change.

[Unreleased]: https://github.com/VijayChamakuri/conductor/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/VijayChamakuri/conductor/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/VijayChamakuri/conductor/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/VijayChamakuri/conductor/releases/tag/v0.1.0
