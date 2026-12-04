# ADR 0007: Eval methodology

## Status

Accepted

## Context

A pass rate that a model writes about itself is not a measurement. The number we want later is: of these fixed tasks, how many did the agent finish, at what cost, and did a second attempt sometimes succeed when the first failed. That number has to be computed from the workspace and the event log, and a rerun of the same attempt must not spend the API balance again.

Caching every identical request is how Day 1 makes reruns free. If attempt 2 of a task is the same request as attempt 1, the cache returns attempt 1's answer and pass@k counts one sample k times.

## Decision

Tasks are data under `src/conductor/evaldata/tasks/<id>/`. Each directory has `task.json` (id, prompt, checker, fixture list, optional fixture server) and, for the harness test only, `gold.json`. Fixture files are copied into the run workspace. `gold.json` is not.

A task with a fixture server gets a URL written to `fixture_url.txt` before the model runs. On the local executor that URL is `127.0.0.1` on a port the host picked. On the Docker executor the fixture is a container on an internal network and the URL is `http://127.0.0.1:8080` inside that container's network namespace (ADR 0006). Tool containers share the namespace for the attempt. Tasks without a fixture server stay on `--network none`.

A checker is a small deterministic program: file contents, substrings, or `python -m unittest` on a fixture test. The eval never asks a model whether a task passed.

`pass@k` is the unbiased estimator `1 - comb(n - c, k) / comb(n, k)` with `n` attempts and `c` successes. It is reported only when a task actually recorded at least `k` attempts. pass@1 is that estimator at k=1, which is `c / n`. A task is flaky when `n > 1` and some attempts passed and some failed. Cost per solved task is the total estimated spend divided by the number of tasks with at least one success. If none were solved, that field is null rather than a made-up rate.

Each attempt sets `cache_salt` to `<task id>:<attempt index>` and the salt is part of the response-cache key. Attempt 1 does not reuse attempt 0. Running the eval again with the same salts is a cache hit, so a rerun of the same samples is free. The choice is distinct keys, not a cache bypass: a bypass would make every rerun bill the provider, including the rerun you do after a crash.

The per-run budget caps still apply. A separate eval cap (`CONDUCTOR_EVAL_MAX_DOLLARS`, default `$2`) is checked before an attempt starts. The default sits under a `$5` balance even if every run also hits its own `$0.05` cap at k=3 (20 × 3 × $0.05 = $3, and the eval cap stops at $2). Concurrency defaults to 1 so the cap is exact. Higher concurrency can finish attempts that were already started.

`conductor eval report` prints a markdown table from a result JSON file. `BENCHMARKS.md` stays empty of scores until someone pastes a table from a run they actually executed.

## Consequences

- CI runs the harness with the fake provider on `write-hello`, and pytest runs every task against its gold script. Neither needs an API key.
- A published score is a file under `results/` plus a human paste into `BENCHMARKS.md`. The repository does not ship a score.
- Gold scripts are a test of the checkers. They are not a baseline model.
