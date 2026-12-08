# ADR 0017 — vLLM serving check for the M7b adapter

## Status

Accepted. Follows [ADR 0016](0016-m7b-results.md).

## Context

[ADR 0015](0015-rl-gym.md) chose vLLM with `--enable-lora` as the way a trained
adapter reaches the router through `openai_compat`. CI tested that routing only
against a stub server. [ADR 0016](0016-m7b-results.md) reported the M7b result from
the Hugging Face (HF) evaluation in the training process. Whether the adapter
loads in vLLM and gives the same behaviour through Conductor was still open.

## What was run

On one NVIDIA RTX A6000 48 GB (Lambda), vLLM 0.34.0 served
`Qwen/Qwen2.5-Coder-1.5B-Instruct` with the adapter from run
`m7b-20261206T231132Z` under the name `conductor-rl`. `conductor rl eval
--provider openai_compat --split both --k 4` scored base and adapter on both
held-out sets. One agent run (`conductor run` with `openai_compat:conductor-rl`)
checked tool use. The exact commands are in
[`vllm-run.json`](../../evals/rl/m7b/vllm-run.json).

## Results

Gains are absolute differences in percentage points, with a paired bootstrap
95% CI over tasks (10,000 resamples, seed 1).

| Held-out set | Per model | Base pass@1 | Adapter pass@1 | Gain, points (95% CI) |
| --- | --- | --- | --- | --- |
| Seen families (`heldout`) | 50 tasks × 4 samples | 62.5% | 94.0% | +31.5 [20.0, 43.5] |
| Unseen families (`heldout_unseen`) | 30 tasks × 4 samples | 67.5% | 74.2% | +6.7 [-4.2, 17.5] |

Each set's interval overlaps the HF run's interval in ADR 0016, so the two
evaluations agree within sampling noise (temperature sampling, k=4). The
unseen-family interval still spans zero.

The agent run completed with one model call at $0, but the model wrote its tool
call as JSON in plain text instead of a structured tool call, so the requested
file was not created.

[Per-task scores](../../evals/rl/m7b/vllm-eval.json) ·
[Run facts](../../evals/rl/m7b/vllm-run.json) ·
[Summary](../../evals/rl/m7b/README.md#vllm-serving-check)

## Decision

- The HF run in `summary.json` stays the headline M7b result. The vLLM numbers
  confirm serving, not a second measurement of learning.
- vLLM, through `openai_compat`, is the supported serving path for trained
  adapters. `docs/rl.md` has the working serve command: `--max-lora-rank` must
  cover the adapter rank, and `--enable-auto-tool-choice` with
  `--tool-call-parser hermes` are needed for structured tool calls.

## Consequences

- Tool calling with this adapter is a known limitation. Agentic use of the
  1.5B adapter through Conductor is not verified.
- Possible future work: train on the tool-call format, or use a larger base model.
