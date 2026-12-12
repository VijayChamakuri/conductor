# Conductor

Durable Postgres-backed runtime for AI agents with sandboxed tool execution, a SWE-bench eval harness, and a GRPO RL gym.

## Results

- **SWE-bench Lite (`claude-haiku-5-5`):** 53.3% mean pass@1 (95% CI [33.3%, 71.7%], 32/60 solved, n = 60 attempts across 20 pinned instances × 3 seeds), total cost $0.30956090; graded by the official SWE-bench harness on GitHub Actions x86, sequential generation in a Docker sandbox without repo test dependencies, single-model measurement with no baseline beaten ([`evals/swebench-lite-20.json`](evals/swebench-lite-20.json)).
- **RL post-training (GRPO + LoRA):** Seen families (50 tasks × 4 samples), 67.5% → 93.0%, gain +25.5 points (95% CI 15.5 to 36.5 points) over the `Qwen/Qwen2.5-Coder-1.5B-Instruct` base model; 200 training steps on Lambda Cloud 1x NVIDIA RTX A6000 48 GB, sequential scoring in Docker ([`evals/rl/m7b/summary.json`](evals/rl/m7b/summary.json), [`eval.json`](evals/rl/m7b/eval.json), [`run.json`](evals/rl/m7b/run.json)).
- **AWS load test:** 100/100 runs completed (0 failed, 0 lost steps, 0 duplicated steps), 13.36 runs/s, latency p50 5006.6 ms, p95 6180.9 ms, 7.483 s wall; single-node measurement with no external baseline on Linux x86_64 (`Intel(R) Xeon(R) Platinum 8259CL CPU @ 2.50GHz`, 2 cores), 4 workers × 1 concurrency, fake provider, local sandbox ([`evals/deploy/m8b-load.json`](evals/deploy/m8b-load.json)).

Full tables, unseen-family RL results, caveats, and additional committed measurements are in [BENCHMARKS.md](BENCHMARKS.md) and [docs/benchmarks.md](docs/benchmarks.md).

## Quickstart

Requires [uv](https://docs.astral.sh/uv/) and Docker. No API key is needed: the fake provider is scripted and costs nothing.

```zsh
git clone https://github.com/VijayChamakuri/conductor.git
cd conductor
uv sync --all-groups
docker compose up -d --wait
uv run conductor run "Create hello.txt" --provider fake --model fake-model --direct
```

The last command drives the run in-process and prints its event log. To go through the TypeScript API and a worker instead:

```zsh
docker compose --profile api up -d --wait
uv run conductor worker --id w1
```

In a second terminal:

```zsh
uv run conductor run "Create hello.txt" --provider fake --model fake-model
```

Recorded demo: [walkthrough video](https://github.com/user-attachments/assets/f2425e95-93c4-47a7-a371-5d8ec8a27b55) · [Docs site](https://vijaychamakuri.github.io/conductor/)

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

How durability works:

- **The log is the state.** A run is an append-only event log, and every decision starts by folding it. A model response is cached before its event is written, and each tool call has an idempotency key, so a resumed run neither pays twice nor applies a committed step twice ([ADR 0001](docs/adr/0001-event-sourcing-on-postgres.md), [ADR 0003](docs/adr/0003-idempotency-keys.md)).
- **Jobs are resumable.** Jobs are leased from Postgres, and an expired lease is requeued for another worker ([ADR 0011](docs/adr/0011-typescript-api-python-workers.md)).
- **Provider limits don't fail a run.** Provider errors are retried with backoff, and a run that hits a daily quota pauses until the quota resets ([ADR 0012](docs/adr/0012-model-router.md), [docs/swebench.md](docs/swebench.md)).

## Documentation

- [Usage, CLI, providers, and budgets](docs/usage.md)
- [SWE-bench Lite reproduction guide](docs/swebench.md) and [per-model results](docs/benchmarks.md)
- [RL gym and GRPO training](docs/rl.md)
- [Single-node AWS deploy](docs/deploy.md)
- [Architecture decision records](docs/adr/README.md), [CHANGELOG.md](CHANGELOG.md), and [CONTRIBUTING.md](CONTRIBUTING.md)

## License

Apache-2.0. See [LICENSE](LICENSE).
