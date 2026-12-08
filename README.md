# Conductor

Conductor is an open-source durable runtime for AI agents, with an eval harness, and an RL gym. Every agent step is an event in Postgres. A crashed worker's run is picked up by another worker from the last committed step, without paying for completed model calls again. Tools run in fresh sandboxed containers, every run has dollar, token, and time budgets, and agents are scored on SWE-bench Lite with the official harness.

The 2-minute demo:

https://github.com/user-attachments/assets/f2425e95-93c4-47a7-a371-5d8ec8a27b55

## Results

SWE-bench Lite, 20 pinned instances x 3 seeds, graded by the official harness on x86 ([`evals/swebench-lite-20.json`](evals/swebench-lite-20.json)):

| Model | Mean pass@1 (95% CI) | Solved | Total cost |
| --- | --- | --- | --- |
| `claude-haiku-5-5` | 53.3% [33.3%, 71.7%] | 32/60 | $0.309561 |
| `gemini-3.1-flash-lite` | 5.0% [0.0%, 10.0%] | 3/60 | $0 (free tier) |

A 20-instance subset gives wide intervals, and these runs predate a fix to how rate-limit waits count against the time budget. See [docs/benchmarks.md](docs/benchmarks.md) for end reasons, caveats, and limitations.

Runtime, each from its committed JSON:

| Measure | Result | Source |
| --- | --- | --- |
| Worker-kill chaos through the API | 20/20 runs resumed by a second worker, 0 lost or duplicated steps | [`evals/chaos-worker.json`](evals/chaos-worker.json) |
| Replay determinism | 20/20 recorded runs fold to identical state | [`evals/replay-determinism.json`](evals/replay-determinism.json) |
| Load (Apple M2, fake provider) | 100/100 runs, 4 workers, 68.16 runs/s, p50 616.7 ms | [`evals/load.json`](evals/load.json) |
| Load (AWS t3.large, fake provider) | 100/100 runs, 4 workers, 13.36 runs/s, p50 5006.6 ms | [`evals/deploy/m8b-load.json`](evals/deploy/m8b-load.json) |
| Live GitHub triage (one test repo) | 3 issues, 3 comments posted, 8 runs, 0.00551400 USD model spend | [`evals/deploy/m8b-report.json`](evals/deploy/m8b-report.json) |
| Sandbox warm start (Apple M2, Docker Desktop) | no-op tool call p50 229.6 ms warm vs 301.4 ms cold | [`evals/warm-start.json`](evals/warm-start.json) |
| CI eval gate (fake provider) | 20/20 tasks, $0, 1260 tokens | [`evals/baseline.json`](evals/baseline.json) |

## Architecture

```mermaid
flowchart LR
  CLI["CLI / MCP server"] --> API["API + orchestrator (TypeScript)"]
  API --> PG[("Postgres: event log + job queue")]
  Worker["Python workers"] -->|claim with SKIP LOCKED| PG
  Worker --> Router["Model router: Anthropic, OpenAI, Gemini, OpenAI-compatible"]
  Worker --> Sandbox["Sandbox: Docker or gVisor, egress proxy, warm pool"]
  Worker --> OTel["OpenTelemetry: Tempo, Prometheus, Grafana"]
  PG --> Viewer["Trace viewer and run diffs"]
```

How durability works:

- **The log is the state.** A run is an append-only event log, and every decision starts by folding it. A model response is cached before its event is written, and each tool call has an idempotency key, so a resumed run neither pays twice nor applies a committed step twice ([ADR 0001](docs/adr/0001-event-sourcing-on-postgres.md), [ADR 0003](docs/adr/0003-idempotency-keys.md)).
- **Jobs are resumable.** Jobs are leased from Postgres, and an expired lease is requeued for another worker ([ADR 0011](docs/adr/0011-typescript-api-python-workers.md)).
- **Provider limits don't fail a run.** Provider errors are retried with backoff, and a run that hits a daily quota pauses until the quota resets ([ADR 0012](docs/adr/0012-model-router.md), [docs/swebench.md](docs/swebench.md)).

## Quickstart

On a Mac with [uv](https://docs.astral.sh/uv/) and Docker Desktop. No API key is needed: the fake provider is scripted and costs nothing.

```zsh
git clone https://github.com/VijayChamakuri/conductor.git
cd conductor
uv sync --all-groups
docker compose up -d --wait
uv run conductor run "Create hello.txt" --provider fake --model fake-model --direct
```

The last command drives the run in-process and prints its event log. To go through the API and a worker instead, start them:

```zsh
docker compose --profile api up -d --wait
uv run conductor worker --id w1
```

and in a second terminal:

```zsh
uv run conductor run "Create hello.txt" --provider fake --model fake-model
```

Setup with a real provider, the full CLI, budgets, the sandbox, and development checks are in [docs/usage.md](docs/usage.md).

## Reproduce the SWE-bench results

Generating Haiku predictions costs real money, capped at the ceiling shown by `conductor swebench estimate`. Gemini runs on a free-tier key in `.env`. The full guide is [docs/swebench.md](docs/swebench.md). Campaigns must use exactly these output folders, which are the ones the results script reads.

```zsh
docker compose up -d --wait
docker build -t conductor-sandbox:local docker
uv run --extra swebench conductor swebench generate --provider gemini --model gemini-3.1-flash-lite --instances 20 --seeds 3 --eval-max-dollars 0 --wait --output-dir evals/swebench/gemini-3.1-flash-lite
uv run --extra swebench conductor swebench generate --provider anthropic --model claude-haiku-5-5 --instances 20 --seeds 3 --eval-max-dollars 3.00 --wait --output-dir evals/swebench/haiku
```

Commit and push the predictions, then grade each model and seed on GitHub's x86 runners and download each report:

```zsh
gh workflow run swebench-grade.yml --ref BRANCH_NAME -f predictions=evals/swebench/haiku/seed-1/predictions.jsonl
scripts/swebench-download.sh RUN_ID haiku/seed-1
uv run python scripts/swebench-results.py
```

Repeat the dispatch and download for seeds 2 and 3, and for `gemini-3.1-flash-lite`. `RUN_ID` is the workflow run's id. The last command rebuilds `evals/swebench-lite-20.json` and `docs/benchmarks.md`.

## Roadmap

Done: the event-sourced runtime, the TypeScript API and Python workers, the model router, the sandbox, observability, and the SWE-bench Lite harness and results. [CHANGELOG.md](CHANGELOG.md) lists them by release, and [docs/adr](docs/adr) records the design decisions.

- **RL gym (M7b done).** Seen families (50 tasks × 4 samples), 67.5% → 93.0%, gain +25.5 points (95% CI 15.5 to 36.5 points). Unseen families (30 tasks × 4 samples), 70.8% → 68.3%, gain -2.5 points (95% CI -12.5 to 6.7 points). vLLM serving and routing verified on GPU; agentic tool use with this adapter not verified ([ADR 0017](docs/adr/0017-vllm-serving-check.md)). [RL run guide](docs/rl.md) · [ADR 0016](docs/adr/0016-m7b-results.md)

In progress:

- **AWS deploy and GitHub App (M8)**: in progress. M8a, built and tested at $0 with no AWS call: Terraform for one EC2 node with gVisor sandboxes behind Caddy, API token auth, a node-wide daily spend cap, a GitHub App that triages issues (dry run by default), a playground with per-user limits, a leaderboard page, and S3 trajectory export ([docs/deploy.md](docs/deploy.md), [ADR 0018](docs/adr/0018-single-node-ec2-deploy.md)). M8b, the live window on a few open-source repositories and its results, is in progress.

## License

Apache-2.0. Copyright 2026 Vijay Chamakuri.
