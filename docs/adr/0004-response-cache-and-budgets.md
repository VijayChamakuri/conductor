# ADR 0004: Response cache and budget defaults

## Status

Accepted. Extended by [ADR 0012](0012-model-router.md): pre-call budget check and no zero price for Gemini.

## Context

The account this project is developed against has about $5 of Anthropic
credit. An agent loop can spend that in one bad run: a model that keeps
calling tools, a typo that selects Opus, a test suite that hits the network.
Eval reruns are the other leak. The same task, the same tool results, and a
second `conductor run` should not be a second bill.

## Decision

Two independent brakes, both on by default.

**Response cache.** `llm_cache` is keyed by the SHA-256 of the normalized
request: provider, model, system prompt, messages (including raw provider
blocks), tool schemas, temperature, max output tokens, thinking mode, and
effort. A hit returns the stored response and does not call the provider.
The loop records the step with `cached: true` and a billed cost of zero, so
a rerun does not consume the dollar cap or the token cap. The step cap still
counts, because a cached loop that never stopped would still be a bug, and
the original run already fit in the same step cap.

The cache row is committed inside `complete`, before the event is appended.
Resume after a crash between those two writes reads the cache.

The cache is shared across runs. That is what makes an eval rerun free. It
also means a tool that puts the current time in its output will miss the
cache on the next turn, which is the correct outcome: the request really
changed.

**Budgets.** Every run stores four caps on `RunStarted`:

| Cap | Default | What it counts |
| --- | --- | --- |
| `max_dollars` | `0.05` | Estimated USD, from `pricing.py` |
| `max_tokens` | `50000` | Billed input plus output tokens |
| `max_wall_seconds` | `120` | Active time recorded on model and tool events, not wall time while the process was dead |
| `max_steps` | `8` | Model calls. The tools that belong to a call still run. |

A hundred runs that each hit the dollar cap are $5. A normal Haiku 5.5 run
with thinking disabled is a fraction of a cent, so the cap is a backstop,
not the expected cost. Caps are checked before the next model call and
before the next tool. The call that crosses the line is recorded. The
following action is not taken, and a `BudgetExceeded` event is appended
with the reason (`max_dollars`, `max_tokens`, `max_wall_seconds`, or
`max_steps`). One model call can land slightly over the dollar cap, because
the token count arrives with the response. The alternative is refusing to
record a call we already paid for.

Unknown model ids are priced at the highest rate in the table ($10 / $50
per million tokens, the top of the public Claude list on 2026-12-03).
Under-counting would walk through the cap. Ollama, Groq, and the fake
provider are priced at $0. Gemini and other models without a row need an explicit
price (ADR 0012). Their
step, token, and wall caps still apply. Add a row to `pricing.py` before
pointing those providers at a paid tier.

Resume uses the caps stored on the run, not whatever the shell happens to
export now. Tightening the environment must not change the contract of a
run that already started, and loosening it must not let a paused run spend
more than it was allowed to.

## Consequences

- Tests and CI use the fake provider and never need a key. The cache and
  the caps are still exercised, including a dollar-cap test that prices the
  fake transcript as Haiku.
- `conductor show` prints the estimated cost. It is an estimate. The
  provider's invoice is the bill. The table is dated in `pricing.py` so a
  price change is a deliberate edit.
- Cache hits hide provider outages on reruns, which is what we want for
  eval and the wrong thing if you were trying to measure latency. Latency
  numbers do not belong in this cache.
