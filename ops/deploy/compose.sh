#!/bin/bash
# docker compose with the production files and env (run as root on the node):
#   sudo /opt/conductor/ops/deploy/compose.sh ps
# The secrets env exists after conductor.service has started (ops/deploy/start.sh).
set -euo pipefail
cd /opt/conductor
exec docker compose \
  -f docker-compose.yml -f docker-compose.prod.yml \
  --env-file /etc/conductor/config.env --env-file /run/conductor/secrets.env \
  --profile observe "$@"
