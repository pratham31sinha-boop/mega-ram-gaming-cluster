#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NBD_HOST="${1:-127.0.0.1}"
NBD_PORT="${2:-10809}"
EXPORT_NAME="${3:-megaram0}"
NBD_DEV="${4:-/dev/nbd0}"
SWAP_PRIO="${5:-10}"

echo "=== MEGA RAM GAMING CLUSTER: Kernel NBD Network Swap Attachment ==="
if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Run with sudo: sudo $0 [nbd_host] [nbd_port] [export_name] [nbd_dev] [prio]" >&2
  exit 1
fi

if ! command -v nbd-client >/dev/null 2>&1; then
  echo "ERROR: nbd-client not installed. Run sudo ${SCRIPT_DIR}/install_host.sh first." >&2
  exit 1
fi

cat <<'EOF'
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
KERNEL NETWORK SWAP RISK WARNING
1. Enabling kernel swap over NBD loads the `nbd` kernel module and attaches
   a network-backed block device to the Linux virtual memory manager.
2. Under extreme memory exhaustion, Linux direct reclaim can deadlock waiting
   for TCP/socket buffer allocations (D-state hang) unless buffered by zswap
   or bounded with cgroups.
3. If remote nodes disconnect abruptly without replication while holding dirty
   swap pages, processes paged out to those blocks will receive I/O errors or
   crash, and the kernel may become unstable.
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
EOF

if [[ "${MEGARAM_APPROVE_NETWORK_SWAP:-}" != "yes" ]]; then
  read -r -p "Type YES to confirm you understand these kernel swap risks and continue: " ans
  if [[ "${ans}" != "YES" ]]; then
    echo "Aborted without modifying kernel swap."
    exit 1
  fi
fi

"${SCRIPT_DIR}/backup_memory_config.sh" "/var/backups/megaram"

# Prefer zswap compressed RAM cache in front of NBD swap if supported
if [[ -w /sys/module/zswap/parameters/enabled ]]; then
  echo Y > /sys/module/zswap/parameters/enabled || true
  echo 25 > /sys/module/zswap/parameters/max_pool_percent || true
  echo "Enabled zswap front-cache (25% RAM cap) to reduce network swap thrashing."
fi

modprobe nbd max_part=4
if [[ ! -b "${NBD_DEV}" ]]; then
  echo "ERROR: ${NBD_DEV} did not appear after modprobe nbd." >&2
  exit 1
fi

if grep -q "^${NBD_DEV}" /proc/swaps; then
  echo "${NBD_DEV} is already active as swap."
  cat /proc/swaps
  exit 0
fi

echo "Connecting ${NBD_DEV} -> ${NBD_HOST}:${NBD_PORT} (export=${EXPORT_NAME})..."
nbd-client "${NBD_HOST}" "${NBD_PORT}" -N "${EXPORT_NAME}" "${NBD_DEV}" -b 4096 -t 10
mkswap "${NBD_DEV}"
swapon -p "${SWAP_PRIO}" "${NBD_DEV}"

echo "Network-backed swap attached cleanly (priority=${SWAP_PRIO}):"
cat /proc/swaps
