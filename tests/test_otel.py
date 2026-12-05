import logging
import os
import time

import psycopg

from conductor.eval.runner import _database_error
from conductor.otel import init_tracing, shutdown_tracing, span, tracing_enabled


def test_tracing_is_off_by_default(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    assert tracing_enabled() is False
    with span("conductor.model") as current:
        assert current is None


def test_sdk_disabled_forces_tracing_off(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert tracing_enabled() is False


def test_init_tracing_is_a_no_op_when_unset(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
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
    assert "http://127.0.0.1:9" in warnings[0].message
    assert "traces dropped" in warnings[0].message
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
