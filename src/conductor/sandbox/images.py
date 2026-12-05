"""Build a sandbox image from docker/ when it is not present yet."""

from __future__ import annotations

import subprocess
from pathlib import Path


def ensure_sandbox_image(image: str, *, dockerfile: str = "Dockerfile") -> None:
    inspect = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    )
    if inspect.returncode == 0:
        return
    context = _docker_context()
    subprocess.run(
        ["docker", "build", "-t", image, "-f", str(context / dockerfile), str(context)],
        check=True,
    )


def _docker_context() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "docker" / "Dockerfile"
        if candidate.is_file():
            return candidate.parent
    raise FileNotFoundError("docker/Dockerfile was not found. Run from a Conductor checkout.")
