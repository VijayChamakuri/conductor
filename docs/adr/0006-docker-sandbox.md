# ADR 0006: Docker sandbox, local by default

## Status

Accepted

## Context

Day 1 runs shell, file, and HTTP on the host, inside a per-run directory, with API keys removed from the shell environment. That is enough to develop the loop. It is not enough once a task can run a command the operator did not type. A fork bomb, a disk fill, or a request to an internal network should not be the host's problem.

Docker is available on the developer machines we care about (Docker Desktop on macOS, the GitHub Actions runner) and already used for Postgres. A second executor can implement the same `specs` / `execute` interface the loop already calls.

## Decision

`CONDUCTOR_SANDBOX` chooses the executor. The default is `local`.

Local stays the default because the Day 1 path is what a laptop run already uses, because Docker is optional, and because the eval smoke in CI has to prove the harness without depending on image pulls. Untrusted tasks, and any eval whose tasks you have not read, should pass `--sandbox docker`.

The Docker executor starts a new container per tool call:

- The run workspace is a bind mount at `/workspace`. Files survive the container, so a checker on the host can read them. Packages installed in the container do not survive the next call; the tasks in this set use the Python that is already in the image.
- The root filesystem is read-only. `/tmp` is a 16 MiB tmpfs. The file tool refuses a single write larger than 1 MiB.
- Capabilities are dropped. The entrypoint keeps `SETUID` and `SETGID` only long enough to become the host user's uid, then clears inherited capabilities. `NET_ADMIN` is added only when an egress allowlist is configured, and the tool process does not keep it.
- The process is not root. If the host user is root, the container uid is 1000.
- Memory, CPU, and a pid limit are set. A tool timeout kills that container.
- The container environment is an allowlist (`PATH`, `LANG`, `HOME=/tmp`, and the uid the entrypoint needs). It is not a copy of the host environment with a few names removed.
- Network is `none` unless `CONDUCTOR_SANDBOX_ALLOW` lists hosts or CIDRs. A non-empty list switches the container to the bridge and the entrypoint installs an iptables OUTPUT policy that drops everything except loopback, DNS, established replies, and those destinations.
- An eval task that declares a fixture server does not use that hostname allowlist. The runner starts the fixture as its own container on the default bridge and writes `http://<fixture ip>:8080` into `fixture_url.txt`. Tool containers join that same bridge. Their entrypoint installs an iptables OUTPUT policy that accepts TCP only to that address and port, and rejects everything else, so a blocked host fails in the tool output instead of hanging until the timeout. Tasks without a fixture stay on `--network none`. Before the attempt starts, a second container using that same rule must GET the fixture. If it cannot, the attempt is recorded as failed and the probe's output is the detail. The host process is not on this path; the checker reads files from the workspace mount. This replaced `--network container:<fixture>` plus `127.0.0.1`. That path worked on a Linux daemon, where the tool container shares the fixture's loopback. Docker Desktop on macOS does not. Its VM's localhost handling does not give the second container the loopback `docker exec` sees inside the fixture, and container-network mode has a history of being unsupported there. The default bridge is the path Desktop and Linux both use for one container to reach another.

The image is `docker/Dockerfile`, tagged `conductor-sandbox:local`. The guest program is mounted from the checkout so a tool-script change does not require a rebuild. The image itself is what knows how to drop privileges and install iptables rules.

## Consequences

- `conductor run` with no flag behaves as it did on Day 1.
- A workspace bind mount is not a disk quota. Filling `/workspace` can still grow the directory on the host. `/tmp` is capped, the file tool caps one write, and the disk-fill test mounts the workspace on a small loop filesystem to show a write past that size fails. A production quota on the run directory is still future work.
- Allowlist enforcement depends on iptables inside the container. A kernel that cannot load the filter in a container will fail the tool call instead of failing open.
- Tests that need the daemon are skipped when `docker info` fails. CI builds the image and runs them.
