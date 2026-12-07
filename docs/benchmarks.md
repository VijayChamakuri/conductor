# SWE-bench Lite benchmark

Generated from [the machine-readable results](../evals/swebench-lite-20.json)
by `uv run python scripts/swebench-results.py`. Do not edit by hand.

The same pinned test instances are scored for both models. The confidence interval
resamples instances with all their seed results together.

| Model | Per-seed pass@1 | Mean pass@1 (95% CI) | Solved | Cost | Cost / solved | List-price equivalent | Mean / p95 calls | Elapsed campaign time |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gemini-3.1-flash-lite | 1 5.0%, 2 10.0%, 3 0.0% | 5.0% [0.0%, 10.0%] | 3/60 | $0.000000 | $0.000000 | — (see note) | 14.62 / 21 | 48077.7 s (13.4 h) |
| claude-haiku-5-5 | 1 55.0%, 2 50.0%, 3 55.0% | 53.3% [33.3%, 71.7%] | 32/60 | $0.309561 | $0.009674 | same as cost | 8.25 / 14 | 2007.6 s (0.6 h) |

Elapsed campaign time runs from the campaign's start to its last finished attempt.
It is wall-clock time, not compute: it includes waits for rate limits and daily
quota resets, which for a free-tier Gemini campaign span overnight pauses.

Haiku cost uses provider-reported tokens and list rates, so its list-price
equivalent is the cost itself. Gemini cost assumes a free-tier project; its
list-price equivalent is what the same reported tokens would cost at list rates.
Cost per solved task uses successful instance-seed attempts.
No list-price equivalent is shown for gemini-3.1-flash-lite: 5 of its 60 attempts include a request without reported token usage.

## How attempts ended

| Model | finished | step_budget | token_budget | time_budget | provider_error | quota_paused | Total |
| --- | --- | --- | --- | --- | --- | --- | --- |
| gemini-3.1-flash-lite | 4 | 9 | 37 | 5 | 5 | 0 | 60 |
| claude-haiku-5-5 | 57 | 0 | 3 | 0 | 0 | 0 | 60 |

provider_error attempts produce no prediction. They are excluded from the
predictions files and counted as unresolved.

## Caveats

- gemini-3.1-flash-lite was generated at git sha `1fb6e9c778f30b2c3536d689108ba21ccb0c7d3e` (recorded in the JSON).
- claude-haiku-5-5 was generated at git sha `1fb6e9c778f30b2c3536d689108ba21ccb0c7d3e` (recorded in the JSON).

These results predate PR #16, which stopped counting rate-limit
and quota waits toward the per-attempt time budget. Attempts that ended at
time_budget may therefore have been cut short by waiting rather than by work.

- gemini-3.1-flash-lite: 5 time_budget attempts. If every one of them had been solved, its pass rate would be at most 8/60 (13.3%).
- claude-haiku-5-5: no time_budget attempts.

## Limitations

- The agent's sandbox has no repository test dependencies (no pytest), so the
  agent writes patches without running the tests.
- Grading runs separately, on GitHub Actions x86 runners, with the official
  SWE-bench harness.
- The subset is 20 instances, so the confidence
  intervals are wide.

## M7b RL results

For the generated code-fix tasks, paired bootstrap confidence intervals use
10,000 task resamples with seed 1. Gains are absolute
percentage-point differences, shown as percentages.

| Held-out set | Per model | Base pass@1 | Adapter pass@1 | Gain (95% CI) |
| --- | --- | --- | --- | --- |
| Seen families (`heldout`) | 50 tasks × 4 samples | 67.5% | 93.0% | +25.5% [15.5%, 36.5%] |
| Unseen families (`heldout_unseen`) | 30 tasks × 4 samples | 70.8% | 68.3% | -2.5% [-12.5%, 6.7%] |

The gain is concentrated in tasks from training families. The unseen-family
interval spans zero. [Run summary](../evals/rl/m7b/summary.json) ·
[RL run guide](rl.md) · [ADR 0016](adr/0016-m7b-results.md)
