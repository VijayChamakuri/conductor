# Deploy on one EC2 node

Milestone 8 runs Conductor on one AWS EC2 instance: the API and orchestrator, a worker, Postgres, the viewer's playground, the observability stack, and Caddy in front with automatic HTTPS. A GitHub App triages issues on one test repo, the playground takes tasks from signed-in users, and `/leaderboard` serves the published results. The design and its trade-offs are in [ADR 0018](adr/0018-single-node-ec2-deploy.md). The GitHub App is in [github-app.md](github-app.md).

Milestone 8a (this runbook, the Terraform, and the code) was built and tested for $0: nothing was applied and no AWS call was made. Milestone 8b is `scripts/deploy.sh`, the installs, a live window, and `scripts/teardown.sh`. Its results are in [M8b results](#m8b-results).

## What runs where

```text
internet ──► :80/:443 Caddy ──► /github/webhook, /playground/api/*, /api/*  ──► api (token on /api/*)
                            ──► /playground*, /_next/*                       ──► viewer (playground pages only)
                            ──► /leaderboard                                 ──► site/leaderboard (static)
compose network only:  postgres, api, worker (+ gVisor sandboxes), viewer, otel-collector, tempo, prometheus, grafana
```

- One `t3.large` (standard CPU credits), Ubuntu 24.04 LTS, a 40 GB encrypted gp3 root volume, IMDSv2 only, and an Elastic IP. The default VPC. No load balancer, no NAT gateway.
- Security group: 80 and 443 from anywhere, 22 only from `ssh_cidr`, which has no default and cannot be `/0`.
- A private S3 bucket for trajectory exports: public access blocked, SSE-S3, versioned, noncurrent versions expire after 30 days, TLS only.
- The instance role can read and write that bucket and read SSM parameters under `/conductor/`. Nothing else.
- Daily EBS snapshots of the root volume, 7 kept, by Data Lifecycle Manager.
- An AWS Budgets email alert at 20, 50, and 80 USD of actual monthly spend before credits, so the alerts fire even while credits pay the bill. The budget covers the whole account.
- Terraform state is local (`infra/terraform/terraform.tfstate`, gitignored).

## Cost estimate

This is an **estimate** from us-east-2 on-demand list prices, not a measurement or a bill. Check the AWS pricing pages before you apply. A month is 730 hours. Snapshots are incremental, so one full copy of the 40 GB volume is an upper bound. `scripts/deploy.sh` prints the same table for your `terraform.tfvars` (`scripts/deploy_cost.py`).

| Item | Price used | Arithmetic for a 5-day window (120 h) | USD |
| --- | --- | --- | --- |
| EC2 t3.large | 0.0832 USD per hour | 0.0832 × 120 | 9.98 |
| EBS gp3 40 GB | 0.08 USD per GB-month | 0.08 × 40 × 120 / 730 | 0.53 |
| Public IPv4 | 0.005 USD per hour | 0.005 × 120 | 0.60 |
| Snapshots, at most 40 GB | 0.05 USD per GB-month | 0.05 × 40 × 120 / 730 | 0.33 |
| **Total (estimate)** | | | **11.44** |

The `live_window_days` default is 14 (336 h): the same prices give 27.96 + 1.47 + 1.68 + 0.92 = 32.03 USD. Set `live_window_days` in `terraform.tfvars` to match your window.

Not included: S3 storage and requests, data transfer, SSM, and model API spend. Model spend is capped separately: `CONDUCTOR_DAILY_SPEND_CAP_USD` (default 1.00 USD per UTC day across every run on the node), 0.05 USD per triage or playground run, 10 triage runs per repository per day, and 5 playground runs per user per day.

## Prerequisites

- An AWS account on a paid plan (the free plan cannot create these resources), and an AWS CLI profile for it with permission to create EC2, S3, IAM, DLM, Budgets, and SSM resources.
- Terraform 1.9 or newer (`brew install hashicorp/tap/terraform` on a Mac).
- An SSH key pair. Your public IP for `ssh_cidr`.
- For the GitHub App and GitHub sign-in: see [github-app.md](github-app.md).

## SSM parameters

Every secret is a SecureString parameter under `/conductor/`, read by `ops/deploy/start.sh` at each start. None is in the repository, the Terraform state, or the user data.

| Parameter | Required | Used by |
| --- | --- | --- |
| `/conductor/api-token` | yes | API bearer token for `/api/*` (CLI: `CONDUCTOR_API_TOKEN`) |
| `/conductor/postgres-password` | yes | Postgres, on its first start |
| `/conductor/anthropic-api-key` | yes | the worker's model calls |
| `/conductor/github-app-private-key` | for the App | GitHub App JWTs (multi-line PEM) |
| `/conductor/github-webhook-secret` | for the App | webhook signature check |
| `/conductor/github-oauth-client-secret` | for `playground_auth = "github"` | GitHub sign-in |
| `/conductor/playground-invite-codes` | for `playground_auth = "invite"` | comma-separated codes, each 24+ characters |

Create them once, before the first deploy. The values are read from your shell, so they do not land in the command history file. Replace the ALL_CAPS names.

```zsh
aws ssm put-parameter --profile AWS_PROFILE --region us-east-2 --name /conductor/api-token --type SecureString --value "$(openssl rand -hex 32)"
aws ssm put-parameter --profile AWS_PROFILE --region us-east-2 --name /conductor/postgres-password --type SecureString --value "$(openssl rand -hex 24)"
aws ssm put-parameter --profile AWS_PROFILE --region us-east-2 --name /conductor/anthropic-api-key --type SecureString --value "$ANTHROPIC_API_KEY"
aws ssm put-parameter --profile AWS_PROFILE --region us-east-2 --name /conductor/github-app-private-key --type SecureString --value "file://PATH_TO_APP_PRIVATE_KEY.pem"
aws ssm put-parameter --profile AWS_PROFILE --region us-east-2 --name /conductor/github-webhook-secret --type SecureString --value "$(openssl rand -hex 32)"
aws ssm put-parameter --profile AWS_PROFILE --region us-east-2 --name /conductor/playground-invite-codes --type SecureString --value "INVITE_CODE_1,INVITE_CODE_2"
```

Each invite code must be at least 24 characters; the API refuses to start in invite mode with an empty list or a shorter code. Generate one code per invited person with:

```zsh
openssl rand -hex 16
```

Non-secret settings (repositories, App id, dry run, playground mode, daily cap) are Terraform variables and land in `/etc/conductor/config.env` on the node.

**Warning:** these are rendered into the instance user data, and `user_data_replace_on_change = true`. Changing `repo_url`, `git_ref`, `region`, `site_address`, `github_app_id`, `github_repos`, `github_dry_run`, `playground_auth`, `github_oauth_client_id`, or `daily_spend_cap_usd` and applying again replaces the instance and deletes the node's data, Postgres included. During a live window, change them on the node in `/etc/conductor/config.env` and restart the service instead (for dry run, use `ops/deploy/set-dry-run.sh`).

## Deploy (M8b, costs money)

```zsh
cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars
```

Fill in `ssh_cidr`, `ssh_public_key`, and `budget_email`, and the GitHub settings if you use the App. Then:

```zsh
AWS_PROFILE=YOUR_PROFILE scripts/deploy.sh
```

It checks the tools and the required SSM parameters, prints the cost estimate, runs `terraform init` and `terraform plan`, and applies only after you type `yes`. cloud-init then installs Docker and gVisor's `runsc`, registers runsc as a Docker runtime, installs the AWS CLI, builds the sandbox image, and starts `conductor.service`. Follow it:

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP sudo tail -f /var/log/conductor-bootstrap.log
```

Every sandbox on the node runs under gVisor (`CONDUCTOR_SANDBOX_RUNTIME=gvisor`).

## Verify

`terraform output` prints `site_url`, `public_ip`, `bucket_name`, and the SSH commands.

```zsh
curl -fsS https://SITE_ADDRESS/leaderboard/ | head
```

```zsh
curl -s -o /dev/null -w '%{http_code}\n' https://SITE_ADDRESS/api/runs
```

That prints `401`. With the token it lists runs:

```zsh
CONDUCTOR_API_URL=https://SITE_ADDRESS/api CONDUCTOR_API_TOKEN=API_TOKEN uv run conductor run "Create hello.txt" --provider fake --model fake-model
```

Grafana and the full viewer are not public. Reach them over SSH:

```zsh
ssh -i SSH_KEY_PATH -N -L 3001:172.30.0.30:3000 ubuntu@PUBLIC_IP
```

Then open http://127.0.0.1:3001. For the full viewer use `-L 3000:172.30.0.20:3000` and http://127.0.0.1:3000.

The cloud load test (fake provider, $0). Run it before opening the App and the playground: it needs an empty queue, so stop the node's own worker first and start it again after.

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP sudo /opt/conductor/ops/deploy/compose.sh stop worker
```

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP sudo /opt/conductor/ops/deploy/compose.sh run --rm --no-deps worker python -m conductor bench load --runs 100 --workers 4 --output /srv/conductor/workspaces/export/load.json
```

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP sudo /opt/conductor/ops/deploy/compose.sh start worker
```

The M8b report, any time during the window:

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP sudo docker exec conductor-worker-1 python -m conductor deploy report --load-json /srv/conductor/workspaces/export/load.json --output /srv/conductor/workspaces/export/deploy-report.json
```

It counts issues received, runs started, repros attempted and succeeded, comments posted, total and per-run cost, and p50 and p95 run latency, and copies the load test's headline numbers. Every number comes from Postgres or the load JSON.

## Teardown

```zsh
AWS_PROFILE=YOUR_PROFILE SSH_KEY=SSH_KEY_PATH scripts/teardown.sh
```

`SSH_KEY` defaults to `~/.ssh/conductor_aws`. It exports every trajectory to `s3://BUCKET/trajectories` (content-hash keys, so a rerun uploads nothing new), writes the deploy report, downloads both to `results/m8b-STAMP/`, and asks you to type `destroy`. Then it lets Terraform delete the versioned bucket, runs `terraform destroy` (which asks again), and offers to delete the snapshots the daily policy took.

## M8b results

The live window ran on Dec 8 2026 on one t3.large in us-east-2, with the GitHub App installed on one test repo, `VijayChamakuri/conductor-sandbox`, which had 3 planted issues: a crash, a silent wrong output, and a mutable default argument. Raw data: [`evals/deploy/m8b-report.json`](../evals/deploy/m8b-report.json) and [`evals/deploy/m8b-load.json`](../evals/deploy/m8b-load.json).

- Live triage runs `7f2b5057-79d9-48a2-ac68-7215ec3f7e4d`, `f7270f66-84e4-41df-a6ee-bf459a390c9a`, and `7a89bcff-032d-4ed8-841f-54d9af300db5` each found the root cause, reproduced it, and posted a comment (`comments_posted`: 3).
- Playground run `2d3e488f-80dd-4268-87c4-b24dff21c44d`, through GitHub sign-in, completed for 0.00046270 USD.
- The report counts 8 runs, not 3: 7 GitHub runs (`runs_started`: 7, of which 4 were dry-run retriages, `comments_dry_run`: 4) plus 1 playground run. 7 completed and 1 failed. Across all 7 GitHub runs, `repros_attempted` and `repros_succeeded` are both 4.
- Run latency over the 8 runs: p50 8.111 s, p95 9.858 s. Total model spend: 0.00551400 USD (mean 0.00068925 USD per run). The AWS bill is not in the report.
- Load test (fake provider, local sandbox, 2 vCPUs): 100/100 runs completed with 4 workers, 0 failed, 0 lost and 0 duplicated steps, 13.36 runs/s, latency p50 5006.6 ms and p95 6180.9 ms.

Limits: one test repo, not the 3 to 5 open-source repositories originally planned; the planted bugs were written by us; and the reproduction command for issue #2 did not include the clone. The triage prompt now requires a self-contained command that starts with the clone.

## Update the running node

The node pulls `git_ref` once at bootstrap. To roll out new code without Terraform, pull, rebuild the sandbox image as `ops/deploy/bootstrap.sh` does, and restart (the restart rebuilds the other images):

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP 'sudo git -C /opt/conductor pull'
```

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP 'sudo docker build -t conductor-sandbox:local /opt/conductor/docker'
```

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP 'sudo systemctl restart conductor'
```

## Operating notes

- Rotate a secret: update the SSM parameter, then `ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP sudo systemctl restart conductor`.
- The worker container mounts the Docker socket to start sandboxes, so it is root on the node. ADR 0018 explains why this is accepted on a single node.
- Postgres has no published port. Use `sudo docker exec -it conductor-postgres-1 psql -U conductor` on the node.
