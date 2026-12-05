import os

from conductor.otel import init_tracing, span, tracing_enabled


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
