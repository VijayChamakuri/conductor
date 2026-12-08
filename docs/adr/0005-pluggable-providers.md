# ADR 0005: Pluggable providers

## Status

Accepted. Extended by [ADR 0012](0012-model-router.md).

## Context

The provider for development is Anthropic, on a small balance, using the
cheapest current Claude model: Haiku 5.5 (`claude-haiku-5-5`). That choice
should not be welded into the agent loop. Groq's free tier, Gemini's free
tier, and a local Ollama process are the ways to run without spending the
$5 at all. Tests must run with no key of any kind.

The OpenAI-compatible APIs those free paths speak are the same shape:
`POST /chat/completions`, a `tools` array, tool calls whose arguments are a
JSON string. One adapter covers OpenAI, Groq, Ollama, and Gemini's
OpenAI-compatible endpoint. A second adapter speaks Anthropic's Messages
API, which is not that shape.

## Decision

The loop depends on one method: `complete(request) -> response`. The request
and response are provider-neutral (`conductor/messages.py`). Adapters
translate.

- `anthropic` is the default. The model default is `claude-haiku-5-5`.
  Thinking is sent as `disabled` and effort as `low`, which is the cheapest
  setting Haiku 5.5 accepts. Sampling parameters are not sent. Haiku 5.5
  rejects non-default `temperature` / `top_p` / `top_k`, and API version
  `2026-10-21` rejects them on every model. Determinism comes from the
  response cache and from the event log, not from a temperature of zero.
  When a response contains thinking blocks, they are stored as
  `raw_content` and sent back unchanged. Rebuilding them from the visible
  text would break the next tool-result turn.
- `openai`, `groq`, `ollama`, and `gemini` use `OpenAICompatProvider`.
  Each is a base URL plus a key. Ollama has no key; the adapter sends a
  placeholder bearer token because the local server ignores it.
- `fake` replays a script chosen by how many assistant turns are already in
  the request. A new process, folding the same log, asks for the same next
  step. The CLI's fake script writes `hello.txt`. Tests pass their own
  script. CI sets `CONDUCTOR_PROVIDER=fake`.

`build_provider` is the only place that reads API keys. The keys are not
copied onto the run. `RunStarted` records the provider name, the model, and
the budget. Resume builds a fresh client with today's key and the recorded
model, so rotating a key does not require editing the log, and changing
`CONDUCTOR_MODEL` in the shell does not swap models in the middle of a run.

## Consequences

- Adding a hosted endpoint that speaks OpenAI's chat API is a base URL, not
  a new loop.
- Anthropic-specific behavior stays in `models/anthropic.py`. The fold does
  not mention thinking blocks except as opaque JSON it must not drop.
- The fake provider is a real provider. It goes through the cache, the
  budget checks, and the event log, so the tests are exercising the loop
  rather than a stub beside it.
- A model that rejects `thinking: disabled` (some Claude models do) needs
  `CONDUCTOR_THINKING=adaptive`. The README says so. The default is the
  cheap path, not the most capable one.

## Amendment (2026-12-05)

`CONDUCTOR_FALLBACK` (or `--fallback`) names one backup provider. It is called only when the primary raises `ProviderError` before a response exists. `ModelRequested` records the provider that was asked. `ModelResponded` records the provider that answered, and `fallback_from` when that was the backup. There is no chain longer than one, and a cache hit is not a fallback.

## Amendment (2026-12-05)

[ADR 0012](0012-model-router.md) replaces the single fallback with a chain of `PROVIDER[:MODEL]` entries, moves `gemini` to a native adapter, adds `openai` and `openai_compat` as their own adapters, and adds retries, structured output, and the pre-call budget check. `groq` and `ollama` are still presets of the OpenAI-compatible adapter.
