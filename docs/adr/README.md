# Architecture decision records

| ADR | Title | Status |
| --- | --- | --- |
| [0001](0001-event-sourcing-on-postgres.md) | Event sourcing on Postgres | Accepted. |
| [0002](0002-python-first.md) | Python first | Superseded by [ADR 0011](0011-typescript-api-python-workers.md). |
| [0003](0003-idempotency-keys.md) | Idempotency keys | Accepted. |
| [0004](0004-response-cache-and-budgets.md) | Response cache and budget defaults | Accepted. Extended by [ADR 0012](0012-model-router.md): pre-call budget check and no zero price for Gemini. |
| [0005](0005-pluggable-providers.md) | Pluggable providers | Accepted. Extended by [ADR 0012](0012-model-router.md). |
| [0006](0006-docker-sandbox.md) | Docker sandbox, local by default | Accepted. Extended by [ADR 0013](0013-sandbox.md). |
| [0007](0007-eval-methodology.md) | Eval methodology | Accepted. Extended by [ADR 0010](0010-eval-suites-and-jobs.md). |
| [0008](0008-mcp-client.md) | MCP client, stdio first | Accepted. |
| [0009](0009-opentelemetry.md) | OpenTelemetry, off by default | Accepted. Extended by [ADR 0014](0014-observability.md), which replaces the Jaeger profile. |
| [0010](0010-eval-suites-and-jobs.md) | Eval suites, statistics, and a job row | Accepted. Extends [ADR 0007](0007-eval-methodology.md). `eval_jobs` is kept apart from `run_jobs` by [ADR 0011](0011-typescript-api-python-workers.md). |
| [0011](0011-typescript-api-python-workers.md) | TypeScript API and orchestrator, Python workers, Postgres as the queue | Accepted. Supersedes [ADR 0002](0002-python-first.md). Extended by [ADR 0018](0018-single-node-ec2-deploy.md) (API token auth). |
| [0012](0012-model-router.md) | Model router | Accepted. Extends [ADR 0005](0005-pluggable-providers.md) (amends its fallback) and [ADR 0004](0004-response-cache-and-budgets.md) (pre-call budget check, no invented prices). |
| [0013](0013-sandbox.md) | Sandbox: runtime, limits, egress allowlist, warm pool, browser | Accepted. Extends [ADR 0006](0006-docker-sandbox.md). |
| [0014](0014-observability.md) | Observability with Tempo, Prometheus, and Grafana | Accepted. Extends [ADR 0009](0009-opentelemetry.md) and replaces its Jaeger profile. |
| [0015](0015-rl-gym.md) | RL gym: generated code-fix tasks, a verifiable reward, GRPO + LoRA | Accepted. Milestone 7a built the pipeline and verified it with a tiny model at $0. [ADR 0016](0016-m7b-results.md) records the Milestone 7b GPU results and [ADR 0017](0017-vllm-serving-check.md) the vLLM serving check. |
| [0016](0016-m7b-results.md) | Report M7b results by task family exposure | Accepted. Records the results of [ADR 0015](0015-rl-gym.md); [ADR 0017](0017-vllm-serving-check.md) checks the same adapter under vLLM. |
| [0017](0017-vllm-serving-check.md) | vLLM serving check for the M7b adapter | Accepted. Follows [ADR 0016](0016-m7b-results.md). |
| [0018](0018-single-node-ec2-deploy.md) | Deploy on a single EC2 node | Accepted. Milestone 8a built and tested everything for $0. Milestone 8b ran it on Dec 8 2026 on one test repo, then tore it down: [results](../deploy.md#m8b-results). |
