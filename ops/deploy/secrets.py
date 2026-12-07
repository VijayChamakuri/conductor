"""Write SSM parameters to files start.sh hands to docker compose.

    python3 secrets.py PARAMETERS_JSON OUT_DIR

PARAMETERS_JSON is `aws ssm get-parameters-by-path --path /conductor/
--with-decryption --output json`. Single-line values go to OUT_DIR/secrets.env
as KEY=VALUE; the GitHub App private key (multi-line PEM) goes to
OUT_DIR/github-app.pem, which compose mounts as a secret. Required
parameters missing from SSM stop the start. Values are never printed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# SSM name under /conductor/ -> environment variable, and whether it is required.
PARAMETERS = {
    "api-token": ("CONDUCTOR_API_TOKEN", True),
    "postgres-password": ("CONDUCTOR_PG_PASSWORD", True),
    "anthropic-api-key": ("ANTHROPIC_API_KEY", True),
    "github-webhook-secret": ("CONDUCTOR_GITHUB_WEBHOOK_SECRET", False),
    "github-oauth-client-secret": ("CONDUCTOR_GITHUB_OAUTH_CLIENT_SECRET", False),
    "playground-invite-codes": ("CONDUCTOR_PLAYGROUND_INVITE_CODES", False),
}
PRIVATE_KEY = "github-app-private-key"


def main(source: Path, out: Path) -> int:
    found = {
        item["Name"].removeprefix("/conductor/"): item["Value"]
        for item in json.loads(source.read_text())["Parameters"]
    }
    missing = [name for name, (_, required) in PARAMETERS.items() if required and name not in found]
    if missing:
        print(
            "missing SSM parameters: " + ", ".join(f"/conductor/{m}" for m in missing),
            file=sys.stderr,
        )
        return 1
    lines = []
    for name, (variable, _) in PARAMETERS.items():
        value = found.get(name, "")
        if "\n" in value or "'" in value:
            print(f"/conductor/{name} must be one line without single quotes", file=sys.stderr)
            return 1
        lines.append(f"{variable}='{value}'")
    pem = out / "github-app.pem"
    # An empty file still mounts: the API treats an empty key as "not configured".
    pem.write_text(found.get(PRIVATE_KEY, ""))
    os.chmod(pem, 0o644)  # read by the API container's non-root user; /run/conductor is 0700
    env = out / "secrets.env"
    env.write_text("\n".join(lines) + "\n")
    os.chmod(env, 0o600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1]), Path(sys.argv[2])))
