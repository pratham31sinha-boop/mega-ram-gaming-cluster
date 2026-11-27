#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="/workspaces/mega-ram-gaming-cluster"
cd "${REPO_DIR}"

echo "=== Starting MEGA RAM Cloud Main Host ($(hostname)) ==="

# 1. Start Central Coordinator + HTTP Monitor (:18080) + NBD Export (:10809) immediately
if ! pgrep -f "megaram coordinator" >/dev/null 2>&1; then
  PYTHONPATH="${REPO_DIR}" nohup python3 -m megaram coordinator \
    --host 0.0.0.0 --port 19000 \
    --http-host 0.0.0.0 --http-port 18080 \
    --enable-nbd --nbd-host 127.0.0.1 --nbd-port 10809 --nbd-size-mb 12288 \
    --heartbeat-timeout 30.0 --replicas 1 \
    >/tmp/megaram-coordinator.log 2>&1 &
  echo "Started megaram coordinator on :19000 / HTTP :18080"
fi

# 2. Install lightweight XFCE desktop + noVNC + XRDP (first boot)
if ! command -v websockify >/dev/null 2>&1 || ! command -v xfce4-session >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  sudo apt-get update -qq
  sudo apt-get install -y -qq --no-install-recommends \
    xfce4 xfce4-terminal dbus-x11 tigervnc-standalone-server novnc websockify xrdp xorgxrdp mesa-utils >/tmp/apt-desktop.log 2>&1 || true
fi

# 3. Configure isolated XFCE session + localhost VNC + noVNC (:6080)
mkdir -p "${HOME}/.vnc"
cat > "${HOME}/.xsession" <<'EOF'
#!/bin/sh
unset DBUS_SESSION_BUS_ADDRESS
unset SESSION_MANAGER
exec dbus-run-session -- startxfce4
EOF
chmod +x "${HOME}/.xsession"

if command -v Xtigervnc >/dev/null 2>&1 && ! pgrep -f "Xtigervnc :1" >/dev/null 2>&1; then
  nohup Xtigervnc :1 -geometry 1280x720 -depth 24 -localhost yes -SecurityTypes None -rfbport 5901 >/tmp/tigervnc.log 2>&1 &
  sleep 1
  DISPLAY=:1 nohup bash -c 'unset DBUS_SESSION_BUS_ADDRESS SESSION_MANAGER; exec dbus-run-session -- startxfce4' >/tmp/xfce.log 2>&1 &
fi

if command -v websockify >/dev/null 2>&1 && ! pgrep -f "websockify.*6080" >/dev/null 2>&1; then
  WEB_DIR="/usr/share/novnc"
  [[ -d "${WEB_DIR}" ]] || WEB_DIR="/usr/share/novnc/utils"
  nohup websockify --web "${WEB_DIR}" 0.0.0.0:6080 127.0.0.1:5901 >/tmp/novnc.log 2>&1 &
  echo "Started noVNC browser desktop on :6080"
fi

if command -v xrdp >/dev/null 2>&1; then
  sudo service xrdp start >/tmp/xrdp-start.log 2>&1 || true
fi

echo "Cloud Main Host initialization complete."
