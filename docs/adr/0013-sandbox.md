# ADR 0013: Sandbox: runtime, limits, egress allowlist, warm pool, browser

## Status

Accepted. Extends [ADR 0006](0006-docker-sandbox.md).

## Context

ADR 0006 gave tools a one-shot Docker container: no network by default, a read-only root, a pid and memory limit, and an environment built from an allowlist. Milestone 4 needs a stronger isolation option, an egress allowlist that cannot be bypassed from inside the sandbox, lower per-call latency, a browser tool, and tests that prove each property on every runtime we support. The owner's machine is an Apple Silicon Mac with Docker Desktop. CI is Ubuntu.

## Decision

**Runtime: `docker` (runc) by default, `gvisor` optional.** `--sandbox-runtime gvisor` (`CONDUCTOR_SANDBOX_RUNTIME`) adds `--runtime runsc` to every tool container. If runsc is not registered with Docker, the run fails at once with a message that says so and how to fix it; it never quietly falls back to runc. The blueprint allows gVisor or Firecracker; we chose gVisor. Firecracker needs KVM, a kernel and rootfs pipeline, and its own networking, and it does not run under Docker Desktop on Apple Silicon (no nested virtualization for it there). gVisor is a drop-in OCI runtime: the same images, flags, networks, and tests work under it, and it installs from an apt repository on Linux. It does not run on macOS either, so it is verified by the `sandbox-gvisor` CI job, not on the Mac.

**Limits, from run config, with safe defaults.** Every tool container gets:

- a read-only root, with the workspace as the only writable mount (plus a size-capped `/tmp`);
- `--cap-drop ALL`, keeping only SETUID and SETGID so the entrypoint can drop to the host uid, which removes them before the tool runs;
- `no-new-privileges` and a non-root user;
- `--pids-limit` (128), `--memory` (512m) with `--memory-swap` equal to it, so going over is an OOM kill rather than swapping, and `--cpus` (1);
- `--ulimit fsize` (64 MiB), so no single file can fill the disk;
- a per-call wall-time limit (`CONDUCTOR_SANDBOX_TIMEOUT`, 60s), after which the container is killed.

The Linux loop-mount disk-fill test from ADR 0006 stays. On a Mac it is the known failure, and the file-size limit test covers disk fill there.

**Egress: denied by default, allowlist through a proxy.** With no allowlist a tool container gets `--network none`. `--allow-host HOST` (repeatable; `CONDUCTOR_ALLOW_HOSTS`; stored on the run config) changes that for the run:

- An `EgressGateway` creates a Docker network with `--internal` (no route off it) and a proxy container.
- The proxy starts on the default bridge, its way out, and then joins the internal network as `egress-proxy`.
- Tool containers join only the internal network, with `HTTP_PROXY`/`HTTPS_PROXY` set to the proxy.
- The proxy (`sandbox/egress_proxy.py`) forwards `CONNECT` and absolute-form HTTP only to allowlisted hostnames (exact match, or `*.suffix`) and answers 403 to everything else without resolving it.

Sandboxes are given the proxy's IP address on the internal network rather than its DNS alias, because Docker's embedded resolver relies on NAT rules that gVisor's network stack does not apply. An address needs no lookup and adds no route. A direct connection from a sandbox has no route and usually no DNS. The proxy logs one line per decision: host, port, method, allowed. Each tool call's decisions are recorded on that call's `Observation` as `egress`. No path, header, or body is logged.

We considered a new `EgressAttempt` event type. It would need a migration of the closed event-type list in both languages and in the viewer for information that only ever belongs to one tool call, so it lives on the Observation instead. The ADR 0006 CIDR allowlist (`CONDUCTOR_SANDBOX_ALLOW`, iptables with NET_ADMIN) still works but is superseded by `--allow-host`.

**Warm pool: fresh container per call, startup off the call path.** `CONDUCTOR_SANDBOX_POOL` (default 2) containers per image are started ahead of time with the call's limits, mounts, network, and environment, running `sleep infinity` as the host uid:

- A call takes one, runs the tool with a single `docker exec` as the host uid, and the container is then destroyed in the background.
- No container serves two calls, so the blueprint's fresh-sandbox-per-call rule holds (a test checks that `/tmp` from one call is not visible to the next).
- A background thread refills the pool. The loop starts it when a run begins, so it fills while the first model call is in flight.
- When the pool is empty, a call runs cold with `docker run --rm`.

Every sandbox container and network is labeled with the owner's host and pid. `close` removes the owner's own. Building a Docker executor first removes those whose owning process on this host is gone (a killed worker).

**Browser tool.** `--browser` (`CONDUCTOR_SANDBOX_BROWSER`) adds a `browser` tool backed by `conductor-browser:local`, built from `docker/browser.Dockerfile`. That image is based on Microsoft's multi-arch (arm64 and amd64) Playwright image, with the Python package pinned to the same release. Because every call is a fresh container, one call is a list of steps on one page: `goto`, `click`, `fill`, `text`, `screenshot`. A screenshot is written to a workspace path and the result names the file; image bytes never go in the output. The browser uses the same network policy as every other tool, including the egress proxy. Chromium's own sandbox is off (`--no-sandbox`) because the container has no capabilities to give it; the container is the sandbox. The schema is `schemas/tools/browser.json`. The tool is opt-in because the image is large.

## Measurements

These are from the raw JSON in `evals/`, measured on an Apple M2, 8 cores, 8 GiB RAM, macOS, Docker Desktop 29.10.1 (linux/arm64 VM with 8 CPUs and 3.8 GiB), at commit `a468223`:

- `evals/warm-start.json` (`conductor bench warm-start --n 50 --runtime docker`): no-op tool call round trip, cold p50 301.4 ms / p95 315.6 ms; warm pool p50 229.6 ms / p95 242.3 ms.
- `evals/load.json` (`conductor bench load --runs 100 --workers 4`): 100 of 100 fake-provider runs completed through the API, 0 failed, 0 lost or duplicated steps, 68.16 runs/s, run latency p50 616.7 ms / p95 972.1 ms.

The warm pool saves about 72 ms at p50 here. Docker Desktop's `docker exec` path is itself most of what is left. gVisor numbers come from the CI job as an artifact and are not quoted as results.

## Consequences

- Tests in `tests/test_sandbox_security.py` run on every runtime the daemon has: docker locally and in CI, gVisor in `sandbox-gvisor` (pinned with `CONDUCTOR_TEST_RUNTIMES`, so a missing runsc fails rather than skips).
- An allowlisted run starts one proxy container and one network, which are removed at the end of the run. A pool keeps `size` idle containers per image while a run is active.
- Only HTTP(S) through a proxy is allowed out. Tools that ignore `HTTP_PROXY`, or use raw TCP, cannot reach an allowlisted host. That is deliberate.
- The browser image is about 2 GB; CI builds it in the `test` job.
