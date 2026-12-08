# Conductor v0.3.0

Draft. Do not tag and do not publish a GitHub release until Vijay approves. The version is `0.3.0` in `pyproject.toml`, `src/conductor/__init__.py`, `api/package.json`, and `viewer/package.json`.

## What is in 0.3.0

- RL gym (M7): GRPO + LoRA on `Qwen/Qwen2.5-Coder-1.5B-Instruct`. Seen families 67.5% → 93.0% (+25.5 points, 95% CI 15.5 to 36.5); unseen families 70.8% → 68.3% (-2.5 points, 95% CI -12.5 to 6.7) (`evals/rl/m7b/summary.json`). The adapter serves through vLLM and the router (`evals/rl/m7b/vllm-eval.json`).
- Deploy (M8): Terraform for one EC2 node with gVisor sandboxes, API token auth, a daily spend cap, a GitHub App, a playground, and S3 trajectory export. The live window triaged 3/3 planted issues on one test repo for 0.00551400 USD of model spend over 8 runs (`evals/deploy/m8b-report.json`). AWS load test: 100/100 fake-provider runs, 13.36 runs/s (`evals/deploy/m8b-load.json`).
- Final write-up (M9): README results for every milestone, the docs site, and the ADR index.

## What is not in 0.3.0

- Transfer to unseen RL task families, and agentic tool use with the RL adapter.
- Triage on 3 to 5 open-source repositories. The live window used one test repo with bugs we planted.
- A git tag. That waits for review.

## Tag and publish after approval

```zsh
git checkout main
git pull origin main
git tag -a v0.3.0 -m "Conductor v0.3.0"
git push origin v0.3.0
gh release create v0.3.0 --title "Conductor v0.3.0" --notes-file docs/release-notes-v0.3.0.md
```
