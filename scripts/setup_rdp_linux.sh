#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PRIVATE_CIDR="${1:-10.10.0.0/24}"
LISTEN_ADDR="${2:-127.0.0.1}"

echo "=== MEGA RAM GAMING CLUSTER: Secure Linux XRDP Setup ==="
if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Run with sudo: sudo $0 [allowed_cidr] [xrdp_listen_address]" >&2
  exit 1
fi

if ! command -v xrdp >/dev/null 2>&1; then
  echo "ERROR: xrdp is not installed. Run sudo ${SCRIPT_DIR}/install_host.sh first." >&2
  exit 1
fi

"${SCRIPT_DIR}/backup_memory_config.sh" "/var/backups/megaram"

# Configure xorgxrdp Glamor GPU acceleration for Intel i915 / AMD amdgpu if present
if [[ -f /etc/X11/xrdp/xorg.conf ]]; then
  cp -a /etc/X11/xrdp/xorg.conf "/etc/X11/xrdp/xorg.conf.pre_megaram.bak"
  if ! grep -q "DRMAllowList" /etc/X11/xrdp/xorg.conf; then
    if lspci | grep -qiE 'Intel.*Graphics|AMD|Radeon'; then
      echo 'Adding Glamor DRMAllowList for Intel/AMD GPU to /etc/X11/xrdp/xorg.conf...'
      sed -i '/Driver "xrdpdev"/a\    Option "DRMAllowList" "i915 amdgpu radeon"' /etc/X11/xrdp/xorg.conf || true
    elif lspci | grep -qi 'NVIDIA'; then
      echo "NOTICE: NVIDIA GPU detected. xorgxrdp Glamor does not support proprietary NVIDIA drivers;"
      echo "        use Sunshine + Moonlight for NVIDIA hardware-accelerated game streaming."
    fi
  fi
fi

# Secure XRDP bind address (default 127.0.0.1 for SSH/WireGuard tunneling; never expose unencrypted RDP to 0.0.0.0/internet)
if [[ -f /etc/xrdp/xrdp.ini ]]; then
  cp -a /etc/xrdp/xrdp.ini /etc/xrdp/xrdp.ini.pre_megaram.bak
  sed -i "s/^;*address=.*/address=${LISTEN_ADDR}/" /etc/xrdp/xrdp.ini || true
fi

# Add xrdp user to ssl-cert and render/video groups where available
usermod -aG ssl-cert xrdp 2>/dev/null || true
usermod -aG render xrdp 2>/dev/null || true
usermod -aG video xrdp 2>/dev/null || true

# Configure UFW safely if active or requested
if command -v ufw >/dev/null 2>&1; then
  ufw allow from "${PRIVATE_CIDR}" to any port 3389 proto tcp comment "MEGA-RAM RDP private subnet only" || true
  ufw allow from "${PRIVATE_CIDR}" to any port 19000 proto tcp comment "MEGA-RAM coordinator private subnet" || true
  ufw allow from "${PRIVATE_CIDR}" to any port 19101 proto tcp comment "MEGA-RAM node private subnet" || true
fi

# Ensure Xfce session launches cleanly under XRDP for local user if .xsession missing
TARGET_USER="${SUDO_USER:-$(logname 2>/dev/null || echo '')}"
if [[ -n "${TARGET_USER}" && "${TARGET_USER}" != "root" ]]; then
  USER_HOME="$(getent passwd "${TARGET_USER}" | cut -d: -f6)"
  if [[ -n "${USER_HOME}" && ! -f "${USER_HOME}/.xsession" ]]; then
    echo "startxfce4" > "${USER_HOME}/.xsession"
    chown "${TARGET_USER}:${TARGET_USER}" "${USER_HOME}/.xsession"
  fi
fi

systemctl enable --now xrdp xrdp-sesman
systemctl status xrdp --no-pager -l || true

echo
echo "XRDP configured securely (listen=${LISTEN_ADDR}, firewall allow=${PRIVATE_CIDR})."
echo "Do NOT expose port 3389 directly to the public internet."
echo "Use SSH local port-forward or WireGuard:"
echo "  ssh -L 3389:127.0.0.1:3389 <user>@<host-ip>"
echo "Then connect your RDP client to 127.0.0.1:3389 using your strong OS account password."
