"""An in-memory stand-in for the TypeScript API, for tests that must not need Node.

It answers the routes the CLI and the MCP server call, with bodies shaped
like schemas/api/. A created run reports `running` on its first GET and
`completed` after that, as if a worker had picked it up. Every create
request is checked against schemas/api/create_run_request.json.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import jsonschema

from conductor import contracts

NOW = "2026-12-05T00:00:00.000Z"


class StubApi:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self._send(200, {"ok": True, "database": "ok"})
                    return
                if self.path.startswith("/runs?") or self.path == "/runs":
                    self._send(200, {"runs": [stub.summary(run_id) for run_id in stub.runs]})
                    return
                match = re.fullmatch(r"/runs/([0-9a-f-]{36})", self.path)
                if match and match.group(1) in stub.runs:
                    self._send(200, stub.detail(match.group(1), advance=True))
                    return
                self._send(404, {"error": f"no route {self.path}"})

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/runs":
                    jsonschema.validate(body, contracts.load("api/create_run_request.json"))
                    self._send(201, stub.create(body))
                    return
                match = re.fullmatch(r"/runs/([0-9a-f-]{36})/(cancel|resume)", self.path)
                if not match or match.group(1) not in stub.runs:
                    self._send(404, {"error": "no run"})
                    return
                run_id, action = match.groups()
                status, payload = stub.act(run_id, action)
                self._send(status, payload)

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self) -> StubApi:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def create(self, spec: dict[str, Any]) -> dict[str, Any]:
        run_id = str(uuid.uuid4())
        self.created.append(spec)
        self.runs[run_id] = {"spec": spec, "polls": 0, "status": "running", "job": "queued"}
        return {"run_id": run_id, "job": self.job(run_id)}

    def job(self, run_id: str) -> dict[str, Any]:
        run = self.runs[run_id]
        return {
            "id": list(self.runs).index(run_id) + 1,
            "run_id": run_id,
            "kind": "run",
            "state": run["job"],
            "attempts": 0 if run["job"] == "queued" else 1,
            "max_attempts": 3,
            "lease_owner": None,
            "lease_expires_at": None,
            "last_error": None,
            "created_at": NOW,
            "updated_at": NOW,
        }

    def summary(self, run_id: str) -> dict[str, Any]:
        run = self.runs[run_id]
        return {
            "run_id": run_id,
            "task": run["spec"]["task"],
            "status": run["status"],
            "job_state": run["job"],
            "created_at": NOW,
            "updated_at": NOW,
        }

    def detail(self, run_id: str, *, advance: bool) -> dict[str, Any]:
        run = self.runs[run_id]
        if advance:
            run["polls"] += 1
            if run["status"] == "running" and run["job"] != "canceled" and run["polls"] >= 2:
                run["status"], run["job"] = "completed", "succeeded"
        spec = run["spec"]
        events: list[dict[str, Any]] = [
            {
                "seq": 1,
                "type": "RunStarted",
                "payload": {
                    "run_id": run_id,
                    "task": spec["task"],
                    "provider": spec["provider"],
                    "model": spec["model"],
                    "workspace": f"/tmp/{run_id}",
                    "system": "s",
                    "budget": spec["budget"],
                },
                "idempotency_key": None,
                "created_at": NOW,
            }
        ]
        if run["status"] == "completed":
            events.append(
                {
                    "seq": 2,
                    "type": "RunCompleted",
                    "payload": {"answer": "Wrote hello.txt in the workspace."},
                    "idempotency_key": None,
                    "created_at": NOW,
                }
            )
        if run["status"] == "failed":
            events.append(
                {
                    "seq": 2,
                    "type": "RunFailed",
                    "payload": {"error": "canceled via API"},
                    "idempotency_key": None,
                    "created_at": NOW,
                }
            )
        return {
            "run": {
                "run_id": run_id,
                "task": spec["task"],
                "status": run["status"],
                "workspace_dir": f"/tmp/{run_id}",
                "config": {},
                "created_at": NOW,
                "updated_at": NOW,
            },
            "job": self.job(run_id),
            "events": events,
        }

    def act(self, run_id: str, action: str) -> tuple[int, dict[str, Any]]:
        run = self.runs[run_id]
        if run["status"] != "running":
            return 409, {"error": f"run {run_id} is already {run['status']}"}
        if action == "cancel":
            run["status"], run["job"] = "failed", "canceled"
            return 200, {"run_id": run_id, "status": "failed", "job": self.job(run_id)}
        requeued = run["job"] not in {"queued", "running"}
        run["job"] = "queued"
        return (202 if requeued else 200), {
            "run_id": run_id,
            "job": self.job(run_id),
            "requeued": requeued,
        }
