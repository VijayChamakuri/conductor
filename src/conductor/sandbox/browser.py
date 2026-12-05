"""The `browser` tool: Playwright (Chromium) in its own sandbox image.

Every tool call is a fresh container, so a page does not survive between
calls. One call is therefore a short script: `steps` run in order on one
page, starting with `goto`. A screenshot is written into the workspace and
the result names the file; image bytes are never put in the output.

The browser obeys the same network policy as every other tool: no network
by default, and through the egress proxy when an allowlist is set.
"""

from __future__ import annotations

from typing import Any

from conductor.messages import ToolSpec

BROWSER_IMAGE = "conductor-browser:local"

BROWSER_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": 20,
            "description": "Actions on one page, in order. Start with goto.",
            "items": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["goto", "click", "fill", "text", "screenshot"],
                    },
                    "url": {"type": "string", "description": "goto: http or https URL."},
                    "selector": {
                        "type": "string",
                        "description": "click, fill, text: a CSS selector. text: default body.",
                    },
                    "value": {"type": "string", "description": "fill: the text to type."},
                    "path": {
                        "type": "string",
                        "description": "screenshot: workspace-relative .png path.",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        "timeout_seconds": {
            "type": "number",
            "minimum": 1,
            "maximum": 60,
            "description": "Per-step timeout. Default 15.",
        },
    },
    "required": ["steps"],
    "additionalProperties": False,
}

BROWSER_SPEC = ToolSpec(
    name="browser",
    description=(
        "Drive a headless Chromium page in a sandbox. Steps run in order on one page: "
        "goto a URL, click or fill CSS selectors, read text, or save a screenshot to a "
        "workspace path. The page does not persist between calls."
    ),
    parameters=BROWSER_PARAMETERS,
)
