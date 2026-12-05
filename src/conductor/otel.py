"""Optional OpenTelemetry spans.

Tracing is off unless `OTEL_TRACES_EXPORTER` is set to something other than
`none`. Unset means off, which is the opposite of the SDK's own default, so
a normal `conductor run` does not open a collector connection. Standard
`OTEL_*` variables configure the exporter when tracing is on. `OTEL_SDK_DISABLED=true`
forces it off even if an exporter is named.

A collector that is down must not slow a run and must not fill the log with
retry lines. Spans are batched and exported off the run thread. The export
deadline is shorter than the SDK's first backoff sleep, so a refused
connection is not retried for seconds. The provider is installed once per
process and flushed at process exit, not after each run. The first failure
logs one warning. The event log stays the record of the run.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, cast

_logger = logging.getLogger(__name__)

# The HTTP exporter sleeps about a second before its first retry, and the
# sleep only happens when it still fits in this deadline. A refused port
# returns in one attempt.
_EXPORT_TIMEOUT_SECONDS = 0.25
# The batch worker waits this long between exports. A CLI process flushes
# once, at exit. It does not export on every run.
_SCHEDULE_DELAY_MILLIS = 60_000
_FLUSH_TIMEOUT_MILLIS = 250

_installed = False
_QUIET_LOGGERS = (
    "opentelemetry.exporter.otlp",
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.exporter.otlp.common.http",
)


def tracing_enabled() -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() in {"1", "true", "yes"}:
        return False
    exporter = os.environ.get("OTEL_TRACES_EXPORTER", "none").strip().lower()
    return exporter not in {"", "none"}


def init_tracing() -> None:
    """Install an OTLP exporter when tracing is enabled. No-op otherwise.

    A second call in the same process does not build another provider and
    does not register another shutdown.
    """

    global _installed
    if not tracing_enabled() or _installed:
        return
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.CRITICAL)
    service = os.environ.get("OTEL_SERVICE_NAME", "conductor").strip() or "conductor"
    endpoint = _collector_endpoint()
    inner = OTLPSpanExporter(timeout=_EXPORT_TIMEOUT_SECONDS)
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(
        BatchSpanProcessor(
            cast(SpanExporter, _QuietExporter(inner, endpoint)),
            schedule_delay_millis=_SCHEDULE_DELAY_MILLIS,
            export_timeout_millis=_FLUSH_TIMEOUT_MILLIS,
        )
    )
    trace.set_tracer_provider(provider)
    # TracerProvider registers its own process-exit shutdown. Do not register
    # another, and do not shut the provider down at the end of a run.
    _installed = True


def shutdown_tracing() -> None:
    """Flush and stop the process-wide provider. Tests and process exit only."""

    if not _installed:
        return
    from opentelemetry import trace

    provider = trace.get_tracer_provider()
    shutdown = getattr(provider, "shutdown", None)
    if callable(shutdown):
        shutdown()


def _collector_endpoint() -> str:
    specific = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if specific:
        return specific
    base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if base:
        return base.rstrip("/")
    return "http://127.0.0.1:4318"


class _QuietExporter:
    """One warning per process when the collector does not accept spans."""

    def __init__(self, inner: Any, endpoint: str) -> None:
        self._inner = inner
        self._endpoint = endpoint
        self._warned = False
        self._lock = threading.Lock()

    def export(self, spans: Sequence[Any]) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        try:
            result = self._inner.export(spans)
        except Exception:
            self._warn()
            return SpanExportResult.FAILURE
        if result is not SpanExportResult.SUCCESS:
            self._warn()
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = _FLUSH_TIMEOUT_MILLIS) -> bool:
        return bool(self._inner.force_flush(min(timeout_millis, _FLUSH_TIMEOUT_MILLIS)))

    def _warn(self) -> None:
        with self._lock:
            if self._warned:
                return
            self._warned = True
        _logger.warning("OTLP collector unreachable at %s; traces dropped", self._endpoint)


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
    with tracer.start_as_current_span(name) as current:
        for key, value in attributes.items():
            if value is not None:
                current.set_attribute(key, value)
        yield current
