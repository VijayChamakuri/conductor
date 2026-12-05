#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# Separate database and host ports keep the demo away from existing queues.
project="conductor-observe-demo-$$"
scratch=$(mktemp -d /tmp/conductor-observe.XXXXXX)
export CONDUCTOR_POSTGRES_PORT=0 CONDUCTOR_API_PORT=0 CONDUCTOR_GRAFANA_PORT=0
export CONDUCTOR_OTLP_GRPC_PORT=0 CONDUCTOR_OTLP_HTTP_PORT=0 OTEL_SDK_DISABLED=false
compose() {
  OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318 \
    docker compose --project-name "$project" --profile observe --profile api "$@"
}

workers=()
cleanup() {
  local status=$?
  trap - EXIT
  if (("${#workers[@]}")); then
    kill "${workers[@]}" 2>/dev/null || true
    wait "${workers[@]}" 2>/dev/null || true
  fi
  if ((status)); then
    for log in "$scratch"/*.log; do
      if [[ -f "$log" ]]; then tail -15 "$log"; fi
    done
    compose logs --tail=10 api otel-collector
  fi
  compose down --volumes --rmi local --timeout 5
  rm -rf "$scratch"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker build -q -t conductor-sandbox:local docker
docker build -q -t conductor-browser:local -f docker/browser.Dockerfile docker
compose up --build -d --wait --wait-timeout 120
db=$(compose port postgres 5432)
otlp=$(compose port otel-collector 4318)

cat > "$scratch/fake.json" <<'JSON'
[
  {"tool": "shell", "arguments": {"command": "sleep 0.5"}},
  {"tool": "file", "arguments": {"operation": "write", "path": "hello.txt", "content": "hello from conductor\n"}},
  {"answer": "Wrote hello.txt in the workspace."}
]
JSON
export DATABASE_URL="postgresql://conductor:conductor@$db/conductor"
export OTEL_EXPORTER_OTLP_ENDPOINT="http://$otlp"
export OTEL_TRACES_EXPORTER=otlp OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export CONDUCTOR_PROVIDER=fake CONDUCTOR_MODEL=fake-model
export CONDUCTOR_FAKE_SCRIPT="$scratch/fake.json" CONDUCTOR_SANDBOX_IMAGE=conductor-sandbox:local
for pool in 0 2; do
  CONDUCTOR_SANDBOX_POOL=$pool uv run conductor worker --id "grafana-demo-$pool" \
    > "$scratch/worker-$pool.log" 2>&1 &
  workers+=("$!")
done

mkdir -p docs/img
docker run --rm --network "${project}_default" --shm-size=512m \
  --entrypoint python -v "$PWD/ops/observe:/observe:ro" -v "$PWD/docs/img:/screenshots" \
  conductor-browser:local /observe/screenshot.py "$scratch/workspaces"
