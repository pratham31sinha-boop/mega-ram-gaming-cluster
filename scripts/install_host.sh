#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "=== MEGA RAM GAMING CLUSTER: Main Host Installer ==="
if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Run with sudo: sudo $0" >&2
  exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "ERROR: This script supports Debian/Ubuntu/Zorin (apt-get). Install python3, nbd-client, nbdkit, xrdp, xorgxrdp, iperf3 manually for your distro." >&2
  exit 1
fi

"${SCRIPT_DIR}/backup_memory_config.sh" "/var/backups/megaram"

echo "Updating apt package index..."
if ! apt-get update; then
  echo "ERROR: apt-get update failed. Check network/DNS or repository settings and retry." >&2
  exit 1
fi

PKGS=(python3 python3-psutil nbd-client nbdkit iperf3 xrdp xorgxrdp vulkan-tools mesa-utils ufw)
echo "Installing packages: ${PKGS[*]}"
if ! apt-get install -y "${PKGS[@]}"; then
  echo "ERROR: Package installation failed. Inspect apt output above, resolve broken dependencies (sudo apt --fix-broken install), and retry." >&2
  exit 1
fi

install -d -m 0755 /opt/megaram /etc/megaram
cp -a "${REPO_DIR}/megaram" /opt/megaram/
if [[ ! -f /etc/megaram/megaram.env ]]; then
  cat > /etc/megaram/megaram.env <<'EOF'
# Generate a strong random shared cluster secret before starting production services:
#   openssl rand -hex 32
MEGARAM_SECRET=
EOF
  chmod 0600 /etc/megaram/megaram.env
fi

cp "${REPO_DIR}/configs/systemd/megaram-coordinator.service" /etc/systemd/system/
systemctl daemon-reload

echo
echo "Host packages installed cleanly."
echo "Next steps:"
echo "  1. Set a strong MEGARAM_SECRET in /etc/megaram/megaram.env (chmod 600)."
echo "  2. Run: sudo ${SCRIPT_DIR}/setup_rdp_linux.sh"
echo "  3. Start coordinator: sudo systemctl enable --now megaram-coordinator"
echo "  4. (Optional, read risk notice first) Attach NBD swap: sudo ${SCRIPT_DIR}/start_network_swap.sh"
