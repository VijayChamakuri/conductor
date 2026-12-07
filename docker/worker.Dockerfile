# Production worker (docker-compose.prod.yml, ADR 0018). Build from the repo root:
#   docker build -f docker/worker.Dockerfile .
#
# The worker starts sandbox containers through the host's Docker socket, so
# every path it hands Docker must exist on the host: the checkout is mounted
# at /opt/conductor and the workspaces at /srv/conductor/workspaces, both at
# the same paths as on the host. Only the dependencies live in the image;
# `conductor` itself is imported from the mounted checkout (PYTHONPATH).
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg git \
 && install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
    > /etc/apt/sources.list.d/docker.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends docker-ce-cli \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --extra deploy --extra swebench --no-install-project

ENV PATH=/venv/bin:$PATH PYTHONPATH=/opt/conductor/src
WORKDIR /opt/conductor
CMD ["python", "-m", "conductor", "worker", "--id", "node-worker", "--concurrency", "2"]
