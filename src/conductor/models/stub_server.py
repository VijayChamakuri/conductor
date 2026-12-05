"""A tiny OpenAI-compatible server for tests and a local `openai_compat` check.

It answers `POST /v1/chat/completions` from a script indexed by how many
assistant turns the request already has, like the fake provider: turn 0
writes hello.txt with the file tool, later turns give the final answer. When
the request asks for `response_format: json_schema`, the answer is
`{"ok": true}`. No model, no key, no network beyond localhost.

    uv run python -m conductor.models.stub_server --port 8765

prints the base URL to pass as `--base-url`.
"""

from __future__ import annotations

import argparse
import json
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def scripted_completion(body: dict[str, Any]) -> dict[str, Any]:
    messages = body.get("messages") or []
    turn = sum(1 for message in messages if message.get("role") == "assistant")
    model = str(body.get("model") or "stub-model")
    if turn == 0:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_stub_0",
                    "type": "function",
                    "function": {
                        "name": "file",
                        "arguments": json.dumps(
                            {
                                "operation": "write",
                                "path": "hello.txt",
                                "content": "hello from conductor\n",
                            }
                        ),
                    },
                }
            ],
        }
        finish = "tool_calls"
    else:
        wants_json = (body.get("response_format") or {}).get("type") == "json_schema"
        content = json.dumps({"ok": True}) if wants_json else "Wrote hello.txt."
        message = {"role": "assistant", "content": content}
        finish = "stop"
    return {
        "id": f"chatcmpl-stub-{turn}",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
    }


class StubServer:
    """Run the stub on a background thread. `requests` holds every body received."""

    def __init__(
        self, port: int = 0, *, gemini_responses: list[tuple[int, dict[str, Any]]] | None = None
    ) -> None:
        self.requests: list[dict[str, Any]] = []
        stub = self
        gemini_script = deque(gemini_responses or ())

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path.startswith("/v1beta/models/") and self.path.endswith(
                    ":generateContent"
                ):
                    stub.requests.append(body)
                    if gemini_script:
                        status, response = gemini_script.popleft()
                        self._send(status, response)
                    else:
                        self._send(500, {"error": {"message": "Gemini stub script exhausted"}})
                    return
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._send(404, {"error": {"message": f"no route {self.path}"}})
                    return
                stub.requests.append(body)
                self._send(200, scripted_completion(body))

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def __enter__(self) -> StubServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenAI-compatible stub for openai_compat checks.")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with StubServer(args.port) as stub:
        print(f"stub listening; use --base-url {stub.base_url}", flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
