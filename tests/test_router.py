"""The router, with mocked HTTP only. No test here reaches a real provider.

- Adapter contracts: the exact outgoing body for each provider (fixtures in
  tests/fixtures/providers/), where the key goes, and parsing of recorded
  responses.
- Retries with a fake clock, structured output and its repair, cache keys
  across providers, fallback across providers, and openai_compat end to end
  against a local stub server through `conductor run --direct`.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from typer.testing import CliRunner

from conductor import cli
from conductor.config import Settings
from conductor.events import EventType
from conductor.loop import start_run
from conductor.messages import Message, ModelRequest, ModelResponse
from conductor.models.anthropic import AnthropicProvider
from conductor.models.base import ProviderError, RetryableProviderError, StructuredOutputError
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.models.gemini import GeminiProvider, gemini_schema
from conductor.models.http import retry_after_seconds
from conductor.models.openai_compat import OpenAICompatProvider
from conductor.models.retry import RetryingProvider, RetryPolicy
from conductor.models.router import (
    CachingProvider,
    build_provider,
    parse_model_spec,
    request_cache_key,
    split_model,
)
from conductor.models.structured import StructuredOutputProvider
from conductor.models.stub_server import StubServer
from conductor.store import Store
from conductor.tools.executor import LocalExecutor
from tests.provider_fixtures import ANSWER_SCHEMA, canonical_request, load_fixture

KEY = "test-key-not-real"
Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    """A MockTransport that answers from a script and keeps every request."""

    def __init__(self, *answers: httpx.Response | Exception | Handler) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if callable(answer) and not isinstance(answer, httpx.Response):
            return answer(request)
        return answer

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def client(self, base_url: str) -> httpx.Client:
        return httpx.Client(base_url=base_url, transport=self.transport())

    def body(self, index: int = -1) -> Any:
        return json.loads(self.requests[index].content)


def ok(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=payload)


def no_sleep_policy(attempts: int = 3) -> tuple[RetryPolicy, list[float]]:
    sleeps: list[float] = []
    return RetryPolicy(max_attempts=attempts, sleep=sleeps.append, rng=random.Random(7)), sleeps


# --- adapter contracts ---------------------------------------------------


def test_anthropic_contract() -> None:
    recorder = Recorder(ok(load_fixture("anthropic.response.json")))
    provider = AnthropicProvider(api_key=KEY, client=recorder.client("https://api.anthropic.com"))
    response = provider.complete(canonical_request("anthropic", "MODEL_A"))
    sent = recorder.requests[0]
    assert sent.url.path == "/v1/messages"
    assert sent.headers["x-api-key"] == KEY
    assert KEY not in str(sent.url)
    assert recorder.body() == load_fixture("anthropic.request.json")
    assert response.content == "Listing files."
    assert [(call.id, call.name, call.arguments) for call in response.tool_calls] == [
        ("toolu_fixture_1", "shell", {"command": "ls"})
    ]
    assert (response.input_tokens, response.output_tokens) == (120, 18)
    assert response.provider == "anthropic"


def test_anthropic_structured_output_is_a_forced_tool() -> None:
    recorder = Recorder(ok(load_fixture("anthropic.structured.response.json")))
    provider = AnthropicProvider(api_key=KEY, client=recorder.client("https://api.anthropic.com"))
    request = canonical_request("anthropic", "MODEL_A", tools=False, response_schema=ANSWER_SCHEMA)
    response = provider.complete(request)
    assert recorder.body() == load_fixture("anthropic.structured.request.json")
    assert json.loads(response.content) == {"ok": True, "note": "done"}
    assert response.tool_calls == ()
    assert all(block.get("name") != "structured_output" for block in response.raw_content)


def test_anthropic_with_tools_and_a_schema_must_call_some_tool() -> None:
    from conductor.models.anthropic import build_anthropic_body

    with_tools = build_anthropic_body(
        canonical_request("anthropic", "MODEL_A", response_schema=ANSWER_SCHEMA)
    )
    assert with_tools["tool_choice"] == {"type": "any"}
    assert [tool["name"] for tool in with_tools["tools"]] == ["shell", "file", "structured_output"]
    thinking = build_anthropic_body(
        replace(
            canonical_request("anthropic", "MODEL_A", response_schema=ANSWER_SCHEMA),
            thinking="adaptive",
        )
    )
    assert thinking["tool_choice"] == {"type": "auto"}


def test_openai_contract() -> None:
    recorder = Recorder(ok(load_fixture("openai.response.json")))
    provider = OpenAICompatProvider(
        provider_name="openai",
        api_key=KEY,
        base_url="https://api.openai.com/v1",
        client=recorder.client("https://api.openai.com/v1"),
        dialect="openai",
    )
    response = provider.complete(canonical_request("openai", "MODEL_O"))
    sent = recorder.requests[0]
    assert sent.url.path == "/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert recorder.body() == load_fixture("openai.request.json")
    assert [(call.id, call.name, call.arguments) for call in response.tool_calls] == [
        ("call_fixture_1", "shell", {"command": "ls"})
    ]
    assert (response.input_tokens, response.output_tokens) == (110, 16)


def test_openai_structured_output_is_json_schema_response_format() -> None:
    recorder = Recorder(ok(load_fixture("openai.structured.response.json")))
    provider = OpenAICompatProvider(
        provider_name="openai",
        api_key=KEY,
        base_url="https://api.openai.com/v1",
        client=recorder.client("https://api.openai.com/v1"),
        dialect="openai",
    )
    request = canonical_request("openai", "MODEL_O", response_schema=ANSWER_SCHEMA)
    response = provider.complete(request)
    assert recorder.body() == load_fixture("openai.structured.request.json")
    assert json.loads(response.content) == {"ok": True, "note": "done"}


def test_openai_compat_contract_without_a_key_sends_no_authorization() -> None:
    recorder = Recorder(ok(load_fixture("openai_compat.response.json")))
    provider = OpenAICompatProvider(
        provider_name="openai_compat",
        api_key="",
        base_url="http://127.0.0.1:9/v1",
        client=recorder.client("http://127.0.0.1:9/v1"),
    )
    response = provider.complete(canonical_request("openai_compat", "MODEL_C"))
    assert "authorization" not in recorder.requests[0].headers
    assert recorder.body() == load_fixture("openai_compat.request.json")
    # This server returns arguments as an object, not a JSON string.
    assert response.tool_calls[0].arguments == {"command": "ls"}
    assert response.provider == "openai_compat"


def test_openai_compat_falls_back_to_a_prompt_when_json_schema_is_refused() -> None:
    recorder = Recorder(
        httpx.Response(400, json={"error": {"message": "response_format is not supported"}}),
        ok(load_fixture("openai.structured.response.json")),
    )
    provider = OpenAICompatProvider(
        provider_name="openai_compat",
        api_key="",
        base_url="http://127.0.0.1:9/v1",
        client=recorder.client("http://127.0.0.1:9/v1"),
    )
    request = canonical_request("openai_compat", "MODEL_C", response_schema=ANSWER_SCHEMA)
    response = provider.complete(request)
    assert "response_format" in recorder.body(0)
    assert recorder.body(1) == load_fixture("openai_compat.prompted.request.json")
    assert response.attempts == 2
    assert json.loads(response.content)["ok"] is True


def test_gemini_contract_key_in_a_header_never_the_url() -> None:
    recorder = Recorder(ok(load_fixture("gemini.response.json")))
    provider = GeminiProvider(
        api_key=KEY, client=recorder.client("https://generativelanguage.googleapis.com")
    )
    response = provider.complete(canonical_request("gemini", "MODEL_G"))
    sent = recorder.requests[0]
    assert sent.url.path == "/v1beta/models/MODEL_G:generateContent"
    assert sent.headers["x-goog-api-key"] == KEY
    assert KEY not in str(sent.url)
    assert recorder.body() == load_fixture("gemini.request.json")
    assert response.content == "Listing files."
    # Gemini sent no call id. It is derived from the turn and position.
    assert [(call.id, call.name, call.arguments) for call in response.tool_calls] == [
        ("call_1_0", "shell", {"command": "ls"})
    ]
    assert (response.input_tokens, response.output_tokens) == (105, 20)
    # The thought signature is kept so the next turn can echo it.
    assert any("thoughtSignature" in part for part in response.raw_content)


def test_gemini_structured_output_uses_response_schema_without_tools() -> None:
    recorder = Recorder(ok(load_fixture("gemini.structured.response.json")))
    provider = GeminiProvider(
        api_key=KEY, client=recorder.client("https://generativelanguage.googleapis.com")
    )
    request = canonical_request("gemini", "MODEL_G", tools=False, response_schema=ANSWER_SCHEMA)
    response = provider.complete(request)
    assert recorder.body() == load_fixture("gemini.structured.request.json")
    assert json.loads(response.content) == {"ok": True, "note": "done"}


def test_gemini_schema_keeps_only_what_gemini_accepts() -> None:
    reduced = gemini_schema(
        {
            "type": "object",
            "additionalProperties": False,
            "$schema": "x",
            "properties": {"a": {"type": ["string", "null"], "const": "x"}},
        }
    )
    assert reduced == {"type": "object", "properties": {"a": {"type": "string", "nullable": True}}}


def test_each_adapter_echoes_only_its_own_raw_blocks() -> None:
    from conductor.models.anthropic import assistant_blocks
    from conductor.models.gemini import gemini_contents

    gemini_turn = Message(
        role="assistant",
        content="hi",
        raw_content=({"text": "hi", "thoughtSignature": "sig"},),
    )
    anthropic_turn = Message(
        role="assistant", content="hi", raw_content=({"type": "text", "text": "hi"},)
    )
    assert assistant_blocks(gemini_turn) == [{"type": "text", "text": "hi"}]
    assert gemini_contents([anthropic_turn])[0]["parts"] == [{"text": "hi"}]
    assert gemini_contents([gemini_turn])[0]["parts"] == [{"text": "hi", "thoughtSignature": "sig"}]


def test_errors_never_carry_the_key() -> None:
    for build in (
        lambda client: AnthropicProvider(api_key=KEY, client=client),
        lambda client: GeminiProvider(api_key=KEY, client=client),
        lambda client: OpenAICompatProvider(
            provider_name="openai", api_key=KEY, base_url="https://x/v1", client=client
        ),
    ):
        recorder = Recorder(httpx.Response(401, text=f"bad key {KEY}"))
        provider = build(recorder.client("https://x/v1"))
        with pytest.raises(ProviderError) as caught:
            provider.complete(canonical_request("x", "m"))
        assert KEY not in str(caught.value)
        assert not isinstance(caught.value, RetryableProviderError)


# --- retries --------------------------------------------------------------


def _anthropic_with(recorder: Recorder, attempts: int = 3) -> tuple[RetryingProvider, list[float]]:
    policy, sleeps = no_sleep_policy(attempts)
    provider = AnthropicProvider(api_key=KEY, client=recorder.client("https://api.anthropic.com"))
    return RetryingProvider(provider, policy), sleeps


def test_429_and_5xx_are_retried_honoring_retry_after() -> None:
    recorder = Recorder(
        httpx.Response(429, headers={"retry-after": "2"}, text="slow down"),
        httpx.Response(503, text="busy"),
        ok(load_fixture("anthropic.response.json")),
    )
    provider, sleeps = _anthropic_with(recorder)
    response = provider.complete(canonical_request("anthropic", "MODEL_A"))
    assert len(recorder.requests) == 3
    assert response.attempts == 3
    assert sleeps[0] == 2.0
    # Full jitter for attempt 2: uniform in [0, base * 2].
    assert 0 <= sleeps[1] <= 1.0


def test_timeouts_and_connection_errors_are_retried() -> None:
    recorder = Recorder(
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("refused"),
        ok(load_fixture("anthropic.response.json")),
    )
    provider, sleeps = _anthropic_with(recorder)
    assert provider.complete(canonical_request("anthropic", "MODEL_A")).attempts == 3
    assert len(sleeps) == 2


def test_other_4xx_is_not_retried() -> None:
    recorder = Recorder(httpx.Response(400, text="bad request"))
    provider, sleeps = _anthropic_with(recorder)
    with pytest.raises(ProviderError) as caught:
        provider.complete(canonical_request("anthropic", "MODEL_A"))
    assert len(recorder.requests) == 1
    assert sleeps == []
    assert caught.value.attempts == 1


def test_retries_give_up_after_max_attempts_and_count_them() -> None:
    recorder = Recorder(httpx.Response(500, text="down"))
    provider, sleeps = _anthropic_with(recorder, attempts=4)
    with pytest.raises(ProviderError) as caught:
        provider.complete(canonical_request("anthropic", "MODEL_A"))
    assert len(recorder.requests) == 4
    assert len(sleeps) == 3
    assert caught.value.attempts == 4
    assert "gave up after 4 attempts" in str(caught.value)


def test_full_jitter_stays_inside_the_exponential_ceiling() -> None:
    policy = RetryPolicy(base_delay=0.5, max_delay=4.0, rng=random.Random(3))
    for attempt in range(1, 10):
        ceiling = min(4.0, 0.5 * 2 ** (attempt - 1))
        draws = [policy.delay(attempt, None) for _ in range(200)]
        assert all(0 <= draw <= ceiling for draw in draws)
        assert max(draws) > ceiling / 2
    assert policy.delay(1, 500.0) == policy.max_retry_after


def test_retry_after_reads_seconds_and_http_dates() -> None:
    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    assert retry_after_seconds(httpx.Headers({"retry-after": "7"})) == 7.0
    dated = httpx.Headers({"retry-after": "Sat, 05 Dec 2026 12:00:30 GMT"})
    assert retry_after_seconds(dated, now=now) == 30.0
    assert retry_after_seconds(httpx.Headers({"retry-after": "soon"})) is None
    assert retry_after_seconds(httpx.Headers({})) is None


def _anthropic_settings(settings: Settings, **changes: Any) -> Settings:
    return replace(
        settings,
        provider="anthropic",
        model="claude-haiku-5-5",
        anthropic_api_key=KEY,
        **changes,
    )


def _answer(text: str) -> dict[str, Any]:
    return {
        "model": "claude-haiku-5-5",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 50, "output_tokens": 5},
    }


def test_a_retried_step_is_one_event_pair_with_its_attempt_count(
    store: Store, settings: Settings
) -> None:
    recorder = Recorder(httpx.Response(503, text="busy"), ok(_answer("done")))
    policy, _sleeps = no_sleep_policy()
    priced = _anthropic_settings(settings)
    provider = build_provider(priced, transport=recorder.transport(), policy=policy)
    state = start_run(
        store=store, provider=provider, executor=LocalExecutor(), task="say done", settings=priced
    )
    assert state.status == "completed"
    events = store.load_events(UUID(str(state.run_id)))
    kinds = [event.type for event in events]
    assert kinds.count(EventType.MODEL_REQUESTED) == 1
    assert kinds.count(EventType.MODEL_RESPONDED) == 1
    responded = next(event for event in events if event.type is EventType.MODEL_RESPONDED)
    assert responded.payload["attempts"] == 2
    assert len(recorder.requests) == 2


# --- structured output -----------------------------------------------------


class Scripted:
    def __init__(self, *contents: str) -> None:
        self.contents = list(contents)
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            content=self.contents.pop(0),
            tool_calls=(),
            input_tokens=10,
            output_tokens=5,
            model=request.model,
            provider=request.provider,
            raw_content=(),
            stop_reason="end_turn",
        )


def test_an_invalid_answer_gets_one_repair_and_is_marked_repaired() -> None:
    inner = Scripted('{"note": "missing ok"}', '```json\n{"ok": true}\n```')
    request = canonical_request("fake", "m", tools=False, response_schema=ANSWER_SCHEMA)
    response = StructuredOutputProvider(inner).complete(request)
    assert json.loads(response.content) == {"ok": True}
    assert response.repaired is True
    assert response.attempts == 2
    assert (response.input_tokens, response.output_tokens) == (20, 10)
    repair_prompt = inner.requests[1].messages[-1].content
    assert "required property" in repair_prompt
    assert inner.requests[1].messages[-2].content == '{"note": "missing ok"}'


def test_a_second_invalid_answer_fails_the_step_with_a_typed_error() -> None:
    inner = Scripted("not json", "still not json")
    request = canonical_request("fake", "m", tools=False, response_schema=ANSWER_SCHEMA)
    with pytest.raises(StructuredOutputError) as caught:
        StructuredOutputProvider(inner).complete(request)
    assert caught.value.attempts == 2
    assert caught.value.error_type == "structured_output"


def test_no_schema_means_no_validation() -> None:
    inner = Scripted("free text")
    request = canonical_request("fake", "m", tools=False)
    assert StructuredOutputProvider(inner).complete(request).content == "free text"


def test_a_structured_run_fails_with_structured_output_on_run_failed(
    store: Store, settings: Settings
) -> None:
    provider = StructuredOutputProvider(
        FakeProvider(script=(ScriptStep(answer="nope"), ScriptStep(answer="still nope")))
    )
    state = start_run(
        store=store,
        provider=provider,
        executor=LocalExecutor(),
        task="answer",
        settings=replace(settings, response_schema=ANSWER_SCHEMA),
    )
    assert state.status == "failed"
    failed = store.load_events(UUID(str(state.run_id)))[-1]
    assert failed.payload["error_type"] == "structured_output"
    assert failed.payload["attempts"] == 2


# --- cache keys ------------------------------------------------------------


def test_cache_keys_never_collide_across_providers_models_endpoints_or_schemas() -> None:
    base = canonical_request("anthropic", "MODEL_A")
    variants = [
        base,
        replace(base, provider="openai"),
        replace(base, provider="gemini"),
        replace(base, provider="openai_compat"),
        replace(base, model="MODEL_B"),
        replace(base, provider="openai_compat", base_url="http://127.0.0.1:8000/v1"),
        replace(base, provider="openai_compat", base_url="http://127.0.0.1:8001/v1"),
        replace(base, response_schema=ANSWER_SCHEMA),
    ]
    keys = [request_cache_key(request) for request in variants]
    assert len(set(keys)) == len(keys)
    # A trailing slash is the same endpoint.
    assert (
        request_cache_key(
            replace(base, provider="openai_compat", base_url="http://127.0.0.1:8000/v1/")
        )
        == keys[5]
    )


def test_a_cached_response_for_one_provider_is_not_served_to_another(store: Store) -> None:
    first = Scripted("from anthropic")
    caching = CachingProvider(first, store, enabled=True)
    request = canonical_request("anthropic", "MODEL_A", tools=False)
    caching.complete(request)
    assert caching.would_hit(request)
    other = replace(request, provider="openai")
    assert not caching.would_hit(other)
    hit = caching.complete(request)
    assert hit.cached and hit.attempts == 0
    assert len(first.requests) == 1


# --- fallback across providers ----------------------------------------------


def _routed(routes: dict[str, Recorder]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes[request.url.host](request)

    return httpx.MockTransport(handler)


def test_fallback_chain_across_providers(store: Store, settings: Settings) -> None:
    anthropic = Recorder(httpx.Response(500, text="down"))
    openai = Recorder(
        ok(
            {
                "model": "MODEL_O",
                "choices": [
                    {"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 4},
            }
        )
    )
    policy, _sleeps = no_sleep_policy()
    priced = _anthropic_settings(
        settings,
        openai_api_key=KEY,
        fallback="openai:MODEL_O",
        price_in=Decimal("1"),
        price_out=Decimal("2"),
    )
    provider = build_provider(
        priced,
        transport=_routed({"api.anthropic.com": anthropic, "api.openai.com": openai}),
        policy=policy,
    )
    assert provider.candidates == (  # type: ignore[attr-defined]
        ("anthropic", "claude-haiku-5-5"),
        ("openai", "MODEL_O"),
    )
    state = start_run(
        store=store, provider=provider, executor=LocalExecutor(), task="say done", settings=priced
    )
    assert state.status == "completed"
    responded = next(
        event
        for event in store.load_events(UUID(str(state.run_id)))
        if event.type is EventType.MODEL_RESPONDED
    )
    assert responded.payload["provider"] == "openai"
    assert responded.payload["model"] == "MODEL_O"
    assert responded.payload["fallback_from"] == "anthropic"
    assert responded.payload["attempts"] == 4
    assert json.loads(openai.requests[0].content)["model"] == "MODEL_O"
    # Priced with the override for the model the table does not know.
    assert Decimal(responded.payload["usage"]["estimated_cost_usd"]) == Decimal("0.00004800")


def test_every_provider_failing_names_them_all() -> None:
    failing = Recorder(httpx.Response(400, text="no"))
    settings = Settings.from_env(
        {
            "CONDUCTOR_PROVIDER": "anthropic",
            "ANTHROPIC_API_KEY": KEY,
            "GEMINI_API_KEY": KEY,
            "CONDUCTOR_FALLBACK": "gemini:MODEL_G",
        }
    )
    provider = build_provider(settings, transport=failing.transport())
    with pytest.raises(ProviderError) as caught:
        provider.complete(canonical_request("anthropic", "claude-haiku-5-5"))
    assert "anthropic, gemini" in str(caught.value)
    assert caught.value.attempts == 2


def test_model_specs() -> None:
    assert split_model("openai:gpt-x") == ("openai", "gpt-x")
    assert split_model("openai_compat:llama3.2:3b") == ("openai_compat", "llama3.2:3b")
    assert split_model("llama3.2:3b") == (None, "llama3.2:3b")
    assert parse_model_spec("groq").model is None
    assert parse_model_spec("anthropic:claude-haiku-5-5").provider == "anthropic"


# --- CLI and openai_compat end to end ----------------------------------------

runner = CliRunner()


@pytest.fixture
def stub() -> Iterator[StubServer]:
    with StubServer() as server:
        yield server


def _run_id(output: str) -> str:
    return next(line for line in output.splitlines() if line.startswith("run_id: "))[8:]


def test_openai_compat_end_to_end_through_run_direct(
    store: Store, settings: Settings, stub: StubServer
) -> None:
    del store
    result = runner.invoke(
        cli.app,
        [
            "run",
            "Create hello.txt",
            "--model",
            "openai_compat:stub-model",
            "--base-url",
            stub.base_url,
            "--price-in",
            "0",
            "--price-out",
            "0",
            "--direct",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "status: completed" in result.stdout
    assert "provider: openai_compat  model: stub-model" in result.stdout
    written = settings.workspace_root / _run_id(result.stdout) / "hello.txt"
    assert written.read_text(encoding="utf-8") == "hello from conductor\n"
    assert [body["model"] for body in stub.requests] == ["stub-model", "stub-model"]
    assert {tool["function"]["name"] for tool in stub.requests[0]["tools"]} >= {"shell", "file"}


def test_openai_compat_structured_answer_through_run_direct(
    store: Store, stub: StubServer, tmp_path: Path
) -> None:
    del store
    schema = tmp_path / "answer.json"
    schema.write_text(json.dumps(ANSWER_SCHEMA), encoding="utf-8")
    result = runner.invoke(
        cli.app,
        [
            "run",
            "Create hello.txt",
            "--model",
            "openai_compat:stub-model",
            "--base-url",
            stub.base_url,
            "--price-in",
            "0",
            "--price-out",
            "0",
            "--response-schema",
            str(schema),
            "--direct",
        ],
    )
    assert result.exit_code == 0, result.output
    assert 'answer: {"ok": true}' in result.stdout
    assert stub.requests[-1]["response_format"]["json_schema"]["schema"] == ANSWER_SCHEMA


def test_run_refuses_an_unpriced_model_and_a_missing_base_url(store: Store) -> None:
    del store
    unpriced = runner.invoke(cli.app, ["run", "x", "--model", "openai:any-model", "--direct"])
    assert unpriced.exit_code == 1
    assert "--price-in" in f"{unpriced.stdout}{unpriced.stderr}"
    no_url = runner.invoke(
        cli.app,
        [
            "run",
            "x",
            "--model",
            "openai_compat:m",
            "--price-in",
            "0",
            "--price-out",
            "0",
            "--direct",
        ],
    )
    assert no_url.exit_code == 1
    assert "--base-url" in f"{no_url.stdout}{no_url.stderr}"
    half = runner.invoke(
        cli.app, ["run", "x", "--model", "openai:m", "--price-in", "1", "--direct"]
    )
    assert half.exit_code == 1
    assert "go together" in f"{half.stdout}{half.stderr}"
