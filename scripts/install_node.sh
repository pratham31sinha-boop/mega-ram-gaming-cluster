#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

COORDINATOR_HOST="${1:-}"
ADVERTISE_HOST="${2:-}"
CAPACITY_MB="${3:-14336}"

echo "=== MEGA RAM GAMING CLUSTER: Memory Node Installer ==="
if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Run with sudo: sudo $0 <coordinator_ip> <this_node_advertise_ip> [capacity_mb]" >&2
  exit 1
fi

if [[ -z "${COORDINATOR_HOST}" || -z "${ADVERTISE_HOST}" ]]; then
  echo "Usage: sudo $0 <coordinator_ip> <this_node_advertise_ip> [capacity_mb]" >&2
  exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "ERROR: apt-get not found. Install python3, nbdkit, iperf3, ufw manually." >&2
  exit 1
fi

apt-get update
if ! apt-get install -y python3 nbdkit iperf3 ufw; then
  echo "ERROR: Package installation failed on memory node." >&2
  exit 1
fi

install -d -m 0755 /opt/megaram /etc/megaram
cp -a "${REPO_DIR}/megaram" /opt/megaram/

cat > /etc/megaram/megaram.env <<EOF
MEGARAM_COORDINATOR_HOST=${COORDINATOR_HOST}
MEGARAM_ADVERTISE_HOST=${ADVERTISE_HOST}
# Copy exact matching MEGARAM_SECRET from the main coordinator:
MEGARAM_SECRET=
EOF
chmod 0600 /etc/megaram/megaram.env

sed "s/--capacity-mb 14336/--capacity-mb ${CAPACITY_MB}/" \
  "${REPO_DIR}/configs/systemd/megaram-node.service" > /etc/systemd/system/megaram-node.service
systemctl daemon-reload

echo "Memory node installed. Set MEGARAM_SECRET in /etc/megaram/megaram.env and run:"
echo "  sudo systemctl enable --now megaram-node"
