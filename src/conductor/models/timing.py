"""Measure model work without charging idle waits to the run budget."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class ModelTiming:
    monotonic: Callable[[], float]
    idle_seconds: float = 0.0
    duration_ms: int = 0


_current: ContextVar[ModelTiming | None] = ContextVar("model_timing", default=None)


@contextmanager
def measure_model_work(monotonic: Callable[[], float]) -> Iterator[ModelTiming]:
    timing = ModelTiming(monotonic)
    started = monotonic()
    token = _current.set(timing)
    try:
        yield timing
    finally:
        _current.reset(token)
        timing.duration_ms = max(int((monotonic() - started - timing.idle_seconds) * 1000), 0)


@contextmanager
def exclude_model_wait() -> Iterator[None]:
    timing = _current.get()
    if timing is None:
        yield
        return

    started = timing.monotonic()
    # Only the outermost wait accounts for this interval.
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)
        timing.idle_seconds += timing.monotonic() - started
