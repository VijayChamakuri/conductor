#!/usr/bin/env bash
# Kill fake-provider runs at a commit boundary and resume them.
# CI uses a short cover of the four boundaries. A manual run can be larger.
#
#   CHAOS_N=4 CHAOS_COVER=1 ./scripts/chaos.sh
#   CHAOS_N=20 CHAOS_SEED=1 ./scripts/chaos.sh
#
# CHAOS_MODE=worker SIGKILLs a worker mid-run through the API instead; the
# orchestrator requeues the job when the lease expires and a second worker
# finishes it. It uses the API at CONDUCTOR_API_URL, or starts api/dist for
# the length of the run (build it first: cd api && npm ci && npm run build).
# Stop any other worker before running it.
#
#   CHAOS_MODE=worker CHAOS_N=20 CHAOS_SEED=1 ./scripts/chaos.sh

set -euo pipefail
cd "$(dirname "$0")/.."
args=(chaos --mode "${CHAOS_MODE:-process}" --n "${CHAOS_N:-4}" --seed "${CHAOS_SEED:-1}")
if [ "${CHAOS_COVER:-}" = "1" ]; then
  args+=(--cover)
fi
exec uv run conductor "${args[@]}"
