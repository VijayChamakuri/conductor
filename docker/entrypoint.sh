#!/bin/sh
# Root entrypoint. It installs the egress allowlist, then drops to the host
# user's uid so files written to the mounted workspace stay owned by them.
# The agent process does not keep NET_ADMIN: setpriv clears inherited caps.
set -eu

uid="${CONDUCTOR_UID:-1000}"
gid="${CONDUCTOR_GID:-1000}"

# Docker Desktop's VM often rejects the nft backend ("Could not fetch rule set
# generation id"). iptables-legacy talks to the filter table that VM has.
IPT=iptables
if [ -n "${CONDUCTOR_ALLOW_CIDRS:-}" ]; then
  if ! iptables -L OUTPUT >/dev/null 2>&1; then
    if iptables-legacy -L OUTPUT >/dev/null 2>&1; then
      IPT=iptables-legacy
    else
      echo "iptables cannot list OUTPUT in this container" >&2
      iptables -L OUTPUT >&2 || true
      iptables-legacy -L OUTPUT >&2 || true
      exit 1
    fi
  fi
  $IPT -P OUTPUT DROP
  $IPT -A OUTPUT -o lo -j ACCEPT
  # Replies from an allowed host. Without this, the handshake never completes.
  $IPT -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  $IPT -A OUTPUT -p udp --dport 53 -j ACCEPT
  $IPT -A OUTPUT -p tcp --dport 53 -j ACCEPT
  old_ifs=$IFS
  IFS=','
  for cidr in $CONDUCTOR_ALLOW_CIDRS; do
    if [ -n "$cidr" ]; then
      $IPT -A OUTPUT -d "$cidr" -j ACCEPT
    fi
  done
  IFS=$old_ifs
  # Reject, rather than drop, so a disallowed host fails in the tool output
  # instead of sitting until the tool timeout.
  $IPT -A OUTPUT -p tcp -j REJECT --reject-with tcp-reset
  $IPT -A OUTPUT -j REJECT --reject-with icmp-port-unreachable
fi

exec setpriv \
  --reuid="$uid" \
  --regid="$gid" \
  --clear-groups \
  --inh-caps=-all \
  -- "$@"
