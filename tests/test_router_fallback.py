from uuid import UUID

from conductor.events import EventType
from conductor.loop import start_run
from conductor.messages import ModelRequest, ModelResponse
from conductor.models.base import ProviderError
from conductor.models.fake import FakeProvider
from conductor.models.router import FallbackProvider
from conductor.store import Store
from conductor.tools.executor import LocalExecutor


class _Down:
    def complete(self, request: ModelRequest) -> ModelResponse:
        raise ProviderError("primary down")


def test_fallback_is_recorded_on_the_model_event(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    provider = FallbackProvider(
        primary=_Down(),
        fallback=FakeProvider(),
        primary_name="anthropic",
        fallback_name="fake",
    )
    state = start_run(
        store=store,
        provider=provider,
        executor=LocalExecutor(),
        task="Create hello.txt",
        settings=settings,
    )
    assert state.status == "completed"
    responded = [
        event
        for event in store.load_events(UUID(str(state.run_id)))
        if event.type is EventType.MODEL_RESPONDED
    ]
    assert responded[0].payload["provider"] == "fake"
    assert responded[0].payload["fallback_from"] == "anthropic"
    requested = [
        event
        for event in store.load_events(UUID(str(state.run_id)))
        if event.type is EventType.MODEL_REQUESTED
    ]
    assert requested[0].payload["provider"] == settings.provider


def test_primary_success_does_not_set_fallback_from() -> None:
    provider = FallbackProvider(
        primary=FakeProvider(),
        fallback=_Down(),
        primary_name="fake",
        fallback_name="ollama",
    )
    request = ModelRequest(
        provider="fake",
        model="fake-model",
        system="system",
        messages=(),
        tools=(),
        temperature=0,
        max_output_tokens=16,
        thinking="disabled",
        effort="low",
    )
    response = provider.complete(request)
    assert response.provider == "fake"
    assert response.fallback_from is None
