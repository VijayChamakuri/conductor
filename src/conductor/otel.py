"""Optional OpenTelemetry spans.

Tracing is off unless `OTEL_TRACES_EXPORTER` is set to something other than
`none`. Unset means off, which is the opposite of the SDK's own default, so
a normal `conductor run` does not open a collector connection. Standard
`OTEL_*` variables configure the exporter when tracing is on. `OTEL_SDK_DISABLED=true`
forces it off even if an exporter is named.
"""

from __future__ import annotations

import atexit
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


def tracing_enabled() -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() in {"1", "true", "yes"}:
        return False
    exporter = os.environ.get("OTEL_TRACES_EXPORTER", "none").strip().lower()
    return exporter not in {"", "none"}


def init_tracing() -> None:
    """Install an OTLP exporter when tracing is enabled. No-op otherwise."""

    if not tracing_enabled():
        return
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    service = os.environ.get("OTEL_SERVICE_NAME", "conductor").strip() or "conductor"
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    atexit.register(provider.shutdown)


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
