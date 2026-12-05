import logging
import os
import time

import psycopg

from conductor.eval.runner import _database_error
from conductor.otel import init_tracing, shutdown_tracing, span, tracing_enabled


def test_tracing_is_off_by_default(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    assert tracing_enabled() is False
    with span("conductor.model") as current:
        assert current is None


def test_endpoint_enables_telemetry(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    assert tracing_enabled() is True


def test_exception_text_is_not_exported(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import pytest
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    with pytest.raises(RuntimeError, match="sensitive"), span("conductor.model"):
        raise RuntimeError("sensitive provider response")
    (recorded,) = exporter.get_finished_spans()
    assert recorded.events == ()
    assert not recorded.status.description
    assert recorded.status.status_code is trace.StatusCode.ERROR
    provider.shutdown()


def test_sdk_disabled_forces_tracing_off(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert tracing_enabled() is False


def test_init_tracing_is_a_no_op_when_unset(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    init_tracing()
    assert os.environ.get("OTEL_TRACES_EXPORTER", "none") == "none"


def test_unreachable_collector_does_not_slow_or_spam(monkeypatch, caplog) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    init_tracing()
    started = time.perf_counter()
    for _ in range(40):
        with (
            span("conductor.run", **{"conductor.run_id": "otel-down"}),
            span("conductor.model"),
        ):
            pass
    elapsed = time.perf_counter() - started
    flush_started = time.perf_counter()
    with caplog.at_level(logging.WARNING, logger="conductor.otel"):
        shutdown_tracing()
    flushed = time.perf_counter() - flush_started
    assert elapsed < 1.0
    assert flushed < 2.0
    warnings = [
        record for record in caplog.records if "OTLP collector unreachable" in record.message
    ]
    assert len(warnings) == 1
    assert warnings[0].message == "OTLP collector unreachable; telemetry dropped"
    spam = [
        record.message
        for record in caplog.records
        if "retrying" in record.message or "Transient error" in record.message
    ]
    assert spam == []


def test_eval_database_error_names_the_task() -> None:
    err = _database_error(
        "write-hello",
        0,
        None,
        psycopg.OperationalError(
            "consuming input failed: server closed the connection unexpectedly"
        ),
    )
    text = str(err)
    assert "write-hello" in text
    assert "attempt 0" in text
    assert "before a run id was recorded" in text
    assert "consuming input failed" in text
