# SWE-bench Lite benchmark

Generated from [the machine-readable results](../evals/swebench-lite-20.json).

The same pinned test instances are scored for both models. The confidence interval
resamples instances with all their seed results together.

| Model | Per-seed pass@1 | Mean pass@1 (95% CI) | Cost | Cost / solved | List-price equivalent | Mean / p95 calls | Wall time |
| --- | --- | --- | --- | --- | --- | --- | --- |
| gemini-3.5-flash-lite | 1 0.0%, 2 0.0%, 3 0.0% | 0.0% [0.0%, 0.0%] | $0.000000 | — | — | 5.03 / 9 | 2640.2 s |
| claude-haiku-5-5 | pending | pending | pending | pending | pending | pending | pending |

Haiku cost uses provider-reported tokens and list rates. Gemini cost assumes a
free-tier project. Cost per solved task uses successful instance-seed attempts.
