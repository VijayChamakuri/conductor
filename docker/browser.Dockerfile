# Browser sandbox for the `browser` tool (ADR 0013). Built from docker/:
#   docker build -t conductor-browser:local -f docker/browser.Dockerfile docker
# The base image is multi-arch (linux/arm64 and linux/amd64) and ships the
# browsers. The Python package is pinned to the same Playwright release.
FROM mcr.microsoft.com/playwright/python:v1.65.0-noble

RUN python3 -m pip install --no-cache-dir --break-system-packages playwright==1.65.0

COPY entrypoint.sh /usr/local/bin/conductor-entrypoint
RUN chmod 755 /usr/local/bin/conductor-entrypoint

ENTRYPOINT ["/usr/local/bin/conductor-entrypoint"]
CMD ["sleep", "infinity"]
