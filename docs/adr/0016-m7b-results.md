# ADR 0016 — Report M7b results by task family exposure

## Status

Accepted. Records the results of [ADR 0015](0015-rl-gym.md); [ADR 0017](0017-vllm-serving-check.md) checks the same adapter under vLLM.

## Context

[ADR 0015](0015-rl-gym.md) designed a generated code-fix gym, a sandboxed reward,
and separate held-out sets for seen and unseen families. M7b asked whether
GRPO with LoRA improves held-out pass@1 for a 1.5B code model.

## Decision and result

Report each held-out set separately. Compare base and base with the adapter
on the same tasks, with a paired bootstrap 95% confidence interval for each
gain (10,000 resamples, seed 1, unit task).
Gains are absolute differences in percentage points.

| Held-out set | Per model | Base pass@1 | Adapter pass@1 | Gain, points (95% CI) |
| --- | --- | --- | --- | --- |
| Seen families (`heldout`) | 50 tasks × 4 samples | 67.5% | 93.0% | +25.5 [15.5, 36.5] |
| Unseen families (`heldout_unseen`) | 30 tasks × 4 samples | 70.8% | 68.3% | -2.5 [-12.5, 6.7] |

The adapter substantially improved pass@1 on new tasks from training families.
The unseen-family interval spans zero, so this run found no measurable transfer
to `palindrome`, `index_of_max`, and `long_words`, even though these families share
bug kinds with training. The evidence supports family-specific learning. General
debugging skill remains unmeasured.

[Run summary](../../evals/rl/m7b/summary.json) · [Per-task scores](../../evals/rl/m7b/eval.json) ·
[Training timings](../../evals/rl/m7b/train.json)

See also [ADR 0017](0017-vllm-serving-check.md): the vLLM serving check for this adapter.

## Limits

- One training seed. The result does not measure variation between training runs.
- The unseen set has 30 tasks, with an interval about 19 percentage points wide.
- The tasks are generated, single-function exercises. SWE-bench is a separate evaluation.
- Sequential Docker scoring took about three quarters of each training step (78.6% of measured training time).

## Follow-up ideas

Parallelize sandbox scoring, add more task families, repeat with a second
training seed, and test transfer on a SWE-bench-style evaluation.
