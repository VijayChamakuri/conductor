#!/usr/bin/env bash
# Rehearse the 2-minute demo. The default provider is fake: no key, no charge.
# The Anthropic path is opt-in and refuses to start when the key is unset.
#
#   scripts/demo.sh
#   scripts/demo.sh anthropic
#
# Resume is included because conductor resume already continues a committed log.

set -euo pipefail
cd "$(dirname "$0")/.."

PROVIDER="${1:-fake}"
if [ "$PROVIDER" != "fake" ] && [ "$PROVIDER" != "anthropic" ]; then
  echo "usage: scripts/demo.sh [fake|anthropic]"
  exit 1
fi
if [ "$PROVIDER" = "anthropic" ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
  echo "ANTHROPIC_API_KEY is not set. Refusing to start. No model was called."
  exit 1
fi

if [ "$PROVIDER" = "fake" ]; then
  MODEL=(--provider fake --model fake-model)
else
  MODEL=(--provider anthropic --model claude-haiku-5-5)
fi

TASK="Create a file named hello.txt whose contents are exactly: hello from conductor"

section() {
  printf '\n== %s ==\n' "$1"
}

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "Docker is not reachable. Start it, then run this script again."
  exit 1
fi
# Postgres runs in compose. Do not call a host pg_isready: a Mac with Docker
# Desktop and no Homebrew does not have that binary.
if ! docker compose exec -T postgres pg_isready -q -U conductor -d conductor; then
  echo "Postgres is not accepting connections in the compose service."
  echo "docker compose up -d --wait"
  exit 1
fi
if ! docker image inspect conductor-sandbox:local >/dev/null 2>&1; then
  echo "Building conductor-sandbox:local"
  docker build -t conductor-sandbox:local docker
fi

uv run conductor db init

section "1. Docker sandbox run"
uv run conductor run "$TASK" "${MODEL[@]}" --sandbox docker --direct | tee /tmp/conductor-demo-run.txt
run_id=$(awk '/^run_id: / { print $2; exit }' /tmp/conductor-demo-run.txt)
if [ -z "$run_id" ]; then
  echo "the run did not print a run_id"
  exit 1
fi
if [ "$PROVIDER" = "fake" ]; then
  python3 -c 'import pathlib,sys; p=pathlib.Path(sys.argv[1]); data=p.read_bytes(); assert data==b"hello from conductor\n", data' "workspaces/${run_id}/hello.txt"
fi

section "2. Crash after the observation, then resume"
set +e
uv run conductor run "$TASK" "${MODEL[@]}" --sandbox docker --direct --crash-after observation | tee /tmp/conductor-demo-crash.txt
crash_code=${PIPESTATUS[0]}
set -e
crash_id=$(awk '/^run_id: / { print $2; exit }' /tmp/conductor-demo-crash.txt)
if [ "$PROVIDER" = "fake" ] && [ "$crash_code" -ne 3 ]; then
  echo "expected crash exit 3, got ${crash_code}"
  exit 1
fi
if [ "$crash_code" -eq 3 ]; then
  uv run conductor resume "$crash_id" --direct | tee /tmp/conductor-demo-resume.txt
  if [ "$PROVIDER" = "fake" ]; then
    writes=$(grep -c 'file write' /tmp/conductor-demo-resume.txt || true)
    if [ "$writes" -ne 1 ]; then
      echo "expected one file write after resume, saw ${writes}"
      exit 1
    fi
    python3 -c 'import pathlib,sys; p=pathlib.Path(sys.argv[1]); data=p.read_bytes(); assert data==b"hello from conductor\n", data' "workspaces/${crash_id}/hello.txt"
  fi
  # Resume already printed the log. Show it once more so the single file
  # write is the thing on screen, not the resume command's own transcript.
  uv run conductor show "$crash_id" --direct
elif [ "$crash_code" -eq 0 ]; then
  echo "The model finished without a committed tool observation, so there was nothing to resume."
else
  echo "crash step exited ${crash_code}"
  exit 1
fi

section "3. Step cap"
set +e
uv run conductor run "$TASK" "${MODEL[@]}" --sandbox docker --direct --max-steps 1 | tee /tmp/conductor-demo-budget.txt
budget_code=${PIPESTATUS[0]}
set -e
if [ "$PROVIDER" = "fake" ] && [ "$budget_code" -ne 2 ]; then
  echo "expected budget exit 2, got ${budget_code}"
  exit 1
fi
if [ "$PROVIDER" = "fake" ] && ! grep -q 'BudgetExceeded' /tmp/conductor-demo-budget.txt; then
  echo "budget run did not record BudgetExceeded"
  exit 1
fi

section "4. Eval report for one task"
rm -rf results/demo
uv run conductor eval run "${MODEL[@]}" --sandbox docker --tasks write-hello --k 1 --concurrency 1 --results-dir results/demo
json=$(find results/demo -name 'eval-*.json' | head -n 1)
if [ -z "$json" ]; then
  echo "eval did not write a json file"
  exit 1
fi
uv run conductor eval report "$json"

section "done"
echo "provider=${PROVIDER} sandbox_run=${run_id} eval=${json}"
if [ "$PROVIDER" = "fake" ]; then
  echo "CI runs all 20 tasks and compares them with: uv run conductor eval compare evals/baseline.json EVAL_JSON"
fi
