"""The Cloud Agent boot script has to reach Docker as the agent user.

dockerd creates the socket as root:docker mode 660. On the saved image this
user is not in that group, so an unprivileged `docker info` fails and a
`set -e` start script exits before Postgres is up.
"""

import json
from pathlib import Path


def test_start_grants_the_agent_user_access_to_the_docker_socket() -> None:
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / ".cursor" / "environment.json").read_text(encoding="utf-8"))
    start = config["start"]
    install = config["install"]
    # Readiness has to use root. The unprivileged client cannot see the socket yet.
    assert "sudo docker info" in start
    assert "setfacl" in start
    assert "chmod 666" in start
    assert "docker compose up -d --wait" in start
    assert "conductor db init" in start
    # The next image build puts the user in the group and installs setfacl.
    # Start still repairs a saved image that has neither.
    assert "usermod -aG docker" in install
    assert "apt-get install -y acl" in install
