"""Canonical JSON for identities that must survive a retry.

Cache keys and tool idempotency keys are hashes of request data. If key order
or whitespace changed the hash, a resumed step would look new and we would
pay for it again or apply it twice.
"""

from __future__ import annotations

import json
from typing import Any


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, tuple):
        return list(value)
    raise TypeError(f"cannot canonicalize {type(value).__name__}")
