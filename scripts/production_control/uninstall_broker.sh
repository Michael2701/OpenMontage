#!/usr/bin/env bash
# Remove the production-control broker (OWNER-RUN, root). Keeps the state database unless --purge.
# After removal, controlled projects run in in-process mode (supervised use only).
set -euo pipefail
PURGE=0; [ "${1:-}" = "--purge" ] && PURGE=1
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 2; }
systemctl disable --now om-broker.service 2>/dev/null || true
rm -f /etc/systemd/system/om-broker.service /etc/openmontage/production-control.json
systemctl daemon-reload
if [ "$PURGE" = 1 ]; then
  rm -rf /opt/openmontage-broker /var/lib/om-broker /var/lib/om-broker-outbox /var/lib/om-broker-home /etc/om-broker
  userdel om-broker 2>/dev/null || true
  echo "purged (the authoritative spend and authority history is gone)"
else
  echo "service and policy removed; state kept in /var/lib/om-broker (spend and authority history)"
fi
