# M7b GPU run artifacts

The full run is `m7b-20261206T231132Z`. The pilot is `m7b-20261206T230042Z`.
The JSON and Parquet artifacts are copied unchanged from the original runs.
The export includes the pilot's 320 training episodes because both runs used
the same database. The reported scores come from the full run's held-out eval.
[Run guide](../../../docs/rl.md) · [ADR 0016](../../../docs/adr/0016-m7b-results.md)

| File | Contents |
| --- | --- |
| [`summary.json`](summary.json) | Script wall time and separate pass@1 results |
| [`eval.json`](eval.json) | Evaluation configuration, per-task scores, and paired intervals |
| [`train.json`](train.json) | Full training configuration, timings, and rewards |
| [`episodes.parquet`](episodes.parquet) | Exported training and evaluation episodes |
| [`pilot-projection.json`](pilot-projection.json) | Pilot projection for training and evaluation |
| [`pilot-train.json`](pilot-train.json) | Pilot training configuration, timings, and rewards |
| [`run.json`](run.json) | Run metadata and the compute estimate for the measured script wall time |

`compute_usd_script_wall` uses `total_wall_seconds / 3600 × on_demand_usd_per_hour`,
rounded to cents. This gives $3.10 for 10,227
seconds at $1.09/hour. The actual bill is higher because
it also includes setup and the pilot.

The LoRA adapter stays off Git at `rl-runs/m7b-20261206T231132Z/train/adapter` in
the local run archive. A separate Hugging Face model repository could host
the adapter later. The tokenizer files, `training_args.bin`, and `full.log`
also stay in the run archive. The committed JSON and Parquet contain the data
used for this report.

## vLLM serving check

After the run, the adapter was served with vLLM and evaluated through Conductor's
`openai_compat` provider on the same held-out sets.

| File | Contents |
| --- | --- |
| [`vllm-eval.json`](vllm-eval.json) | `conductor rl eval --provider openai_compat` output: per-task scores and paired intervals |
| [`vllm-run.json`](vllm-run.json) | vLLM version, GPU, serve and eval commands, and the agent tool-use check |

| Held-out set | Per model | Base pass@1 | Adapter pass@1 | Gain, points (95% CI) |
| --- | --- | --- | --- | --- |
| Seen families (`heldout`) | 50 tasks × 4 samples | 62.5% | 94.0% | +31.5 [20.0, 43.5] |
| Unseen families (`heldout_unseen`) | 30 tasks × 4 samples | 67.5% | 74.2% | +6.7 [-4.2, 17.5] |

Gains are absolute differences in percentage points, with a paired bootstrap
95% CI over tasks (10,000 resamples, seed 1).

- This checks that the adapter loads in vLLM and that Conductor routes to it through `openai_compat`.
- The numbers agree with the HF run within sampling noise: completions are sampled at temperature with k=4, and each set's interval overlaps the HF run's interval.
- The headline result stays the HF run in [`summary.json`](summary.json).
- Agentic tool use through Conductor with this 1.5B adapter is not verified. The one agent run (`agent_check` in `vllm-run.json`) produced its tool call as JSON in plain text, not as a structured tool call, so the requested file was not created.

[ADR 0017](../../../docs/adr/0017-vllm-serving-check.md)
