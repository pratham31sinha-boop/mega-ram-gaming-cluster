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
  if [[ ! -f /etc/X11/xrdp/xorg.conf.pre_megaram.bak ]]; then
    cp -a /etc/X11/xrdp/xorg.conf "/etc/X11/xrdp/xorg.conf.pre_megaram.bak"
  fi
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

# Secure XRDP bind address (xrdp >=0.9.x uses `port=tcp://.:3389` for 127.0.0.1 or `port=tcp://<ip>:3389`)
if [[ -f /etc/xrdp/xrdp.ini ]]; then
  if [[ ! -f /etc/xrdp/xrdp.ini.pre_megaram.bak ]]; then
    cp -a /etc/xrdp/xrdp.ini /etc/xrdp/xrdp.ini.pre_megaram.bak
  fi
  if [[ "${LISTEN_ADDR}" == "127.0.0.1" ]]; then
    XRDP_PORT_SPEC="tcp://.:3389"
  elif [[ "${LISTEN_ADDR}" == "0.0.0.0" ]]; then
    XRDP_PORT_SPEC="3389"
  else
    XRDP_PORT_SPEC="tcp://${LISTEN_ADDR}:3389"
  fi
  python3 - "${XRDP_PORT_SPEC}" <<'PY'
import sys
spec = sys.argv[1]
path = "/etc/xrdp/xrdp.ini"
lines = open(path, "r", encoding="utf-8").read().splitlines(keepends=True)
in_globals = False
updated = False
out = []
for line in lines:
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        in_globals = stripped.lower() == "[globals]"
    elif in_globals and not updated and stripped.startswith("port="):
        line = f"port={spec}\n"
        updated = True
    out.append(line)
if not updated:
    raise SystemExit("ERROR: Could not locate port= under [Globals] in /etc/xrdp/xrdp.ini")
with open(path, "w", encoding="utf-8") as f:
    f.writelines(out)
PY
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

# Ensure Xfce session launches cleanly under XRDP with an isolated D-Bus session
TARGET_USER="${SUDO_USER:-$(logname 2>/dev/null || echo '')}"
if [[ -n "${TARGET_USER}" && "${TARGET_USER}" != "root" ]]; then
  USER_HOME="$(getent passwd "${TARGET_USER}" | cut -d: -f6)"
  if [[ -n "${USER_HOME}" ]]; then
    if [[ -f "${USER_HOME}/.xsession" && ! -f "${USER_HOME}/.xsession.pre_megaram.bak" ]]; then
      cp -a "${USER_HOME}/.xsession" "${USER_HOME}/.xsession.pre_megaram.bak"
    fi
    cat > "${USER_HOME}/.xsession" <<'EOF'
#!/bin/sh
unset DBUS_SESSION_BUS_ADDRESS
unset SESSION_MANAGER
if [ -x /usr/bin/dbus-run-session ]; then
  exec /usr/bin/dbus-run-session -- startxfce4
fi
exec startxfce4
EOF
    chmod 0755 "${USER_HOME}/.xsession"
    chown "${TARGET_USER}:${TARGET_USER}" "${USER_HOME}/.xsession"
  fi
fi

systemctl enable xrdp xrdp-sesman
systemctl restart xrdp xrdp-sesman
systemctl status xrdp --no-pager -l || true

echo
echo "XRDP configured securely (listen=${LISTEN_ADDR}, firewall allow=${PRIVATE_CIDR})."
echo "Do NOT expose port 3389 directly to the public internet."
if [[ "${LISTEN_ADDR}" == "127.0.0.1" ]]; then
  if ! systemctl is-active --quiet ssh 2>/dev/null && ! systemctl is-active --quiet sshd 2>/dev/null; then
    echo "NOTICE: OpenSSH server is not running on this host (needed for SSH -L forwarding from another PC)."
    echo "  Either install SSH:  sudo apt-get install -y openssh-server && sudo systemctl enable --now ssh"
    echo "  Or bind XRDP to private LAN IP directly:  sudo $0 ${PRIVATE_CIDR} <host-private-ip>"
  fi
  echo "From a remote client machine (not this host itself), tunnel via SSH:"
  echo "  ssh -L 3389:127.0.0.1:3389 ${TARGET_USER:-<user>}@<host-ip>"
  echo "Then connect your RDP client to 127.0.0.1:3389."
else
  echo "From a remote client inside ${PRIVATE_CIDR}, connect your RDP client directly to:"
  echo "  ${LISTEN_ADDR}:3389"
fi
