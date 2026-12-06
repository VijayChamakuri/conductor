# SWE-bench Lite benchmark

Generated from [the machine-readable results](../evals/swebench-lite-20.json).

The same pinned test instances are scored for both models. The confidence interval
resamples instances with all their seed results together.

| Model | Per-seed pass@1 | Mean pass@1 (95% CI) | Cost | Cost / solved | List-price equivalent | Mean / p95 calls | Wall time |
| --- | --- | --- | --- | --- | --- | --- | --- |
| gemini-3.1-flash-lite | 1 5.0%, 2 10.0%, 3 0.0% | 5.0% [0.0%, 10.0%] | $0.000000 | $0.000000 | — | 14.62 / 21 | 48077.7 s |
| claude-haiku-5-5 | 1 55.0%, 2 50.0%, 3 55.0% | 53.3% [33.3%, 71.7%] | $0.309561 | $0.009674 | — | 8.25 / 14 | 2007.6 s |

Haiku cost uses provider-reported tokens and list rates. Gemini cost assumes a
free-tier project. Cost per solved task uses successful instance-seed attempts.
