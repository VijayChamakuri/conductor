#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $# -ne 2 || ! $1 =~ ^[0-9]+$ || ! $2 =~ ^[a-zA-Z0-9_-]+(/seed-[1-3])$ ]]; then
  echo "Usage: scripts/swebench-download.sh RUN_ID CAMPAIGN/seed-N" >&2
  exit 2
fi
gh run download "$1" --repo VijayChamakuri/conductor --name swebench-report \
  --dir "evals/swebench/$2/report"
