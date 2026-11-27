#!/usr/bin/env bash
set -euo pipefail

BACKUP_ROOT="${1:-/var/backups/megaram}"
STAMP="$(date +%Y%m%d_%H%M%S)"
DEST="${BACKUP_ROOT}/${STAMP}"

echo "Backing up existing memory, swap, sysctl, and xrdp configurations to: ${DEST}"
mkdir -p "${DEST}"

cp -a /etc/fstab "${DEST}/fstab.bak" 2>/dev/null || true
cat /proc/swaps > "${DEST}/proc_swaps.txt" 2>/dev/null || true
cat /proc/meminfo > "${DEST}/proc_meminfo.txt" 2>/dev/null || true
cp -a /etc/sysctl.conf "${DEST}/sysctl.conf.bak" 2>/dev/null || true
if [[ -d /etc/sysctl.d ]]; then
  cp -a /etc/sysctl.d "${DEST}/sysctl.d.bak"
fi
if [[ -d /etc/xrdp ]]; then
  cp -a /etc/xrdp "${DEST}/xrdp.bak"
fi

echo "${DEST}" > "${BACKUP_ROOT}/LATEST_BACKUP" 2>/dev/null || true
echo "Backup complete: ${DEST}"
