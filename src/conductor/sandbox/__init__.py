"""Sandbox executors. Local stays the default; Docker is opt-in."""

from conductor.sandbox.factory import build_executor

__all__ = ["build_executor"]
