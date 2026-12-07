#!/bin/bash
# Start the production stack (conductor.service runs this on every boot).
#
# Secrets are read here, at start, from SSM Parameter Store SecureString
# parameters under /conductor/ with the instance role. They go to files in
# /run/conductor (tmpfs, root only) and reach containers as environment or
# compose secrets. They are never in the repository or the user data.
set -euo pipefail

cd /opt/conductor
set -a
. /etc/conductor/config.env
set +a

install -d -m 0700 /run/conductor
umask 077
aws ssm get-parameters-by-path --region "${CONDUCTOR_REGION}" --path /conductor/ \
  --with-decryption --output json > /run/conductor/parameters.json
python3 /opt/conductor/ops/deploy/secrets.py /run/conductor/parameters.json /run/conductor
rm -f /run/conductor/parameters.json

/opt/conductor/ops/deploy/compose.sh up -d --build --remove-orphans --wait
