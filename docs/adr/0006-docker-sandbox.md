# ADR 0006: Docker sandbox, local by default

## Status

Accepted. Extended by [ADR 0013](0013-sandbox.md).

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
- An eval task that declares a fixture server does not use that allowlist and does not add `NET_ADMIN`. The runner creates a Docker network with `--internal` for that attempt, starts the fixture container on it with the alias `fixture`, and writes `http://fixture:8080` into `fixture_url.txt`. Tool containers join that network as peers. An internal network has no route off itself, so the task can open the fixture and cannot open any other host. Tasks without a fixture stay on `--network none`. Before the attempt starts, a probe container on the same network retries the GET for about ten seconds. If it never succeeds, the attempt is failed and the detail is the probe output. The container and the network are removed when the attempt ends, and also when start fails. The host is not attached to the network; the checker reads files from the workspace mount. This replaced both `--network container:` (Docker Desktop does not share that loopback the way a Linux daemon does) and an in-container iptables allowlist (`NET_ADMIN`, and Desktop's VM does not enforce those rules the way Linux CI does). On a Linux daemon that still has iptables-legacy with FORWARD DROP, Docker 29 writes the bridge accept only to nftables and the legacy table black-holes traffic between containers on the new network. Conductor then inserts one legacy FORWARD accept for packets that both enter and leave that bridge, and deletes it on cleanup. That rule does not add a route off the internal network. Docker Desktop has no `iptables-legacy` on the host, so the step is skipped there.

The image is `docker/Dockerfile`, tagged `conductor-sandbox:local`. The guest program is mounted from the checkout so a tool-script change does not require a rebuild. The image itself is what knows how to drop privileges and install iptables rules.

## Consequences

- `conductor run` with no flag behaves as it did on Day 1.
- A workspace bind mount is not a disk quota. Filling `/workspace` can still grow the directory on the host. `/tmp` is capped, the file tool caps one write, and the disk-fill test mounts the workspace on a small loop filesystem to show a write past that size fails. A production quota on the run directory is still future work.
- Allowlist enforcement depends on iptables inside the container. A kernel that cannot load the filter in a container will fail the tool call instead of failing open.
- Tests that need the daemon are skipped when `docker info` fails. CI builds the image and runs them.

## Amendment (2026-12-05)

[ADR 0013](0013-sandbox.md) adds the gVisor runtime, more limits (no swap, a file-size limit, a per-call timeout), an egress allowlist through a proxy on an internal network (`--allow-host`, which supersedes the CIDR allowlist here), a warm pool that keeps one fresh container per call, and the Playwright `browser` tool.
