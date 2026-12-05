import sys
from uuid import UUID

from conductor.events import EventType
from conductor.loop import start_run
from conductor.mcp.executor import McpToolExecutor
from conductor.mcp.stdio import McpStdioClient
from conductor.models.fake import FakeProvider, ScriptStep
from conductor.store import Store
from conductor.tools.executor import LocalExecutor


def test_mcp_ping_is_an_ordinary_observation(store: Store, settings) -> None:  # type: ignore[no-untyped-def]
    client = McpStdioClient([sys.executable, "-m", "conductor.mcp.demo_server"])
    try:
        executor = McpToolExecutor(LocalExecutor(), client)
        names = [spec.name for spec in executor.specs()]
        assert "ping" in names
        assert "shell" in names
        provider = FakeProvider(
            script=(
                ScriptStep(tool_name="ping", arguments={}),
                ScriptStep(answer="pong"),
            )
        )
        state = start_run(
            store=store,
            provider=provider,
            executor=executor,
            task="Call ping.",
            settings=settings,
        )
    finally:
        client.close()
    assert state.status == "completed"
    observations = [
        event
        for event in store.load_events(UUID(str(state.run_id)))
        if event.type is EventType.OBSERVATION
    ]
    assert len(observations) == 1
    assert observations[0].payload["name"] == "ping"
    assert observations[0].payload["output"] == "pong"
    assert observations[0].payload["is_error"] is False
