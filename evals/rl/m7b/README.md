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
