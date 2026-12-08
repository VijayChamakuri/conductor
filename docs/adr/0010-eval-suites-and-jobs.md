# ADR 0010: Eval suites, statistics, and a job row

## Status

Accepted. Extends [ADR 0007](0007-eval-methodology.md). `eval_jobs` is kept apart from `run_jobs` by [ADR 0011](0011-typescript-api-python-workers.md).

## Context

The 20-task gate compares a fake-provider run to `evals/baseline.json` and fails if any previously passing task drops. That is the right check for a deterministic script. It is the wrong check for a stochastic suite, where one failed attempt in twenty is often noise. The next suites (SWE-bench Lite, tau-style tools, repo triage) are data, not a second Python program. A later milestone moves the API and the orchestrator to TypeScript. Python workers should be able to pull a batch without that orchestrator existing yet.

## Decision

Tasks stay JSON under `evaldata/tasks/<id>/`. `suite` is `core` when omitted. `conductor eval run` still defaults to `core`, so the committed baseline is unchanged. `tau` and `triage` are opt-in.

`conductor eval compare` still fails on a task regression, a solved-count drop, or a ceiling, unless `--significance` is set. With that flag it fails only when a paired bootstrap 95% interval says the pass rate fell (the whole interval is below zero) or the per-task model cost rose (the whole interval is above zero). Ceilings still apply. `--rerun-failures N` runs a failed attempt again with a different cache salt. If the second try passes, the task is flaky.

Each attempt is also written as `results/<stamp>/<run_id>.json` with schema `conductor.eval.run/v1`. `results/` stays gitignored. A measured file that should be cited is copied under `evals/` on purpose.

SWE-bench Lite was a pinned list of 10 instance ids (Milestone 6 grew it to 20; see `docs/swebench.md`) from `princeton-nlp/SWE-bench_Lite` revision `6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2`, chosen with seed 1. CI does not clone those repos. It grades a local fixture with FAIL_TO_PASS and PASS_TO_PASS. `conductor swebench estimate` prints a Haiku dollar ceiling from character counts and the price table. It does not call a model. Upstream images are linux/amd64. An arm64 Mac uses `--fixture`, or `--allow-emulation` on a machine that can run amd64 containers.

Retrieval is BM25 plus a local hash embedding stored in pgvector. No embedding API. `conductor retrieval eval` prints recall@k on a labeled set in this repo.

`eval_jobs` is a table. A worker claims one queued row with `FOR UPDATE SKIP LOCKED`. The payload is `conductor.eval.job/v1` JSON: task id, suite, attempt, provider, model, sandbox. A TypeScript orchestrator can insert those rows later. This change does not run a worker loop and does not add a TypeScript process.

## Consequences

- The 20-task gate command is the same. New suites do not move its token ceiling.
- A significant-regression mode exists for suites that have variance. The fake core suite does not use it.
- Real SWE-bench pass rates are not in this change. The estimate is a ceiling, labeled as one.
