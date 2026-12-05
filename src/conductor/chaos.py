"""Kill a fake-provider run at one commit boundary and resume it.

The child is `python -m conductor`. The parent sends SIGKILL after the child
has reached the boundary and written a sentinel. That is a real process
death, not the in-process `CrashRequested` the demo flag uses.

`--cover` walks the four boundaries in order so a short CI run hits each
one. A larger N without `--cover` samples them with `random.Random(seed)`.
"""

from __future__ import annotations

import os
import random
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from conductor.replay import verify_log
from conductor.store import Store

POINTS = ("model", "model-responded", "tool", "observation")


def maybe_chaos(point: str, run_id: uuid.UUID) -> None:
    """Block until SIGKILL when this process was started as a chaos child."""

    wanted = os.environ.get("CONDUCTOR_CHAOS_AT", "").strip().lower()
    if wanted != point:
        return
    sentinel = os.environ.get("CONDUCTOR_CHAOS_SENTINEL", "")
    if sentinel:
        Path(sentinel).write_text(f"{run_id} {point}\n", encoding="utf-8")
        fd = os.open(sentinel, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    signal.pause()


class ChaosError(RuntimeError):
    pass


def boundaries(n: int, seed: int, *, cover: bool) -> list[str]:
    if n < 1:
        raise ChaosError("n must be >= 1")
    if cover:
        return [POINTS[index % len(POINTS)] for index in range(n)]
    rng = random.Random(seed)
    return [rng.choice(POINTS) for _ in range(n)]


def run_chaos(*, n: int, seed: int, cover: bool, database_url: str) -> list[str]:
    """Return one status line per run. Raise ChaosError if any run is wrong."""

    lines: list[str] = []
    store = Store(database_url)
    store.migrate()
    for index, point in enumerate(boundaries(n, seed, cover=cover)):
        run_id, killed = _kill_at(point)
        if killed not in {-signal.SIGKILL, 137}:
            # Popen.returncode is -SIGKILL. 137 is the shell convention.
            raise ChaosError(f"run {index} at {point} exited {killed}, expected SIGKILL")
        resumed = _run(["resume", run_id])
        if resumed.returncode != 0:
            detail = (resumed.stderr or resumed.stdout).strip()
            raise ChaosError(f"resume {run_id} after {point} failed: {detail}")
        events = store.load_events(uuid.UUID(run_id))
        problems = verify_log(events)
        if problems:
            raise ChaosError(f"replay {run_id} after {point}: " + "; ".join(problems))
        line = f"{index + 1}/{n} {run_id} {point} ok"
        print(line, flush=True)
        lines.append(line)
    print(f"chaos: ok {n}", flush=True)
    return lines


def _kill_at(point: str) -> tuple[str, int]:
    fd, name = tempfile.mkstemp(prefix="conductor-chaos-")
    os.close(fd)
    path = Path(name)
    try:
        proc = _spawn(
            [
                "run",
                "Create hello.txt",
                "--provider",
                "fake",
                "--model",
                "fake-model",
                "--sandbox",
                "local",
            ],
            point=point,
            sentinel=str(path),
        )
        deadline = time.monotonic() + 20
        run_id = ""
        while time.monotonic() < deadline:
            if path.stat().st_size:
                run_id = path.read_text(encoding="utf-8").split()[0]
                break
            if proc.poll() is not None:
                raise ChaosError(f"child exited {proc.returncode} before {point}")
            time.sleep(0.05)
        if not run_id:
            proc.kill()
            proc.wait(timeout=5)
            raise ChaosError(f"timed out waiting for chaos point {point}")
        os.kill(proc.pid, signal.SIGKILL)
        code = proc.wait(timeout=5)
        return run_id, code
    finally:
        path.unlink(missing_ok=True)


def _env(*, point: str = "", sentinel: str = "") -> dict[str, str]:
    env = os.environ.copy()
    env.pop("CONDUCTOR_CHAOS_AT", None)
    env.pop("CONDUCTOR_CHAOS_SENTINEL", None)
    env["CONDUCTOR_PROVIDER"] = "fake"
    env["CONDUCTOR_MODEL"] = "fake-model"
    env["CONDUCTOR_SANDBOX"] = "local"
    if point:
        env["CONDUCTOR_CHAOS_AT"] = point
        env["CONDUCTOR_CHAOS_SENTINEL"] = sentinel
    return env


_RESUME_TIMEOUT_SECONDS = 60


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [sys.executable, "-m", "conductor", *args],
            env=_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=_RESUME_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        command = " ".join(args)
        raise ChaosError(f"{command} timed out after {_RESUME_TIMEOUT_SECONDS}s") from exc


def _spawn(args: list[str], *, point: str, sentinel: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-m", "conductor", *args],
        env=_env(point=point, sentinel=sentinel),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
