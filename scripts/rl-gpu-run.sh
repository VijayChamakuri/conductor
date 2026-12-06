#!/usr/bin/env bash
# M7b: the paid GPU run of the RL gym (ADR 0015). NOT run in milestone 7a.
#
# On a fresh Linux box with an NVIDIA GPU, Docker, git, and uv:
#   scripts/rl-gpu-run.sh
#
# It installs the `rl` extra, starts Postgres, builds the sandbox image,
# evaluates the base model on the 50 held-out tasks, trains a LoRA adapter
# with GRPO on the 200 training tasks, evaluates base + adapter, exports
# every episode to Parquet, and prints measured throughput so the GPU time
# (and so the cost) of a longer run can be estimated from it.
#
# Settings (environment variables):
#   RL_CONFIG   training config        (default configs/rl/m7b.toml)
#   RL_K        samples per eval task  (default 4)
#   RL_OUT      output directory       (default rl-runs/m7b-UTC_TIMESTAMP)
set -euo pipefail
cd "$(dirname "$0")/.."

RL_CONFIG="${RL_CONFIG:-configs/rl/m7b.toml}"
RL_K="${RL_K:-4}"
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

started=$(date +%s)
uv run conductor rl eval --model "$MODEL" --k "$RL_K" --device cuda \
  --output "$RL_OUT/eval-base.json"
uv run conductor rl train --config "$RL_CONFIG" --output-dir "$RL_OUT/train" --device cuda
uv run conductor rl eval --model "$MODEL" --adapter "$RL_OUT/train/adapter" --k "$RL_K" \
  --device cuda --output "$RL_OUT/eval-after.json"
uv run conductor rl export --output "$RL_OUT/episodes.parquet"
finished=$(date +%s)

uv run python - "$RL_OUT" "$((finished - started))" <<'PY'
import json
import sys
from pathlib import Path

out, total = Path(sys.argv[1]), int(sys.argv[2])
train = json.loads((out / "train" / "train.json").read_text())
after = json.loads((out / "eval-after.json").read_text())
summary = {
    "train_steps": train["steps"],
    "train_seconds": train["train_seconds"],
    "steps_per_minute": train["steps_per_minute"],
    "completions_per_step": train["completions_per_step"],
    "total_wall_seconds": total,
    "base_pass_at_1": after["variants"]["base"]["pass_at_1"],
    "adapter_pass_at_1": after["variants"]["adapter"]["pass_at_1"],
    "adapter_minus_base": after.get("adapter_minus_base"),
}
(out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(f"throughput: {train['steps_per_minute']} steps/min "
      f"({train['completions_per_step']} completions per step)")
print(f"total wall time: {total} s")
print(json.dumps(summary, indent=2))
PY
echo "results: $RL_OUT (adapter in $RL_OUT/train/adapter)"
