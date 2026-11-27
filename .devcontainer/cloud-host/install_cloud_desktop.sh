#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
echo "=== Installing XFCE, noVNC, TigerVNC, and XRDP inside Cloud Main Host ==="
sudo apt-get update -qq
sudo apt-get install -y -qq --no-install-recommends \
  xfce4 xfce4-terminal dbus-x11 tigervnc-standalone-server novnc websockify xrdp xorgxrdp mesa-utils procps

sudo usermod -aG ssl-cert xrdp 2>/dev/null || true
cat > "${HOME}/.xsession" <<'EOF'
#!/bin/sh
unset DBUS_SESSION_BUS_ADDRESS
unset SESSION_MANAGER
exec dbus-run-session -- startxfce4
EOF
chmod +x "${HOME}/.xsession"
echo "Cloud desktop packages installed."
