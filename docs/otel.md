# Traces

Tracing is off unless you set `OTEL_TRACES_EXPORTER`. The event log is still the record of the run. A trace is a view of the same model and tool calls.

Start Jaeger. This does not start unless you ask for the `otel` profile:

```zsh
docker compose --profile otel up -d
export OTEL_SERVICE_NAME=conductor
export OTEL_TRACES_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
uv run conductor run "Create hello.txt" --provider fake --model fake-model --sandbox local
```

Open http://127.0.0.1:16686 and select the service `conductor`. A finished run has a `conductor.run` span, a `conductor.model` span per model call, and a `conductor.tool` span per tool call. Token counts and estimated cost are attributes on the model span.

`OTEL_SDK_DISABLED=true` turns tracing off even if the exporter variables are set.
