# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-05

First release candidate. The version in `pyproject.toml` and `src/conductor/__init__.py` is `0.1.0`. This changelog does not create a git tag. If the tag is applied on a later day, change the date above to that day.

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
