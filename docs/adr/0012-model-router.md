# ADR 0012: Model router

## Status

Accepted. Extends [ADR 0005](0005-pluggable-providers.md) (amends its fallback) and [ADR 0004](0004-response-cache-and-budgets.md) (pre-call budget check, no invented prices).

## Context

ADR 0005 gave the loop one method, `complete(ModelRequest) -> ModelResponse`, an Anthropic adapter, and one OpenAI-compatible adapter that served OpenAI, Groq, Ollama, and Gemini's compatibility endpoint. Milestone 3 needs more from that seam:

- Gemini natively, not through a compatibility layer that drops its structured-output and thought-signature features.
- Any OpenAI-style server at a URL we choose. Milestone 7 serves a checkpoint we train ourselves, with vLLM, and routes runs to it. That server speaks the OpenAI chat completions shape, so `openai_compat` is the path our own model will take.
- Answers that must match a JSON Schema.
- Retries that survive a rate limit without duplicating events.
- Budgets that stop a call before it overspends, not after.
- Fallback to a different provider and model, not just a different host for the same model id.

None of this may cost money to test, and replay must keep serving recorded responses without calling anyone.

## Decision

**One interface, four adapters.** The loop still calls `ModelProvider.complete`. The adapters are `anthropic` (Messages API), `openai` (chat completions), `gemini` (`generateContent`), and `openai_compat` (chat completions at `--base-url` or `CONDUCTOR_OPENAI_COMPAT_BASE_URL`). `groq` and `ollama` stay as presets of `openai_compat`, and `fake` is unchanged. A model is named `PROVIDER:MODEL` (`--model openai_compat:llama3.2:3b`). The split is on the first colon, and only when the prefix is a provider name, so Ollama tags keep their colons. Keys come only from the environment: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, and the optional `CONDUCTOR_OPENAI_COMPAT_API_KEY`. Gemini's key goes in a header, never the URL.

**Tool calling is normalized to `schemas/tools/`.** Each adapter sends the same tool schemas in its own format: `tools[].input_schema`, `function.parameters`, or `functionDeclarations[].parameters`. Gemini gets a copy reduced to the OpenAPI subset it accepts. Each adapter parses the answer back into `ToolCall(id, name, arguments)`. Gemini may omit call ids; a missing id is derived from the turn and position, so a resume names it the same way. Raw provider blocks are kept for Anthropic thinking signatures and Gemini thought signatures. Each adapter echoes back only blocks in its own shape, so a turn answered by a fallback provider is rebuilt from text and tool calls.

**Structured output is native first, validated always.** A run can carry `response_schema` (`--response-schema FILE`); it is stored on `RunStarted` and is part of every request:

| Provider | Mechanism |
| --- | --- |
| openai | `response_format: {type: json_schema, strict: false}` |
| anthropic | the schema becomes a `structured_output` tool; `tool_choice` is `any` (`tool` when there are no other tools; `auto` with adaptive thinking, where forcing is not allowed) |
| gemini | `responseMimeType: application/json` + `responseSchema` without tools; with tools Gemini does not combine the two, so the schema goes in the system instruction |
| openai_compat | `json_schema` response format; on HTTP 400 or 422 it retries once with the schema in the system prompt |

Whatever the provider did, the router checks the final answer (a response with no tool calls) with `jsonschema`. If it fails, one repair call shows the model its answer and the validation error. If the repaired answer fails too, the step fails with `StructuredOutputError`, and `RunFailed` records `error_type: structured_output`. `strict: false` is deliberate: strict mode needs every property required, and callers' schemas need not be. Validation enforces the schema either way.

**Retries.** `RetryingProvider` wraps each adapter. 429, 5xx, timeouts, and connection errors are retried with exponential backoff and full jitter (a uniform draw from 0 to `min(20s, 0.5s * 2^(n-1))`). The server's `Retry-After` (seconds or an HTTP date) is used instead when it sent one, capped at 60s. Any other 4xx is raised immediately. The default is `--retries 3` calls in all (`CONDUCTOR_RETRY_ATTEMPTS`), stored on the run config so a resume uses the same. Retries happen inside one `complete` call, before the loop appends anything, so a step that took three tries is still one `ModelRequested` and one `ModelResponded`. `ModelResponded.attempts` counts every provider call the step made: retries, fallbacks, and a repair each count one, and a cache hit is 0. `schemas/events/model_responded.json` makes the field required.

**Budgets are checked before the call, on the worst case.** Before each model call that is not a cache hit, the loop bounds the call:

- Input tokens are at most the request's UTF-8 byte count, because a byte-level BPE token is at least one byte.
- Output tokens are at most `max_output_tokens`.
- The price is that of the most expensive model the run may fall back to.

If spent plus that bound would cross the dollar or token cap, the loop appends `BudgetExceeded` with the projection and does not call. The cap is no longer crossed by a model call whose provider reports honest usage. Wall time is still checked against time already spent.

**No invented prices.** The price table has Anthropic rows only, with the source URL and date in `pricing.py`. Groq, Ollama, and the fake provider are free. Every other model (all OpenAI, Gemini, and `openai_compat` models, and any Anthropic id not in the table) needs `--price-in` and `--price-out` (USD per million tokens, `CONDUCTOR_PRICE_IN` and `CONDUCTOR_PRICE_OUT`). Without them the run refuses to start, from the CLI, the MCP server, and the worker alike. The override is stored on `RunStarted`, so a resume enforces the same cap. Gemini was priced at zero before this change. It is no longer: a Gemini free-tier user passes 0 and 0 on purpose.

**Cache key.** The key is the hash of provider, model, system prompt, messages, tool schemas, sampling settings, and cache salt. It also covers the response schema and the `openai_compat` base URL, but only when they are set, so every key computed before this change is unchanged and old cache rows still hit. Two providers, two models, or two servers hosting the same model id never share an entry. A hit is recorded as before (`cached: true`, billed at zero, `attempts: 0`).

**Fallback is a chain.** `--fallback anthropic:A,openai:B` tries each entry in order after the previous one gave up (after its own retries). An entry without a model reuses the run's model, so the old `--fallback groq` still works. `fallback_from` is still the primary's name. `provider` and `model` on the response are the ones that answered, and the dollar estimate uses that model's price.

**Wrapping order.** `build_provider` returns:

```text
Router(candidates)                  the (provider, model) list the budget projection prices
  StructuredOutputProvider          validate the final answer, one repair
    ProviderChain                   primary, then each fallback
      RetryingProvider(adapter)     per provider
```

The loop wraps that stack in `CachingProvider`, so a cached response has already been validated.

**Replay never calls a provider.** `conductor replay` and the replay-determinism suite fold recorded events. The new fields (`attempts`, `repaired`, `base_url`, `price`, `response_schema`) are read with defaults, so logs recorded before this change still fold to the same state.

## Alternatives considered

**A provider SDK per vendor, or a multi-provider SDK such as LiteLLM.** That would be less code. It was rejected because the adapters are where the event log's guarantees live: what is cached, which raw blocks are echoed, how usage is counted, and what an error contains. Three small adapters over `httpx` are easy to read and to pin with fixture tests. A dependency would hide those choices and add an upgrade surface.

**Retries in the loop instead of the adapter stack.** Rejected. A retry at the loop level would sit across an event append, and every retry would need care not to duplicate `ModelRequested`. Inside `complete` it is invisible to the log except as a count.

**Estimating input tokens from characters divided by four.** Rejected for enforcement. It is closer to typical counts, but it is not an upper bound, and the point of the check is never to overspend. The byte bound is pessimistic, and on small default budgets it refuses earlier. `--max-dollars` and `--max-tokens` are the levers.

## Consequences

- `openai_compat` is the path for a self-hosted model, including the checkpoint milestone 7 will train. Pointing a run at it is `--model openai_compat:NAME --base-url URL --price-in 0 --price-out 0`.
- Running an OpenAI or Gemini model needs a price on the command line or in `.env`. That is friction on purpose.
- Provider request shapes are pinned by fixtures in `tests/fixtures/providers/`, written from each provider's documented format. They are not captures of live traffic. The optional `live` tests (`uv run pytest -m live`, a fraction of a cent each, never in CI) are what confirm a provider still accepts them.
- `RunStarted` gained `base_url`, `price`, and `response_schema`; the run config gained `retry_attempts`. `schemas/` and both languages' contract tests changed with them.
