# Conductor v0.1.0

Draft. Do not tag and do not publish a GitHub release until Vijay approves. The version is already `0.1.0` in `pyproject.toml` and `src/conductor/__init__.py`. If the tag lands on a day other than 2026-12-05, change that date in `CHANGELOG.md` before you publish.

## What this is

Conductor is a durable agent runtime. The run is an append-only event log in Postgres. A killed process resumes from the last committed step. Tool calls go through one executor, local by default or in a Docker sandbox. A response cache and four budget caps are on so a small API balance cannot disappear into a loop. Providers are Anthropic, OpenAI-compatible endpoints (OpenAI, Groq, Ollama, Gemini), and a fake scripted provider used by tests and CI.

## What is in 0.1.0

- Crash-safe loop, idempotent tool observations, and `conductor run`, `show`, and `resume`.
- Response cache and default caps: `$0.05`, 50000 billed tokens, 120 seconds of active time, 8 model calls. The default model is `claude-haiku-5-5` with thinking disabled.
- Docker sandbox and 20 checker-scored tasks.
- Eval regression gate on the fake provider. It does not call a paid model.
- One recorded Anthropic run: 20/20, k=1, Docker, `--no-cache`, billed USD 0.01015880, 81164 model tokens. Details and the limits of that number are in `BENCHMARKS.md`. A k=3 run is planned and is not in this release.
- A demo script. The recorded take is 1:51: https://github.com/user-attachments/assets/f2425e95-93c4-47a7-a371-5d8ec8a27b55

## What is not in 0.1.0

- A TypeScript API. `viewer/` only reads Postgres for its own pages. `conductor show` still prints the timeline.
- A k=3 measurement.
- A git tag. That waits for review.

## Tag and publish after approval

Run these from a clean `main` that contains the merged pull request. They create the tag and the GitHub release. They are not part of the pull request.

```zsh
git checkout main
git pull origin main
git tag -a v0.1.0 -m "Conductor v0.1.0"
git push origin v0.1.0
gh release create v0.1.0 --title "Conductor v0.1.0" --notes-file docs/release-notes-v0.1.0.md
```

Confirm `git status` is clean before `git tag`. The release notes file still says "Draft" at the top; delete that line when you publish, or leave it and edit the release text on GitHub.
