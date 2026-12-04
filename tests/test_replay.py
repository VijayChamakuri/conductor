from conductor.events import Event, EventType
from conductor.replay import model_response_from_event


def test_model_response_round_trip_keeps_provider_blocks() -> None:
    event = Event(
        seq=3,
        type=EventType.MODEL_RESPONDED,
        payload={
            "content": "hi",
            "tool_calls": [
                {"id": "toolu_1", "name": "shell", "arguments": {"command": "ls"}},
            ],
            "raw_content": [
                {"type": "thinking", "thinking": "", "signature": "sig-keep"},
                {"type": "tool_use", "id": "toolu_1", "name": "shell", "input": {"command": "ls"}},
            ],
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "reported_input_tokens": 40,
                "reported_output_tokens": 8,
                "estimated_cost_usd": "0",
            },
            "model": "claude-haiku-5-5",
            "provider": "anthropic",
            "cached": True,
            "stop_reason": "tool_use",
        },
    )
    response = model_response_from_event(event)
    assert response.cached is True
    assert response.input_tokens == 40
    assert response.output_tokens == 8
    assert response.raw_content[0]["signature"] == "sig-keep"
    assert response.tool_calls[0].arguments == {"command": "ls"}
