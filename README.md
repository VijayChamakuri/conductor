# Conductor

Conductor is an open-source durable runtime for AI agents, with an eval harness, and an RL gym. Every agent step is an event in Postgres. A crashed worker's run is picked up by another worker from the last committed step, without paying for completed model calls again. Tools run in fresh sandboxed containers, every run has dollar, token, and time budgets, and agents are scored on SWE-bench Lite with the official harness.

## Results

SWE-bench Lite, 20 pinned instances x 3 seeds, graded by the official harness on x86 ([`evals/swebench-lite-20.json`](evals/swebench-lite-20.json)):

| Model | Mean pass@1 (95% CI) | Solved | Total cost |
| --- | --- | --- | --- |
| `claude-haiku-5-5` | 53.3% [33.3%, 71.7%] | 32/60 | $0.309561 |
| `gemini-3.1-flash-lite` | 5.0% [0.0%, 10.0%] | 3/60 | $0 (free tier) |

A 20-instance subset gives wide intervals, and these runs predate a fix to how rate-limit waits count against the time budget. See [docs/benchmarks.md](docs/benchmarks.md) for end reasons, caveats, and limitations.

| Milestone | Measure | Result | Source |
| --- | --- | --- | --- |
| M0 | CI eval gate (fake provider) | 20/20 tasks, $0, 1260 tokens | [`evals/baseline.json`](evals/baseline.json) |
| M1 | Retrieval recall@5 (BM25 + local hash embedding) | 1.0 on 4 queries | [`evals/retrieval-recall.json`](evals/retrieval-recall.json) |
| M2 | Worker-kill chaos through the API | 20/20 runs resumed by a second worker, 0 lost or duplicated steps | [`evals/chaos-worker.json`](evals/chaos-worker.json) |
| M2 | Replay determinism | 20/20 recorded runs fold to identical state | [`evals/replay-determinism.json`](evals/replay-determinism.json) |
| M4 | Load (Apple M2, fake provider) | 100/100 runs, 4 workers, 68.16 runs/s, p50 616.7 ms | [`evals/load.json`](evals/load.json) |
| M4 | Sandbox warm start (Apple M2, Docker Desktop) | no-op tool call p50 229.6 ms warm vs 301.4 ms cold | [`evals/warm-start.json`](evals/warm-start.json) |
| M7 | RL pass@1, GRPO + LoRA | Seen families (50 tasks × 4 samples), 67.5% → 93.0%, gain +25.5 points (95% CI 15.5 to 36.5 points). Unseen families (30 tasks × 4 samples), 70.8% → 68.3%, gain -2.5 points (95% CI -12.5 to 6.7 points) | [`evals/rl/m7b/summary.json`](evals/rl/m7b/summary.json) |
| M7 | Adapter served by vLLM through the router | seen 62.5% → 94.0%, unseen 67.5% → 74.2%; tool call not structured | [`evals/rl/m7b/vllm-eval.json`](evals/rl/m7b/vllm-eval.json), [`vllm-run.json`](evals/rl/m7b/vllm-run.json) |
| M8 | Load (AWS t3.large, fake provider) | 100/100 runs, 4 workers, 13.36 runs/s, p50 5006.6 ms | [`evals/deploy/m8b-load.json`](evals/deploy/m8b-load.json) |
| M8 | Live GitHub triage | 3/3 planted issues triaged live on one test repo ([#1](https://github.com/VijayChamakuri/conductor-sandbox/issues/1), [#2](https://github.com/VijayChamakuri/conductor-sandbox/issues/2), [#3](https://github.com/VijayChamakuri/conductor-sandbox/issues/3)); 0.00551400 USD model spend over all 8 runs | [`evals/deploy/m8b-report.json`](evals/deploy/m8b-report.json) |

## Architecture

```mermaid
flowchart LR
  CLI["CLI"] --> API
  GH["GitHub App"] -->|webhook| API
  MCPS["MCP server mode"] --> API
  Eval["Eval runner"] -->|in-process loop, not the API| PG
  subgraph AWS["Terraform on AWS: one EC2 node + S3"]
    API["API + orchestrator (TypeScript)"] -->|runs, events, jobs| PG[("Postgres: event log, job queue, pgvector")]
    Worker["Python workers"] -->|claim with SKIP LOCKED, append events| PG
    Worker --> Router["Model router: Anthropic, OpenAI, Gemini, OpenAI-compatible"]
    Worker --> Sandbox["Sandbox manager: Docker/gVisor, egress allowlist, warm pool; shell, file edit, HTTP, browser"]
    Worker --> MCPC["MCP client: stdio tools, outside the sandbox"]
    Worker --> Retrieval["Hybrid code retrieval: BM25 + pgvector"] --> PG
    API --> OTel["OpenTelemetry Collector"]
    Worker --> OTel
    OTel --> Grafana["Tempo, Prometheus, Grafana"]
    PG --> Viewer["Trace viewer (Next.js) with run diffs"]
    PG --> Export["Parquet export"] --> S3[("Trajectory store: Parquet on S3")]
  end
  GRPO["GRPO trainer (LoRA)"] -->|episodes| PG
  GRPO --> VLLM["vLLM-served checkpoint"] -->|openai_compat| Router
```

![Grafana dashboard](docs/img/grafana-dashboard.png)

The dashboard shows fake-provider demo data.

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

## Status

| Milestone | Done |
| --- | --- |
| M0 | Event-sourced loop on Postgres, response cache, budgets, Docker sandbox, fake-provider eval gate (`v0.1.0`) |
| M1 | Eval suites, paired bootstrap CI, flake reruns, hybrid retrieval |
| M2 | TypeScript API and orchestrator, Python workers on a `SKIP LOCKED` queue, contract and property tests |
| M3 | Model router: four adapters, structured output, retries, pre-call budget check, MCP server mode |
| M4 | gVisor runtime, egress allowlist proxy, warm pool, browser tool |
| M5 | OpenTelemetry to Tempo, Prometheus, and Grafana; run diffs |
| M6 | SWE-bench Lite harness and two graded campaigns (`v0.2.0`) |
| M7 | RL gym, GRPO + LoRA run on one GPU, vLLM serving check |
| M8 | Terraform deploy to one EC2 node, GitHub App, playground, live window, teardown |
| M9 | This README, the [docs site](https://vijaychamakuri.github.io/conductor/), ADR cleanup, `v0.3.0` |

[CHANGELOG.md](CHANGELOG.md) lists changes by release, and [docs/adr](docs/adr/README.md) records the design decisions.

## Limits

- Live triage ran on one test repo with 3 planted bugs, not the 3 to 5 open-source repositories originally planned.
- RL showed no transfer to unseen task families.
- Agentic tool use with the RL adapter is not verified.
- SWE-bench is 20 instances, so the CIs are wide, and those runs predate PR #16.
- Firecracker was dropped; gVisor is verified only in CI.
- The Grafana screenshot is fake-provider data.
- The AWS load test used the fake provider.

## License

Apache-2.0. Copyright 2026 Vijay Chamakuri.
