#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="/workspaces/mega-ram-gaming-cluster"
cd "${REPO_DIR}"

echo "=== Starting MEGA RAM Cloud Main Host ($(hostname)) ==="

if ! pgrep -f "megaram coordinator" >/dev/null 2>&1; then
  PYTHONPATH="${REPO_DIR}" setsid -f python3 -m megaram coordinator \
    --host 0.0.0.0 --port 19000 \
    --http-host 0.0.0.0 --http-port 18080 \
    --enable-nbd --nbd-host 127.0.0.1 --nbd-port 10809 --nbd-size-mb 12288 \
    --heartbeat-timeout 30.0 --replicas 1 \
    </dev/null >/tmp/megaram-coordinator.log 2>&1
  echo "Started megaram coordinator on :19000 / HTTP :18080"
fi

if command -v Xtigervnc >/dev/null 2>&1 && ! pgrep -f "Xtigervnc :1" >/dev/null 2>&1; then
  setsid -f Xtigervnc :1 -geometry 1280x720 -depth 24 -localhost yes -SecurityTypes None -rfbport 5901 </dev/null >/tmp/tigervnc.log 2>&1
  sleep 1
  DISPLAY=:1 setsid -f bash -c 'unset DBUS_SESSION_BUS_ADDRESS SESSION_MANAGER; exec dbus-run-session -- startxfce4' </dev/null >/tmp/xfce.log 2>&1
  echo "Started Xtigervnc + XFCE session on :1"
fi

if command -v websockify >/dev/null 2>&1 && ! pgrep -f "websockify.*6080" >/dev/null 2>&1; then
  WEB_DIR="/usr/share/novnc"
  [[ -d "${WEB_DIR}" ]] || WEB_DIR="/usr/share/novnc/utils"
  setsid -f /usr/bin/websockify --web "${WEB_DIR}" 0.0.0.0:6080 127.0.0.1:5901 </dev/null >/tmp/novnc.log 2>&1 || true
  echo "Started noVNC browser desktop on :6080"
fi

if command -v xrdp >/dev/null 2>&1; then
  sudo service xrdp start >/tmp/xrdp-start.log 2>&1 || true
  echo "Started xrdp on :3389"
fi

echo "Cloud Main Host services active."
