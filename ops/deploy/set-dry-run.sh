#!/bin/bash
set -euo pipefail
case "${1:-}" in
  on) value=1 ;;
  off) value=0 ;;
  *) echo "usage: sudo $0 on|off" >&2; exit 2 ;;
esac
sed -i "s/^CONDUCTOR_GITHUB_DRY_RUN=.*/CONDUCTOR_GITHUB_DRY_RUN=${value}/" /etc/conductor/config.env
grep '^CONDUCTOR_GITHUB_DRY_RUN=' /etc/conductor/config.env
systemctl restart conductor
