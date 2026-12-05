# Sandbox

Tools run on this machine by default (`--sandbox local`). `--sandbox docker` runs every tool call in a fresh container. The design and the reasons are in [ADR 0013](adr/0013-sandbox.md).

```zsh
docker build -t conductor-sandbox:local docker
uv run conductor run "Create hello.txt" --provider fake --sandbox docker --direct
```

## Flags and settings

| Flag | Env | Default | What it does |
| --- | --- | --- | --- |
| `--sandbox docker` | `CONDUCTOR_SANDBOX` | `local` | Run tools in containers |
| `--sandbox-runtime gvisor` | `CONDUCTOR_SANDBOX_RUNTIME` | `docker` | Run containers under gVisor (`runsc`), Linux only |
| `--allow-host HOST` (repeatable) | `CONDUCTOR_ALLOW_HOSTS` (comma-separated) | none | Hostnames the sandbox may reach through the egress proxy; `*.example.com` matches subdomains |
| `--browser` | `CONDUCTOR_SANDBOX_BROWSER` | off | Offer the Playwright `browser` tool |
| | `CONDUCTOR_SANDBOX_POOL` | `2` | Warm containers kept per image; `0` turns the pool off |
| | `CONDUCTOR_SANDBOX_TIMEOUT` | `60` | Seconds a single tool call may run |
| | `CONDUCTOR_SANDBOX_MEMORY` | `512m` | Memory limit; no swap |
| | `CONDUCTOR_SANDBOX_CPUS` | `1` | CPU quota |
| | `CONDUCTOR_SANDBOX_PIDS` | `128` | Process limit |

The runtime, allowlist, timeout, and browser choice are stored on the run, so a resume (or another worker) uses the same sandbox.

## Limits every container gets

- Read-only root filesystem. The workspace (`/workspace`) is the only writable mount, plus a 16 MB `/tmp`.
- Runs as your uid, never root. All capabilities are dropped, and `no-new-privileges` is set.
- Process, memory (no swap: going over is an OOM kill), and CPU limits.
- No single file may exceed 64 MiB.
- Each call is killed at the timeout.
- The environment is built from an allowlist. Your shell's keys and secrets are never copied in.

## Network

With no `--allow-host`, a tool container has no network at all.

With an allowlist, the run gets an internal Docker network and a small proxy container. The proxy is the only member of that network with a way out. Tool containers get `HTTP_PROXY` and `HTTPS_PROXY`, and the proxy forwards only to listed hostnames, answering 403 to anything else. Each tool call's decisions (host, port, method, allowed) are recorded on its `Observation` in the event log as `egress`. No paths, headers, or bodies are recorded.

```zsh
uv run conductor run "Fetch the example page" --provider fake --sandbox docker --allow-host example.com --direct
```

A tool that ignores `HTTP_PROXY`, or opens raw TCP, cannot get out even to a listed host.

## Warm pool

Each tool call still gets a brand-new container that is destroyed afterwards. The pool starts those containers before they are needed, so a call is one `docker exec` instead of a container start. It refills in the background. Containers and networks are labeled with the owning process, and ones left by a killed worker are removed the next time a Docker executor starts.

```zsh
uv run conductor bench warm-start --n 50 --runtime docker
```

writes `evals/warm-start.json`: cold and warm p50/p95, the exact command, the git sha, and the machine.

## Browser tool

```zsh
docker build -t conductor-browser:local -f docker/browser.Dockerfile docker
```

The image is based on Microsoft's Playwright image for linux/arm64 and linux/amd64. A `browser` call is a list of steps run on one page: `goto` (a URL), `click` and `fill` (CSS selectors), `text` (read a selector, default `body`), and `screenshot` (save a `.png` to a workspace path). Pages do not persist between calls. The schema is `schemas/tools/browser.json`. The browser obeys the same network policy as every other tool.

A demo with the fake provider and a page served from this machine:

```zsh
uv run python -m http.server 8766 --bind 0.0.0.0 --directory docs/examples
```

and in a second terminal:

```zsh
CONDUCTOR_FAKE_SCRIPT=docs/examples/browser-demo.json uv run conductor run "Open the demo page" --provider fake --model fake-model --sandbox docker --browser --allow-host host.docker.internal --direct
```

`CONDUCTOR_FAKE_SCRIPT` points the fake provider at a script in the eval `gold.json` format, for direct runs.

## gVisor (Linux)

gVisor does not run on macOS. On Linux, install runsc from the official repository and register it with Docker:

```zsh
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" | sudo tee /etc/apt/sources.list.d/gvisor.list
sudo apt-get update
sudo apt-get install -y runsc
sudo runsc install
sudo systemctl restart docker
uv run conductor run "Create hello.txt" --provider fake --sandbox docker --sandbox-runtime gvisor --direct
```

Without runsc, `--sandbox-runtime gvisor` stops with an error that says so. It never falls back to runc. The `sandbox-gvisor` CI job runs the security tests and a warm-start bench under gVisor.

## Security tests

```zsh
uv run pytest -m "not live" tests/test_sandbox_security.py tests/test_browser_tool.py
```

They cover:

- Egress is denied by default. An allowlisted host is reachable and every other host is blocked. Bypassing the proxy fails.
- A fork bomb is contained, and a memory bomb is OOM-killed while the worker survives.
- A file cannot outgrow the size limit.
- The tool runs as non-root with no capabilities on a read-only root.
- A secret in the worker's environment never reaches the sandbox, a prompt, an event, or an OTel span.

They run on every runtime the Docker daemon has registered.
