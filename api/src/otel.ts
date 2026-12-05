import { randomUUID } from "node:crypto";
import { SpanKind, SpanStatusCode, type Span, type Tracer } from "@opentelemetry/api";
import { OTLPMetricExporter } from "@opentelemetry/exporter-metrics-otlp-proto";
import { OTLPTraceExporter } from "@opentelemetry/exporter-trace-otlp-proto";
import { resourceFromAttributes } from "@opentelemetry/resources";
import { MeterProvider, PeriodicExportingMetricReader } from "@opentelemetry/sdk-metrics";
import { BatchSpanProcessor, TracerProvider } from "@opentelemetry/sdk-trace";
import type { FastifyInstance, FastifyRequest } from "fastify";

import type { Pool } from "./db.js";

const requests = new WeakMap<FastifyRequest, Span>();

export function initTelemetry(pool: Pool) {
  const endpoint = process.env.OTEL_EXPORTER_OTLP_ENDPOINT?.trim().replace(/\/$/, "");
  if (!endpoint || /^(1|true|yes)$/i.test(process.env.OTEL_SDK_DISABLED?.trim() ?? "")) {
    return undefined;
  }

  const resource = resourceFromAttributes({
    "service.name": "conductor-api",
    "service.instance.id": randomUUID(),
  });
  const traces = new TracerProvider({
    resource,
    spanProcessors: [new BatchSpanProcessor({
      exporter: new OTLPTraceExporter({ url: `${endpoint}/v1/traces`, timeoutMillis: 250 }),
      scheduledDelayMillis: 2000,
      exportTimeoutMillis: 500,
    })],
  });
  const metrics = new MeterProvider({
    resource,
    readers: [new PeriodicExportingMetricReader({
      exporter: new OTLPMetricExporter({ url: `${endpoint}/v1/metrics`, timeoutMillis: 250 }),
      exportIntervalMillis: 2000,
      exportTimeoutMillis: 500,
    })],
  });
  const meter = metrics.getMeter("conductor");
  const leases = meter.createCounter("conductor_lease_expirations");
  const runs = meter.createCounter("conductor_runs");
  const runDuration = meter.createHistogram("conductor_run_duration", {
    unit: "s",
    advice: { explicitBucketBoundaries: [0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120] },
  });
  meter.createObservableGauge("conductor_queue_depth").addCallback(async (result) => {
    try {
      const queued = await pool.query<{ depth: number }>(
        "SELECT count(*)::integer AS depth FROM run_jobs WHERE state = 'queued' AND kind = 'run'",
      );
      result.observe(queued.rows[0]?.depth ?? 0);
    } catch {
      // A failed sample is absent. Collector diagnostics never include DB errors.
    }
  });
  // Publish a zero baseline so the local dashboard has data before any lease expires.
  leases.add(0);
  return {
    tracer: traces.getTracer("conductor"),
    expireLeases(count: number) {
      leases.add(count);
    },
    failRun(seconds: number) {
      const labels = { status: "failed" };
      runs.add(1, labels);
      runDuration.record(Math.max(0, seconds), labels);
    },
    async shutdown() {
      await Promise.allSettled([traces.shutdown(), metrics.shutdown()]);
    },
  };
}

export type Telemetry = NonNullable<ReturnType<typeof initTelemetry>>;

export function instrumentRoutes(app: FastifyInstance, tracer: Tracer): void {
  app.addHook("onRequest", (request, _reply, done) => {
    const route = request.routeOptions.url;
    if (route) {
      requests.set(request, tracer.startSpan(`${request.method} ${route}`, {
        kind: SpanKind.SERVER,
        attributes: { "http.request.method": request.method, "http.route": route },
      }));
    }
    done();
  });
  app.addHook("onResponse", (request, reply, done) => {
    const span = requests.get(request);
    if (span) {
      span.setAttribute("http.response.status_code", reply.statusCode);
      if (reply.statusCode >= 500) span.setStatus({ code: SpanStatusCode.ERROR });
      span.end();
      requests.delete(request);
    }
    done();
  });
}

export function submittedTraceparent(request: FastifyRequest, runId?: string): string | null {
  const span = requests.get(request);
  if (!span) return null;
  if (runId) span.setAttribute("run_id", runId);
  const { traceId, spanId, traceFlags } = span.spanContext();
  return `00-${traceId}-${spanId}-${traceFlags.toString(16).padStart(2, "0")}`;
}
