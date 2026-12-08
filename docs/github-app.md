# GitHub App: issue triage

The Conductor GitHub App triages new issues on a short list of repositories. For each accepted event it starts one run that clones the repository read-only into a gVisor sandbox, tries a minimal reproduction, and answers with a structured report. One comment on the issue carries the findings and the run id. Dry run is on by default: the comment is rendered and stored, not posted. The design is in [ADR 0018](adr/0018-single-node-ec2-deploy.md). The node it runs on is in [deploy.md](deploy.md).

Milestone 8a built and tested the App against recorded webhook payloads and a mocked GitHub API. No real App is registered yet; that is part of milestone 8b.

## What it does

| Event | Condition | Result |
| --- | --- | --- |
| `issues` `opened` | repository in `CONDUCTOR_GITHUB_REPOS`, sender not a bot | one triage run |
| `issue_comment` `created` | first line is exactly `/conductor triage`, author has write, maintain, or admin access (checked through the installation) | one triage run |
| anything on a pull request | | ignored |
| a bot sender (`type: Bot` or a `[bot]` login) | | ignored |
| a repository not in the list | | ignored |
| any other event | | ignored |

Every delivery is stored once by its `X-GitHub-Delivery` id, so a redelivery is a no-op. A request without a valid `X-Hub-Signature-256` for the webhook secret is rejected with 401 and not stored.

## Permissions

`docs/github-app/manifest.json` asks for exactly:

- Issues: read and write (read the issue, write one comment)
- Contents: read
- Metadata: read

It subscribes to `issues` and `issue_comment`. Nothing else: the App cannot push, open pull requests, or change settings. The triage sandbox has no GitHub credential at all; it clones public repositories over HTTPS through the egress proxy, which allows only `github.com` and `codeload.github.com`.

## Limits

- 10 triage runs per repository per UTC day (`CONDUCTOR_GITHUB_REPO_DAILY_LIMIT`). Further events that day are stored as `ignored:repo_daily_limit`.
- 0.05 USD per run (`CONDUCTOR_GITHUB_RUN_MAX_USD`), 12 model steps, 300 seconds.
- The node-wide daily spend cap (`CONDUCTOR_DAILY_SPEND_CAP_USD`, default 1.00 USD) applies on top.

## The comment

The run's final answer must match `schemas/github/triage_report.json`: a summary, whether a reproduction was attempted and succeeded, the command, and details. The comment is rendered from those fields only. @-mentions in the model's text are neutralized so the App cannot ping anyone. A run that fails or hits a budget gets a short "could not finish" comment with the reason. Each accepted delivery gets at most one comment: the row moves to `posting` before the GitHub call, so a crash cannot post twice.

The issue text is untrusted input. The task prompt quotes it as data and tells the model it is not instructions, and the worst a prompt injection can do is shape the one comment, within the schema's length limits.

## Register (M8b)

1. On GitHub, open Settings, Developer settings, GitHub Apps, New GitHub App, and fill it in from `docs/github-app/manifest.json`, with `PUBLIC_HOST` replaced by the node's `site_url` host. Set a webhook secret (`openssl rand -hex 32`).
2. Generate a private key and download the `.pem`.
3. Store both in SSM, as in [deploy.md](deploy.md#ssm-parameters): `/conductor/github-app-private-key` from the file, `/conductor/github-webhook-secret` from the secret. Delete the local `.pem` afterwards.
4. Set `github_app_id` and `github_repos` in `infra/terraform/terraform.tfvars`, keep `github_dry_run = true`, and deploy.
5. Install the App on the listed repositories only.

## Dry run, then live

With `github_dry_run = true` nothing is posted. Read the stored comments on the node:

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP 'sudo docker exec conductor-postgres-1 psql -U conductor -c "SELECT repo, issue_number, outcome, comment_state, left(comment_body, 200) FROM github_deliveries ORDER BY received_at DESC LIMIT 20"'
```

When they read well, turn dry run off on the node. Do not change `github_dry_run` and apply again: that replaces the instance and deletes its data ([deploy.md](deploy.md#ssm-parameters)).

```zsh
ssh -i SSH_KEY_PATH ubuntu@PUBLIC_IP 'sudo /opt/conductor/ops/deploy/set-dry-run.sh off'
```

`on` turns it back on. The script sets `CONDUCTOR_GITHUB_DRY_RUN` in `/etc/conductor/config.env` and restarts `conductor.service`.

## GitHub sign-in for the playground

`playground_auth = "github"` needs a separate GitHub OAuth App (not the GitHub App above) with the callback URL `https://PUBLIC_HOST/playground/api/login/github/callback`. Put its client id in `github_oauth_client_id` and its secret in `/conductor/github-oauth-client-secret`. It requests no scopes: only the public profile.

## Tests

`api/test/github.test.ts` drives the webhook with the payloads in `api/test/fixtures/github/` (shaped like GitHub's documented `issues` and `issue_comment` payloads) against a real Postgres and a mocked GitHub API: signatures, dedupe, every ignore rule, the write-access check, the daily limit, dry-run and posted comments, and the manifest's permissions.
