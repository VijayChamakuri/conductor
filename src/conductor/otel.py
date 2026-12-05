"""Opt-in, batched OTLP HTTP traces and metrics. The event log is authoritative."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from time import perf_counter
from typing import Any, cast
from uuid import uuid4

from conductor.config import PROVIDERS
from conductor.pricing import PUBLIC_MODEL_NAMES

_logger = logging.getLogger(__name__)

# The HTTP exporter sleeps about a second before its first retry, and the
# sleep only happens when it still fits in this deadline. A refused port
# returns in one attempt.
_EXPORT_TIMEOUT_SECONDS = 0.25
# The batch worker waits this long between exports. A CLI process flushes
# once, at exit. It does not export on every run.
_SCHEDULE_DELAY_MILLIS = 2_000
_FLUSH_TIMEOUT_MILLIS = 250

_installed = False
_meter_provider: Any = None
_QUIET_LOGGERS = (
    "opentelemetry.exporter.otlp",
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.exporter.otlp.common.http",
)


def tracing_enabled() -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() in {"1", "true", "yes"}:
        return False
    exporter = os.environ.get("OTEL_TRACES_EXPORTER", "").strip().lower()
    return exporter != "none" and bool(
        exporter or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    )


def init_tracing() -> None:
    """Install an OTLP exporter when tracing is enabled. No-op otherwise.

    A second call in the same process does not build another provider and
    does not register another shutdown.
    """

    global _installed, _meter_provider
    if not tracing_enabled() or _installed:
        return
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.CRITICAL)
    # Explicit attributes keep environment and SDK resource detection out of exports.
    resource = Resource(
        {
            "service.name": "conductor-worker",
            "service.instance.id": uuid4().hex,
        }
    )
    warning = _CollectorWarning()
    inner = OTLPSpanExporter(timeout=_EXPORT_TIMEOUT_SECONDS)
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(
        BatchSpanProcessor(
            cast(SpanExporter, _QuietExporter(inner, warning)),
            schedule_delay_millis=_SCHEDULE_DELAY_MILLIS,
            export_timeout_millis=_FLUSH_TIMEOUT_MILLIS,
        )
    )
    trace.set_tracer_provider(provider)
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        _meter_provider = MeterProvider(
            resource=resource,
            metric_readers=[
                PeriodicExportingMetricReader(
                    _metric_exporter(warning),
                    export_interval_millis=_SCHEDULE_DELAY_MILLIS,
                    export_timeout_millis=_FLUSH_TIMEOUT_MILLIS,
                )
            ],
        )
        _build_metrics(_meter_provider.get_meter("conductor"))
    # TracerProvider registers its own process-exit shutdown. Do not register
    # another, and do not shut the provider down at the end of a run.
    _installed = True


def shutdown_tracing() -> None:
    """Flush and stop the process-wide provider. Tests and process exit only."""

    if not _installed:
        return
    from opentelemetry import trace

    if _meter_provider is not None:
        _meter_provider.shutdown(timeout_millis=_FLUSH_TIMEOUT_MILLIS)
    provider = trace.get_tracer_provider()
    shutdown = getattr(provider, "shutdown", None)
    if callable(shutdown):
        shutdown()


class _CollectorWarning:
    def __init__(self) -> None:
        self._warned = False
        self._lock = threading.Lock()

    def warn(self) -> None:
        with self._lock:
            if self._warned:
                return
            self._warned = True
        _logger.warning("OTLP collector unreachable; telemetry dropped")


def _metric_exporter(warning: _CollectorWarning) -> Any:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics.export import MetricExportResult, MetricsData

    class QuietMetricExporter(OTLPMetricExporter):
        def export(
            self, metrics_data: MetricsData, timeout_millis: float | None = None, **kwargs: Any
        ) -> MetricExportResult:
            try:
                result = super().export(metrics_data, timeout_millis=timeout_millis, **kwargs)
            except Exception:
                result = MetricExportResult.FAILURE
            if result is not MetricExportResult.SUCCESS:
                warning.warn()
            return result

    return QuietMetricExporter(timeout=_EXPORT_TIMEOUT_SECONDS)


class _QuietExporter:
    """One warning per process when the collector does not accept spans."""

    def __init__(self, inner: Any, warning: _CollectorWarning) -> None:
        self._inner = inner
        self._warning = warning

    def export(self, spans: Sequence[Any]) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        try:
            result = self._inner.export(spans)
        except Exception:
            self._warning.warn()
            return SpanExportResult.FAILURE
        if result is not SpanExportResult.SUCCESS:
            self._warning.warn()
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = _FLUSH_TIMEOUT_MILLIS) -> bool:
        return bool(self._inner.force_flush(min(timeout_millis, _FLUSH_TIMEOUT_MILLIS)))


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Any]:
    """A current span when tracing is on, otherwise a null context.

    The yielded value has `set_attribute` when tracing is on. It is None
    when tracing is off, and this function does not import the SDK then.
    """

    if not tracing_enabled():
        yield None
        return
    from opentelemetry import trace

    tracer = trace.get_tracer("conductor")
    with tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as current:
        for key, value in attributes.items():
            if value is not None:
                current.set_attribute(key, value)
        try:
            yield current
        except Exception:
            from opentelemetry.trace import StatusCode

            current.set_status(StatusCode.ERROR)
            raise


_METRICS: dict[str, Any] = {}


def _build_metrics(meter: Any) -> None:
    for key in ("runs", "tokens", "cost_usd", "model_retries", "cache_hits", "model_calls"):
        _METRICS[key] = meter.create_counter(f"conductor_{key}")
    for key in ("run_duration", "step_duration", "sandbox_start"):
        _METRICS[key] = meter.create_histogram(
            f"conductor_{key}",
            unit="s",
            explicit_bucket_boundaries_advisory=(
                0.001,
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1,
                2.5,
                5,
                10,
                30,
                60,
                120,
            ),
        )


def model_labels(provider: str, model: str) -> dict[str, str]:
    return {
        "provider": provider if provider in PROVIDERS else "other",
        "model": model if model in PUBLIC_MODEL_NAMES else "other",
    }


def tool_label(name: str) -> str:
    return name if name in {"shell", "file", "http", "browser", "search"} else "other"


def add_metric(name: str, value: int | float, labels: dict[str, str]) -> None:
    if tracing_enabled() and (instrument := _METRICS.get(name)) is not None:
        instrument.add(value, labels)


def observe_metric(name: str, seconds: float, labels: dict[str, str]) -> None:
    if tracing_enabled() and (instrument := _METRICS.get(name)) is not None:
        instrument.record(seconds, labels)


@contextmanager
def job_parent(traceparent: str | None) -> Iterator[None]:
    if not tracing_enabled() or not traceparent:
        yield
        return
    from opentelemetry.context import attach, detach
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    token = attach(TraceContextTextMapPropagator().extract({"traceparent": traceparent}))
    try:
        yield
    finally:
        detach(token)


@contextmanager
def step_span(run_id: str, step: int) -> Iterator[Any]:
    started = perf_counter()
    with span("conductor.step", run_id=run_id, step=step) as current:
        if current is None:
            yield None
            return
        from opentelemetry.trace import StatusCode

        try:
            yield current
        except Exception:
            current.set_status(StatusCode.ERROR)
            raise
        finally:
            status = "error" if current.status.status_code is StatusCode.ERROR else "ok"
            current.set_attribute("status", status)
            observe_metric("step_duration", perf_counter() - started, {"status": status})
