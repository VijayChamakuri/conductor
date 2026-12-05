"""Runs inside the browser sandbox. Reads one JSON request on stdin, writes one result.

Like guest.py this must not import the conductor package. Chromium runs
without its own sandbox (`--no-sandbox`) because the container is the
sandbox and has no capabilities to give it. A proxy is used when
HTTPS_PROXY is set (the egress allowlist).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

WORKSPACE = Path("/workspace")
MAX_OUTPUT = 16_000


def _safe_path(raw: str) -> Path:
    if not raw or raw.startswith("/") or ".." in Path(raw).parts:
        raise ValueError("path must be relative to the workspace")
    if not raw.endswith(".png"):
        raise ValueError("screenshot path must end in .png")
    target = (WORKSPACE / raw).resolve()
    if WORKSPACE.resolve() not in target.parents:
        raise ValueError("path escapes the workspace")
    return target


def run(arguments: dict[str, Any]) -> tuple[str, bool]:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    steps = arguments.get("steps") or []
    timeout_ms = float(arguments.get("timeout_seconds", 15)) * 1000
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    lines: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"],
            proxy={"server": proxy} if proxy else None,
        )
        try:
            page = browser.new_page()
            page.set_default_timeout(timeout_ms)
            for index, step in enumerate(steps, start=1):
                action = step.get("action")
                try:
                    if action == "goto":
                        response = page.goto(str(step["url"]))
                        status = response.status if response is not None else "no response"
                        lines.append(f"{index}. goto {step['url']} -> {status}")
                    elif action == "click":
                        page.click(str(step["selector"]))
                        lines.append(f"{index}. clicked {step['selector']}")
                    elif action == "fill":
                        page.fill(str(step["selector"]), str(step.get("value", "")))
                        lines.append(f"{index}. filled {step['selector']}")
                    elif action == "text":
                        text = page.inner_text(str(step.get("selector") or "body"))
                        lines.append(f"{index}. text: {text}")
                    elif action == "screenshot":
                        target = _safe_path(str(step.get("path") or ""))
                        target.parent.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(target))
                        size = target.stat().st_size
                        lines.append(f"{index}. screenshot saved to {step['path']} ({size} bytes)")
                    else:
                        return "\n".join([*lines, f"{index}. unknown action {action!r}"]), True
                except (PlaywrightError, KeyError, ValueError) as exc:
                    message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                    return "\n".join([*lines, f"{index}. {action} failed: {message}"]), True
        finally:
            browser.close()
    return "\n".join(lines), False


def main() -> None:
    if "--ready" in sys.argv:
        print("conductor-ready", flush=True)
    try:
        request = json.load(sys.stdin)
        output, is_error = run(dict(request.get("arguments") or {}))
    except Exception as exc:  # the host turns this into a tool error
        output, is_error = f"{type(exc).__name__}: {exc}", True
    if len(output) > MAX_OUTPUT:
        output = output[:MAX_OUTPUT] + "\n...[truncated]"
    json.dump({"output": output, "is_error": is_error}, sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
