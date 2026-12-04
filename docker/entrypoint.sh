#!/bin/sh
# Root entrypoint. It installs the egress allowlist, then drops to the host
# user's uid so files written to the mounted workspace stay owned by them.
# The agent process does not keep NET_ADMIN: setpriv clears inherited caps.
set -eu

uid="${CONDUCTOR_UID:-1000}"
gid="${CONDUCTOR_GID:-1000}"

if [ -n "${CONDUCTOR_ALLOW_CIDRS:-}" ] || [ -n "${CONDUCTOR_ALLOW_ENDPOINTS:-}" ]; then
  iptables -P OUTPUT DROP
  iptables -A OUTPUT -o lo -j ACCEPT
  # Replies from an allowed host. Without this, the handshake never completes.
  iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  # Hostname allowlists need DNS. An IP:port fixture does not, so that mode
  # does not open port 53.
  if [ -n "${CONDUCTOR_ALLOW_CIDRS:-}" ]; then
    iptables -A OUTPUT -p udp --dport 53 -j ACCEPT
    iptables -A OUTPUT -p tcp --dport 53 -j ACCEPT
    old_ifs=$IFS
    IFS=','
    for cidr in $CONDUCTOR_ALLOW_CIDRS; do
      if [ -n "$cidr" ]; then
        iptables -A OUTPUT -d "$cidr" -j ACCEPT
      fi
    done
    IFS=$old_ifs
  fi
  if [ -n "${CONDUCTOR_ALLOW_ENDPOINTS:-}" ]; then
    old_ifs=$IFS
    IFS=','
    for spec in $CONDUCTOR_ALLOW_ENDPOINTS; do
      case "$spec" in
        *:*)
          ip=${spec%:*}
          port=${spec##*:}
          if [ -n "$ip" ] && [ -n "$port" ]; then
            iptables -A OUTPUT -d "$ip" -p tcp --dport "$port" -j ACCEPT
          fi
          ;;
      esac
    done
    IFS=$old_ifs
  fi
  # Reject, rather than drop, so a disallowed host fails in the tool output
  # instead of sitting until the tool timeout.
  iptables -A OUTPUT -p tcp -j REJECT --reject-with tcp-reset
  iptables -A OUTPUT -j REJECT --reject-with icmp-port-unreachable
fi

exec setpriv \
  --reuid="$uid" \
  --regid="$gid" \
  --clear-groups \
  --inh-caps=-all \
  -- "$@"
