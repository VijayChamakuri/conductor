# Benchmarks

This file records runs that were actually executed. It is not a leaderboard, and it is not the CI gate. CI compares a fake-provider run with [evals/baseline.json](evals/baseline.json). The numbers below are one Anthropic run.

## Run

| | |
| --- | --- |
| When | 2026-12-04, results file `results/eval-20261204T082748Z.json` (gitignored; this page is the record) |
| Where | Vijay Chamakuri's Mac |
| Commit | `5561a89` (`State exact file bytes, including trailing newlines, in task prompts.`) |
| Provider | `anthropic` |
| Model | `claude-haiku-5-5` |
| Sandbox | `docker` |
| k | 1 |
| Cache | `--no-cache`, 0 cached attempts |
| Solved | 20/20 |
| Mean pass@1 | 1.000 |
| Billed USD | 0.01015880 |
| Cost per solved task USD | 0.00050794 |
| Model tokens | 81164 |

`5561a89` is on the Day 2 branch. It was squash-merged to `main` as `06eadfa`. The runtime and the task files at `5561a89` match `main`; the only later commit on `main` adds the Cloud Agent environment file, which this run did not use.

## Per task

Successes, model USD, model tokens, wall-clock seconds. pass@1 is 1.000 on every row because each task had one attempt and it passed. Cost per solved task is the billed total divided by 20.

| task | successes | model USD | tokens | wall s |
| --- | ---: | ---: | ---: | ---: |
| append-line | 1/1 | 0.00052270 | 4239 | 3.226 |
| copy-note | 1/1 | 0.00054730 | 4325 | 4.267 |
| count-lines | 1/1 | 0.00074900 | 5958 | 5.921 |
| fix-add | 1/1 | 0.00065510 | 4915 | 4.663 |
| fix-reverse | 1/1 | 0.00066970 | 4973 | 4.373 |
| fix-slice | 1/1 | 0.00069350 | 5079 | 4.595 |
| http-health | 1/1 | 0.00074730 | 6041 | 4.134 |
| json-name | 1/1 | 0.00049050 | 4117 | 2.666 |
| list-files | 1/1 | 0.00051350 | 4183 | 3.596 |
| make-json | 1/1 | 0.00032120 | 2664 | 1.854 |
| multiply-shell | 1/1 | 0.00031800 | 2676 | 1.936 |
| nested-path | 1/1 | 0.00032490 | 2685 | 2.312 |
| patch-typo | 1/1 | 0.00052330 | 4233 | 2.742 |
| shell-printf | 1/1 | 0.00029920 | 2588 | 1.612 |
| sort-names | 1/1 | 0.00049520 | 4188 | 2.941 |
| strip-comment | 1/1 | 0.00052340 | 4194 | 3.159 |
| sum-numbers | 1/1 | 0.00053080 | 4260 | 3.623 |
| two-files | 1/1 | 0.00039740 | 2978 | 2.298 |
| word-count | 1/1 | 0.00051560 | 4200 | 2.760 |
| write-hello | 1/1 | 0.00032120 | 2668 | 1.735 |

The per-task model USD column sums to 0.01015880. The token column sums to 81164. Those are the summary figures from the same run.

## What this does not say

k=1 is a single attempt per task. A task that would have failed once and passed once cannot show that here. The tasks are small and deterministic: write a file, patch a function, count lines, GET a fixture. The score is this harness scoring its own tasks. It is not a published external benchmark, and it is not a claim that the same prompts would score 20/20 on a different day or a different model.

Earlier runs failed tasks because the checkers compare exact bytes, including a trailing newline, and the prompts did not say so. `5561a89` changed the prompts. The checkers were left unchanged. That is why this run is the one recorded.

A k=3 run is planned. There are no k=3 numbers yet. Do not fill them in from this table.

## Reproduce

The command spends Anthropic credit. The eval cap stays at the default of 2 USD (`CONDUCTOR_EVAL_MAX_DOLLARS`), which is above this run's 0.01015880 USD. Put `ANTHROPIC_API_KEY` in the environment or in `.env`. Do not commit the key.

```zsh
docker build -t conductor-sandbox:local docker
uv run conductor eval run --provider anthropic --model claude-haiku-5-5 --sandbox docker --k 1 --concurrency 1 --no-cache
uv run conductor eval report EVAL_JSON
```

`EVAL_JSON` is the `json:` path the run prints. `results/` is gitignored. Paste a new run here only after you have executed it. A manual GitHub Action, `Anthropic eval`, runs the same command and does not start on pull requests or on pushes to `main`.
