# ADR 0018 — Deploy on a single EC2 node

## Status

Accepted. Milestone 8a built and tested everything for $0. Milestone 8b ran it on Dec 8 2026 on one test repo, then tore it down: [results](../deploy.md#m8b-results).

## Context

Milestone 8 runs Conductor in public for a short live window (14 days planned): a GitHub App on a few repositories, a playground, and a leaderboard. The runtime needs Docker and gVisor on the host, because every tool call runs in a fresh sandbox container (ADR 0013). The whole stack (Postgres, the API, workers, the viewer, the observability stack) already runs under docker compose. The budget is small, and any paid step needs a written estimate first.

## Decision

**One EC2 instance runs the existing compose stack.** A `t3.large` (standard CPU credits, so running out of credits slows the node instead of billing surplus credits), Ubuntu 24.04 LTS, a 40 GB encrypted gp3 root volume, IMDSv2 only, an Elastic IP, in the default VPC. `docker-compose.prod.yml` adds a worker, the viewer, and Caddy to `docker-compose.yml`, and removes every published port except Caddy's 80 and 443.

- **Not Fargate or ECS.** Sandboxes are containers started by the worker, under gVisor's `runsc` runtime. That needs a Docker daemon with runsc registered, which Fargate does not offer and ECS on EC2 would only wrap. The same compose file that runs on the Mac and in CI runs on the node.
- **No ALB and no NAT gateway.** Each costs more per hour than the rest of the network, and one node needs neither: Caddy terminates TLS with automatic certificates (for a domain, or `PUBLIC_IP.sslip.io` when there is none), and the node has a public address.
- **Local Terraform state.** One operator, one short-lived stack. A remote backend (an S3 bucket and a lock table) would be more infrastructure to create and destroy than the stack itself. The state file is gitignored.
- **Secrets from SSM Parameter Store.** SecureString parameters under `/conductor/`, read with the instance role by `ops/deploy/start.sh` on every start, written to a root-only tmpfs, and handed to containers. They are never in the repository, the user data, or the Terraform state.
- **Least privilege.** The instance role reads and writes one bucket and reads `/conductor/*` parameters. SSH is open only to one CIDR, which has no default and cannot be `/0`. Grafana and the full viewer have no public route; an SSH tunnel reaches them by fixed addresses on the compose network.
- **Guards before features.** The API requires a bearer token (`CONDUCTOR_API_TOKEN`) on every route except the webhook (HMAC-signed) and the playground (its own sessions). A node-wide daily spend cap (`CONDUCTOR_DAILY_SPEND_CAP_USD`, default 1.00 USD) is checked before every uncached paid model call: the worker reserves the call's worst-case cost in `spend_ledger` under one advisory lock, so racing workers cannot both pass, and an unsettled reservation keeps counting (it fails closed). Over the cap a run ends with BudgetExceeded, reason `daily_spend_cap`. Per-run caps stay. The GitHub App has a per-repository daily limit and dry run on by default; the playground has a per-user daily limit and a 0.05 USD per-run cap.
- **Trajectories to S3** with content-hash keys: the export is a deterministic snapshot, so the same episodes give the same key and a rerun uploads nothing.
- **The leaderboard is a static page** built from committed eval JSON (`scripts/leaderboard.py`), so the public numbers are exactly the published ones.

## Consequences

- One node is one failure domain. Postgres lives on it; daily EBS snapshots (7 kept) and the S3 export at teardown are the backups. That fits a 14-day window, not a service with an uptime promise.
- The worker container mounts the Docker socket to start sandboxes, which makes it root on the node. The sandboxes themselves run under gVisor with no capabilities, no credentials, and egress only through the allowlist proxy. Splitting the worker from the Docker daemon would need a second host or a socket proxy; on one node it buys little.
- IMDS hop limit 2 lets containers reach the instance metadata service, so the worker can use the instance role to write S3 exports. The cost: any container on the node (api, viewer, caddy) could obtain the same role, which reads the `/conductor/*` parameters and the trajectory bucket. Accepted on one node. A later hardening is a `DOCKER-USER` iptables rule that allows 169.254.169.254 only from the worker.
- The checkout and the workspace root are mounted into the worker at the same paths as on the host, because the worker hands those paths to Docker as bind sources.
- The budget alert covers the whole AWS account, not only these resources: tag-based budgets need cost allocation tags activated first.
- Kubernetes, multiple nodes, and remote state are out of scope. Moving to them would start from the same images.
