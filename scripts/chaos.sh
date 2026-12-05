#!/usr/bin/env bash
# Kill fake-provider runs at a commit boundary and resume them.
# CI uses a short cover of the four boundaries. A manual run can be larger.
#
#   CHAOS_N=4 CHAOS_COVER=1 ./scripts/chaos.sh
#   CHAOS_N=20 CHAOS_SEED=1 ./scripts/chaos.sh

set -euo pipefail
cd "$(dirname "$0")/.."
args=(chaos --n "${CHAOS_N:-4}" --seed "${CHAOS_SEED:-1}")
if [ "${CHAOS_COVER:-}" = "1" ]; then
  args+=(--cover)
fi
exec uv run conductor "${args[@]}"
