"""Warm pool: started, idle containers so a tool call skips container startup.

Each pooled container is created with the call's limits, mounts, network,
and environment, and runs `sleep infinity` as the host uid. A tool call
takes one, runs its command with a single `docker exec`, and the container
is destroyed afterwards. No container ever serves two calls, so the
fresh-sandbox-per-call rule holds; the pool only moves container startup
off the call path. A background thread keeps `size` containers ready.

Every pool container is labeled with this host and process id. `close`
removes this process's containers; `remove_orphans` removes ones whose
owning process on this host is gone (a killed worker).
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import uuid
from collections import deque
from collections.abc import Callable

from conductor.sandbox.policy import SANDBOX_LABEL

OWNER_HOST = "conductor.owner_host"
OWNER_PID = "conductor.owner_pid"


def owner_labels() -> dict[str, str]:
    return {OWNER_HOST: socket.gethostname(), OWNER_PID: str(os.getpid())}


class WarmPool:
    def __init__(self, size: int, start_argv: Callable[[str], list[str]], *, prefix: str) -> None:
        self.size = size
        self._start_argv = start_argv
        self._prefix = prefix
        self._ready: deque[str] = deque()
        self._lock = threading.Lock()
        self._wanted = threading.Event()
        self._closed = threading.Event()
        self._thread: threading.Thread | None = None
        self.served_warm = 0
        self.served_cold = 0
        self.failures = 0

    def start(self) -> None:
        if self.size <= 0 or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._fill, name=f"{self._prefix}-pool", daemon=True)
        self._thread.start()
        self._wanted.set()

    def take(self) -> str | None:
        """A started container for one call, or None (the caller runs cold)."""

        with self._lock:
            name = self._ready.popleft() if self._ready else None
        if name is None:
            self.served_cold += 1
        else:
            self.served_warm += 1
        self._wanted.set()
        return name

    def ready_count(self) -> int:
        with self._lock:
            return len(self._ready)

    def wait_full(self, timeout: float) -> bool:
        """Test and bench seam: block until `size` containers are ready."""

        deadline = threading.Event()
        timer = threading.Timer(timeout, deadline.set)
        timer.start()
        try:
            while not deadline.is_set():
                if self.ready_count() >= self.size:
                    return True
                deadline.wait(0.05)
            return False
        finally:
            timer.cancel()

    def close(self) -> None:
        self._closed.set()
        self._wanted.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
        with self._lock:
            names = list(self._ready)
            self._ready.clear()
        if names:
            destroy(names)

    def _fill(self) -> None:
        while not self._closed.is_set():
            self._wanted.wait()
            self._wanted.clear()
            while not self._closed.is_set() and self.ready_count() < self.size:
                name = f"{self._prefix}-{uuid.uuid4().hex[:12]}"
                started = subprocess.run(
                    self._start_argv(name), capture_output=True, text=True, check=False
                )
                if started.returncode != 0:
                    self.failures += 1
                    destroy([name])
                    break
                with self._lock:
                    if self._closed.is_set():
                        destroy([name])
                        return
                    self._ready.append(name)


def destroy(names: list[str], *, wait: bool = True) -> None:
    """`docker rm -f` the containers. In the background when `wait` is False."""

    if not names:
        return
    argv = ["docker", "rm", "-f", *names]
    if wait:
        subprocess.run(argv, capture_output=True, check=False)
        return
    threading.Thread(
        target=subprocess.run,
        args=(argv,),
        kwargs={"capture_output": True, "check": False},
        daemon=True,
    ).start()


def remove_orphans() -> int:
    """Remove sandbox containers and networks whose owning process on this host is gone."""

    host = socket.gethostname()
    listed = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label={SANDBOX_LABEL}",
            "--format",
            f'{{{{.ID}}}} {{{{.Label "{OWNER_HOST}"}}}} {{{{.Label "{OWNER_PID}"}}}}',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    dead = [
        cid
        for cid, owner, pid in _rows(listed.stdout)
        if owner == host and pid.isdigit() and not _alive(int(pid))
    ]
    destroy(dead)
    networks = subprocess.run(
        [
            "docker",
            "network",
            "ls",
            "--filter",
            f"label={SANDBOX_LABEL}",
            "--format",
            f'{{{{.ID}}}} {{{{.Label "{OWNER_HOST}"}}}} {{{{.Label "{OWNER_PID}"}}}}',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    for nid, owner, pid in _rows(networks.stdout):
        if owner == host and pid.isdigit() and not _alive(int(pid)):
            subprocess.run(["docker", "network", "rm", nid], capture_output=True, check=False)
    return len(dead)


def _rows(text: str) -> list[tuple[str, str, str]]:
    rows = []
    for line in text.splitlines():
        parts = line.split(" ")
        if len(parts) == 3:
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
