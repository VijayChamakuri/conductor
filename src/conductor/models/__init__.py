"""Model providers.

The loop depends on `ModelProvider.complete`. Anthropic is the default.
OpenAI-compatible endpoints (OpenAI, Groq, Ollama, Gemini) share one
adapter. `fake` is a scripted provider so tests and CI never need a key.
"""

from conductor.models.router import CachingProvider, build_provider

__all__ = ["CachingProvider", "build_provider"]
