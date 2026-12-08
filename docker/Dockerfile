# Tool sandbox. The root filesystem is mounted read-only at run time.
# This image exists so the entrypoint can install an egress allowlist as root
# and then drop to an unprivileged uid. The tool runner is mounted in, not
# baked in, so a guest-script change does not require a rebuild.
FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends iptables git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /usr/local/bin/conductor-entrypoint
RUN chmod 755 /usr/local/bin/conductor-entrypoint

ENTRYPOINT ["/usr/local/bin/conductor-entrypoint"]
CMD ["python", "-u", "/opt/conductor/guest.py"]
