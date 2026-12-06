#!/usr/bin/env bash
# M7b: the paid GPU run of the RL gym (ADR 0015). NOT run in milestone 7a.
#
# On a fresh Linux box with an NVIDIA GPU, Docker, git, and uv:
#
#   scripts/rl-gpu-run.sh                    # pilot (default): measure, project, stop
#   RL_PILOT_STEPS=0 scripts/rl-gpu-run.sh   # the full run
#
# Pilot: trains RL_PILOT_STEPS steps (default 10) with the real config and
# times model work and sandbox scoring separately. It prints steps per
# minute, scoring seconds per completion, and the projected wall hours for
# the full config's steps plus both held-out eval sets, then stops. Use the
# projection to estimate cost before the full run.
#
# Full run: trains for the config's steps, then one `rl eval --adapter`
# (it scores the base model and base + adapter together, on the seen-family
# and unseen-family held-out sets separately), then exports every episode
# to Parquet. Results and the adapter land in RL_OUT.
#
# Settings (environment variables):
#   RL_CONFIG       training config        (default configs/rl/m7b.toml)
#   RL_K            samples per eval task  (default 4)
#   RL_PILOT_STEPS  pilot steps; 0 = full  (default 10)
#   RL_OUT          output directory       (default rl-runs/m7b-UTC_TIMESTAMP)
set -euo pipefail
cd "$(dirname "$0")/.."

RL_CONFIG="${RL_CONFIG:-configs/rl/m7b.toml}"
RL_K="${RL_K:-4}"
RL_PILOT_STEPS="${RL_PILOT_STEPS:-10}"
RL_OUT="${RL_OUT:-rl-runs/m7b-$(date -u +%Y%m%dT%H%M%SZ)}"
MODEL="$(sed -n 's/^model_id *= *"\(.*\)"/\1/p' "$RL_CONFIG")"

if ! command -v nvidia-smi >/dev/null; then
  echo "nvidia-smi not found: this script is for a CUDA machine" >&2
  exit 1
fi
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
mkdir -p "$RL_OUT"

uv sync --all-groups --extra rl
uv run python -c "import torch; assert torch.cuda.is_available(), 'torch cannot see the GPU'; print('cuda', torch.version.cuda, torch.cuda.get_device_name(0))"
docker compose up -d --wait
docker build -t conductor-sandbox:local docker
uv run conductor rl gym --check

if [ "$RL_PILOT_STEPS" != "0" ]; then
  uv run conductor rl train --config "$RL_CONFIG" --steps "$RL_PILOT_STEPS" \
    --output-dir "$RL_OUT/pilot" --device cuda
  uv run python - "$RL_OUT/pilot/train.json" "$RL_CONFIG" "$RL_K" <<'PY'
import json
import sys
import tomllib
from pathlib import Path

from conductor.rl.gym import HELDOUT_SPLITS, load_split

pilot = json.loads(Path(sys.argv[1]).read_text())
config = tomllib.loads(Path(sys.argv[2]).read_text())
k = int(sys.argv[3])
steps, completions = pilot["steps"], pilot["scored_completions"]
model_per_step = pilot["model_seconds"] / steps
scoring_per_completion = pilot["scoring_seconds"] / completions
per_step = pilot["train_seconds"] / steps
# Eval: base and base + adapter, k samples per task, both held-out sets.
eval_completions = 2 * k * sum(len(load_split(split)) for split in HELDOUT_SPLITS)
# Projection, not a measurement: assumes an eval completion costs what a
# training completion's generation share did. Training also does the
# backward pass, so this overestimates eval time.
model_per_completion = pilot["model_seconds"] / completions
train_hours = config["steps"] * per_step / 3600
eval_hours = eval_completions * (model_per_completion + scoring_per_completion) / 3600
projection = {
    "pilot_steps": steps,
    "steps_per_minute": pilot["steps_per_minute"],
    "model_seconds_per_step": round(model_per_step, 3),
    "scoring_seconds_per_completion": round(scoring_per_completion, 4),
    "full_steps": config["steps"],
    "eval_completions": eval_completions,
    "projected_train_hours": round(train_hours, 2),
    "projected_eval_hours": round(eval_hours, 2),
    "projected_total_hours": round(train_hours + eval_hours, 2),
}
Path(sys.argv[1]).with_name("projection.json").write_text(json.dumps(projection, indent=2) + "\n")
print(f"throughput: {pilot['steps_per_minute']} steps/min over {steps} pilot steps")
print(f"model time: {model_per_step:.3f} s/step; sandbox scoring: {scoring_per_completion:.4f} s/completion")
print(
    f"projected wall time: {train_hours:.2f} h training ({config['steps']} steps) "
    f"+ {eval_hours:.2f} h eval ({eval_completions} completions) = {train_hours + eval_hours:.2f} h"
)
print("pilot only: rerun with RL_PILOT_STEPS=0 for the full run")
PY
  echo "pilot results: $RL_OUT/pilot"
  exit 0
fi

started=$(date +%s)
uv run conductor rl train --config "$RL_CONFIG" --output-dir "$RL_OUT/train" --device cuda
uv run conductor rl eval --model "$MODEL" --adapter "$RL_OUT/train/adapter" --k "$RL_K" \
  --split both --device cuda --output "$RL_OUT/eval.json"
uv run conductor rl export --output "$RL_OUT/episodes.parquet"
finished=$(date +%s)

uv run python - "$RL_OUT" "$((finished - started))" <<'PY'
import json
import sys
from pathlib import Path

out, total = Path(sys.argv[1]), int(sys.argv[2])
train = json.loads((out / "train" / "train.json").read_text())
evaluated = json.loads((out / "eval.json").read_text())
summary = {
    "train_steps": train["steps"],
    "train_seconds": train["train_seconds"],
    "steps_per_minute": train["steps_per_minute"],
    "scoring_seconds_per_completion": train["scoring_seconds_per_completion"],
    "total_wall_seconds": total,
    # Seen and unseen families are reported separately, never pooled.
    "sets": {
        name: {
            "base_pass_at_1": scored["variants"]["base"]["pass_at_1"],
            "adapter_pass_at_1": scored["variants"]["adapter"]["pass_at_1"],
            "adapter_minus_base": scored.get("adapter_minus_base"),
        }
        for name, scored in evaluated["sets"].items()
    },
}
(out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(f"throughput: {train['steps_per_minute']} steps/min "
      f"({train['completions_per_step']} completions per step)")
print(f"total wall time: {total} s")
print(json.dumps(summary, indent=2))
PY
echo "results: $RL_OUT (adapter in $RL_OUT/train/adapter)"
