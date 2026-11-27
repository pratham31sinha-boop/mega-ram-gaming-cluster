#!/usr/bin/env bash
set -euo pipefail

NBD_DEV="${1:-/dev/nbd0}"

echo "=== MEGA RAM GAMING CLUSTER: Safe Stop & Uninstall ==="
if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Run with sudo to safely detach swap/systemd services: sudo $0" >&2
  exit 1
fi

if grep -q "^${NBD_DEV}" /proc/swaps 2>/dev/null; then
  echo "Draining and disabling swap on ${NBD_DEV} (may take time while pages migrate back)..."
  swapoff "${NBD_DEV}"
fi

if command -v nbd-client >/dev/null 2>&1 && [[ -b "${NBD_DEV}" ]]; then
  nbd-client -d "${NBD_DEV}" 2>/dev/null || true
fi

for svc in megaram-nbd-swap megaram-coordinator megaram-node; do
  if systemctl list-unit-files | grep -q "^${svc}.service"; then
    systemctl disable --now "${svc}" 2>/dev/null || true
    rm -f "/etc/systemd/system/${svc}.service"
  fi
done
systemctl daemon-reload

if [[ -f /etc/xrdp/xrdp.ini.pre_megaram.bak ]]; then
  cp -a /etc/xrdp/xrdp.ini.pre_megaram.bak /etc/xrdp/xrdp.ini
  systemctl restart xrdp 2>/dev/null || true
fi
if [[ -f /etc/X11/xrdp/xorg.conf.pre_megaram.bak ]]; then
  cp -a /etc/X11/xrdp/xorg.conf.pre_megaram.bak /etc/X11/xrdp/xorg.conf
fi

rm -rf /opt/megaram

echo "Cleanup complete. Backups remain preserved in /var/backups/megaram if present."
cat /proc/swaps
