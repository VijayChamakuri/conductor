# ADR 0014 · Observability with Tempo, Prometheus, and Grafana

## Status

Accepted. Extends [ADR 0009](0009-opentelemetry.md) and replaces its Jaeger profile.

## Context

The run log makes execution replayable. Operators also need to follow queue
handoffs and see the latency and outcomes of many runs from one screen.
[ADR 0009](0009-opentelemetry.md) introduced optional tracing with Jaeger.
Milestone 5 adds metrics and a shared interface for traces and metrics on Apple
Silicon and Linux.

## Decision

- The API and Python workers export OTLP HTTP to a local Collector when
  `OTEL_EXPORTER_OTLP_ENDPOINT` is set. The Collector also receives OTLP gRPC.
  It batches traces to Tempo, exposes application metrics for Prometheus to
  scrape, and generates step rate, errors, and duration from the same spans
  through the spanmetrics connector. Grafana presents both stores in a single
  dashboard, with OpenMetrics exemplars linking duration samples to Tempo.
- The API stores the submit span's W3C `traceparent` on the job in the same
  transaction as `RunStarted`. A worker attaches it when claiming the job and
  starts the run span as a child. Lease retries and requeued jobs keep the
  submit context. Jobs created before this migration can start a worker trace
  independently. Only the traceparent is persisted.
- Application metric dimensions come from a bounded vocabulary. Provider,
  model, tool, outcome, and runtime are eligible. Sandbox startup distinguishes
  warm and cold. Known public model IDs get their own label. Custom model and
  tool names fall into `other`. Run IDs are available on spans. Resource job
  and process instance labels keep cumulative streams from separate workers
  distinct in Prometheus. Trace IDs appear as exemplars outside the series key.
- Instrumentation emits structured metadata and status codes. Prompts, raw
  responses, tool arguments and output, URL parameters, trace baggage,
  exception messages, and credentials are excluded from telemetry. The
  Postgres event log remains the source for replay and read-only run diffs.
- Tempo integrates TraceQL search and exemplar navigation with Grafana and
  Prometheus. This replaces the Jaeger Compose profile while keeping the
  application exporters and the local setup vendor-neutral. In Grafana OSS,
  the anonymous Viewer can follow links into Explore with
  [the viewer Explore setting](https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/#viewers_can_edit).

## Consequences

Export runs off the request or worker thread. Telemetry is best-effort. A crash
can lose buffered samples, and a resumed step can appear again in traces.
Prometheus stores local history in a Compose volume. Tempo traces live in
bounded temporary storage and expire when the Tempo container stops. The
`observe` profile uses pinned multi-architecture images and localhost-bound
ports. See the [local setup and dashboard](../otel.md).
