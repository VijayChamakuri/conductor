import os
from pathlib import Path

import httpx
import jsonschema
import pytest

from conductor.tools.base import ToolContext, ToolError, safe_workspace_path
from conductor.tools.executor import LocalExecutor
from conductor.tools.files import FILE_PARAMETERS, FileTool
from conductor.tools.http_tool import HTTP_PARAMETERS, HttpTool
from conductor.tools.shell import SHELL_PARAMETERS, ShellTool, scrub_env


def _ctx(tmp_path: Path, environ: dict[str, str] | None = None) -> ToolContext:
    return ToolContext(workspace=tmp_path, environ=environ if environ is not None else os.environ)


def test_schemas_accept_valid_calls_and_reject_missing_fields() -> None:
    jsonschema.validate({"command": "echo hi"}, SHELL_PARAMETERS)
    jsonschema.validate({"operation": "read", "path": "a.txt"}, FILE_PARAMETERS)
    jsonschema.validate(
        {"operation": "write", "path": "a.txt", "content": "hi"},
        FILE_PARAMETERS,
    )
    jsonschema.validate(
        {"operation": "patch", "path": "a.txt", "old_string": "a", "new_string": "b"},
        FILE_PARAMETERS,
    )
    jsonschema.validate({"method": "GET", "url": "https://example.com"}, HTTP_PARAMETERS)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({}, SHELL_PARAMETERS)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"path": "a.txt"}, FILE_PARAMETERS)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"method": "DELETE", "url": "https://example.com"}, HTTP_PARAMETERS)


def test_executor_turns_schema_violations_into_observations(tmp_path: Path) -> None:
    result = LocalExecutor().execute("shell", {}, _ctx(tmp_path))
    assert result.is_error
    assert "invalid arguments" in result.output


def test_file_operation_requirements_are_tool_errors(tmp_path: Path) -> None:
    """write/patch field rules live in code, not in top-level schema combinators."""

    ctx = _ctx(tmp_path)
    missing_content = LocalExecutor().execute(
        "file",
        {"operation": "write", "path": "a.txt"},
        ctx,
    )
    assert missing_content.is_error
    assert "content" in missing_content.output
    missing_patch = LocalExecutor().execute(
        "file",
        {"operation": "patch", "path": "a.txt"},
        ctx,
    )
    assert missing_patch.is_error
    assert "old_string" in missing_patch.output


def test_shell_runs_and_times_out(tmp_path: Path) -> None:
    tool = ShellTool()
    ok = tool.execute({"command": "printf hi"}, _ctx(tmp_path))
    assert ok.output == "hi"
    assert not ok.is_error
    timed_out = tool.execute({"command": "sleep 5", "timeout_seconds": 0.2}, _ctx(tmp_path))
    assert timed_out.is_error
    assert "timed out" in timed_out.output


def test_shell_nonzero_exit_is_an_error_observation(tmp_path: Path) -> None:
    result = ShellTool().execute({"command": "exit 3"}, _ctx(tmp_path))
    assert result.is_error
    assert "exited 3" in result.output


def test_shell_environment_drops_api_keys(tmp_path: Path) -> None:
    secret = "super-secret-value"
    environ = {**os.environ, "ANTHROPIC_API_KEY": secret, "PATH": os.environ.get("PATH", "")}
    assert "ANTHROPIC_API_KEY" not in scrub_env(environ)
    result = ShellTool().execute(
        {"command": "printf '%s' \"$ANTHROPIC_API_KEY\""},
        _ctx(tmp_path, environ),
    )
    assert secret not in result.output
    assert result.output == ""


def test_file_write_read_patch_and_escape(tmp_path: Path) -> None:
    tool = FileTool()
    ctx = _ctx(tmp_path)
    written = tool.execute(
        {"operation": "write", "path": "notes/hello.txt", "content": "hello"},
        ctx,
    )
    assert not written.is_error
    assert (tmp_path / "notes" / "hello.txt").read_text(encoding="utf-8") == "hello"
    read = tool.execute({"operation": "read", "path": "notes/hello.txt"}, ctx)
    assert read.output == "hello"
    patched = tool.execute(
        {
            "operation": "patch",
            "path": "notes/hello.txt",
            "old_string": "hello",
            "new_string": "hi",
        },
        ctx,
    )
    assert not patched.is_error
    assert (tmp_path / "notes" / "hello.txt").read_text(encoding="utf-8") == "hi"
    ambiguous = tool.execute(
        {
            "operation": "write",
            "path": "dup.txt",
            "content": "aa",
        },
        ctx,
    )
    assert not ambiguous.is_error
    twice = tool.execute(
        {"operation": "patch", "path": "dup.txt", "old_string": "a", "new_string": "b"},
        ctx,
    )
    assert twice.is_error
    assert "unique" in twice.output
    # The executor is what the loop calls. A path that leaves the workspace
    # becomes an error observation, not a crashed run.
    executor = LocalExecutor((tool,))
    escaped = executor.execute("file", {"operation": "read", "path": "../outside.txt"}, ctx)
    assert escaped.is_error
    absolute = executor.execute("file", {"operation": "read", "path": "/etc/passwd"}, ctx)
    assert absolute.is_error


def test_symlink_escape_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link").symlink_to(outside)
    with pytest.raises(ToolError):
        safe_workspace_path(workspace, "link/secret.txt")


def test_http_get_and_post_and_rejects_other_schemes(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, text="created")

    tool = HttpTool(client=httpx.Client(transport=httpx.MockTransport(handler)))
    result = tool.execute(
        {
            "method": "POST",
            "url": "https://example.test/hook",
            "headers": {"content-type": "text/plain"},
            "body": "ping",
        },
        _ctx(tmp_path),
    )
    assert not result.is_error
    assert result.output.startswith("HTTP 201")
    assert "created" in result.output
    assert seen[0].method == "POST"
    assert seen[0].content == b"ping"
    rejected = LocalExecutor((tool,)).execute(
        "http",
        {"method": "GET", "url": "file:///etc/passwd"},
        _ctx(tmp_path),
    )
    assert rejected.is_error
    assert "scheme" in rejected.output
