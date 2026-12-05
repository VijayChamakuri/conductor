# ADR 0009: OpenTelemetry, off by default

## Status

Accepted

## Context

The event log is the record of a run. A trace is a view of the same work for a collector. Turning a collector on must not be required to run tests, CI, or a laptop task, and it must not be a second source of truth for resume.

## Decision

Spans are emitted only when `OTEL_TRACES_EXPORTER` is set to a value other than `none`. Unset means off. `OTEL_SDK_DISABLED=true` also means off. The exporter itself is configured by the standard `OTEL_*` variables, including `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_SERVICE_NAME`.

Three spans:

- `conductor.run`, with `conductor.run_id`
- `conductor.model`, with provider, model, input tokens, output tokens, and estimated cost
- `conductor.tool`, with the tool name

A crash can drop the span that was open. The log does not. Resume does not depend on a trace.

`docker compose --profile otel up -d` starts Jaeger all-in-one. It is not part of the default Compose file's startup. The UI is port 16686 and OTLP HTTP is port 4318. Grafana is not in this change.

## Consequences

- CI does not run a collector.
- The SDK is imported only when tracing is enabled.
- Token and cost attributes are the same estimates the log stores. They are not an invoice.

## Amendment (2026-12-05)

A collector that refuses connections must not change the run. Spans are batched off the run thread. The export deadline is shorter than the SDK's retry sleep, so a refused port is not retried for seconds. The provider is created once per process and flushed at process exit. The first failure logs `OTLP collector unreachable at <endpoint>; traces dropped` and later failures are silent. The event log is unchanged.
