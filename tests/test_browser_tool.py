"""The Playwright `browser` tool (ADR 0013).

The contract tests need nothing. The Docker tests serve a static page from a
container on an internal Docker network and drive it in the browser image;
nothing leaves the machine. They build conductor-browser:local on first use.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import jsonschema
import pytest

from conductor import contracts
from conductor.sandbox.browser import BROWSER_SPEC
from conductor.sandbox.docker_exec import DockerExecutor
from conductor.sandbox.fixture import DockerFixture
from conductor.sandbox.policy import SandboxPolicy
from conductor.tools.base import ToolContext

PAGE = """<!doctype html><html><body>
<h1 id="title">Conductor test page</h1>
<input id="name">
<button id="go" onclick="document.getElementById('out').textContent =
  'hello ' + document.getElementById('name').value">Go</button>
<p id="out"></p>
</body></html>"""

_DOCKER = subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0
needs_docker = pytest.mark.skipif(not _DOCKER, reason="Docker daemon is not available")


def test_the_browser_schema_is_the_committed_contract() -> None:
    committed = contracts.load("tools/browser.json")
    assert {
        key: value
        for key, value in committed.items()
        if key not in {"$schema", "title", "description"}
    } == BROWSER_SPEC.parameters
    assert committed["type"] == "object"
    assert not {"oneOf", "anyOf", "allOf"} & set(committed)


def test_the_demo_script_and_bad_arguments_against_the_schema() -> None:
    demo = json.loads(Path("docs/examples/browser-demo.json").read_text(encoding="utf-8"))
    jsonschema.validate(demo[0]["arguments"], contracts.load("tools/browser.json"))
    for bad in (
        {},
        {"steps": []},
        {"steps": [{"action": "eval", "script": "1"}]},
        {"steps": [{"action": "goto"}], "extra": True},
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, contracts.load("tools/browser.json"))


@pytest.fixture
def page() -> object:
    fixture = DockerFixture({"/page.html": PAGE}, image="conductor-sandbox:local")
    fixture.start()
    yield fixture
    fixture.stop()


@needs_docker
@pytest.mark.parametrize("pool_size", [0, 1])
def test_goto_fill_click_text_screenshot(
    page: DockerFixture, tmp_path: Path, pool_size: int
) -> None:
    executor = DockerExecutor(
        SandboxPolicy(network=page.network), pool_size=pool_size, browser=True
    )
    ctx = ToolContext(workspace=tmp_path, environ=os.environ)
    try:
        executor.prepare(tmp_path, os.environ)
        if pool_size:
            assert executor.pools["conductor-browser:local"].wait_full(120)
        result = executor.execute(
            "browser",
            {
                "steps": [
                    {"action": "goto", "url": "http://fixture:8080/page.html"},
                    {"action": "fill", "selector": "#name", "value": "sandbox"},
                    {"action": "click", "selector": "#go"},
                    {"action": "text", "selector": "#out"},
                    {"action": "screenshot", "path": "shots/page.png"},
                ]
            },
            ctx,
        )
    finally:
        executor.close()
    assert not result.is_error, result.output
    assert "text: hello sandbox" in result.output
    assert "screenshot saved to shots/page.png" in result.output
    assert (tmp_path / "shots" / "page.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    # The image is a file in the workspace, not bytes in the output.
    assert len(result.output) < 1000


@needs_docker
def test_the_browser_obeys_the_network_policy(tmp_path: Path) -> None:
    executor = DockerExecutor(SandboxPolicy(), browser=True)
    ctx = ToolContext(workspace=tmp_path, environ=os.environ)
    blocked = executor.execute(
        "browser", {"steps": [{"action": "goto", "url": "http://1.1.1.1/"}]}, ctx
    )
    assert blocked.is_error
    assert "goto failed" in blocked.output
    escape = executor.execute(
        "browser",
        {
            "steps": [
                {"action": "goto", "url": "about:blank"},
                {"action": "screenshot", "path": "../x.png"},
            ]
        },
        ctx,
    )
    assert escape.is_error
    assert "workspace" in escape.output


def test_the_browser_tool_is_opt_in() -> None:
    assert "browser" not in [spec.name for spec in DockerExecutor().specs()]
    assert "browser" in [spec.name for spec in DockerExecutor(browser=True).specs()]
