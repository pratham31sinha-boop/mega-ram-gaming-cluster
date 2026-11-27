#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
echo "=== Installing Full Polished Ubuntu 24.04 XFCE Desktop inside Cloud Main Host ==="
sudo rm -f /etc/apt/sources.list.d/yarn* 2>/dev/null || true
sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
  curl ca-certificates desktop-file-utils \
  python3 python3-pil xfce4 xfce4-terminal xfce4-whiskermenu-plugin xfce4-taskmanager \
  xfce4-notifyd dbus-x11 tigervnc-standalone-server novnc websockify xrdp xorgxrdp \
  mesa-utils procps yaru-theme-gtk yaru-theme-icon papirus-icon-theme arc-theme \
  fonts-inter fonts-noto-core mousepad ristretto file-roller thunar-archive-plugin \
  gvfs-backends btop htop desktop-base

if ! command -v google-chrome-stable >/dev/null 2>&1; then
  curl -fsSL https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -o /tmp/chrome.deb
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq /tmp/chrome.deb
  rm -f /tmp/chrome.deb
fi

sudo tee /usr/local/bin/google-chrome-container >/dev/null <<'EOF'
#!/bin/sh
exec /usr/bin/google-chrome-stable --no-sandbox --disable-dev-shm-usage --disable-gpu --no-first-run --no-default-browser-check "$@"
EOF
sudo chmod +x /usr/local/bin/google-chrome-container
sudo ln -sf /usr/local/bin/google-chrome-container /usr/local/bin/google-chrome-stable
sudo ln -sf /usr/local/bin/google-chrome-container /usr/local/bin/google-chrome
sudo ln -sf /usr/local/bin/google-chrome-container /usr/local/bin/x-www-browser
sudo sed -i 's|/usr/bin/google-chrome-stable|/usr/local/bin/google-chrome-container|g' /usr/share/applications/google-chrome.desktop 2>/dev/null || true
sudo sed -i 's|/usr/bin/google-chrome-stable|/usr/local/bin/google-chrome-container|g' /usr/share/applications/com.google.Chrome.desktop 2>/dev/null || true

sudo usermod -aG ssl-cert xrdp 2>/dev/null || true
sudo usermod -aG render xrdp 2>/dev/null || true
sudo usermod -aG video xrdp 2>/dev/null || true

# Generate clean dark gradient MEGA RAM wallpaper
python3 - <<'PY'
import os
from PIL import Image, ImageDraw
w, h = 1920, 1080
img = Image.new("RGB", (w, h))
draw = ImageDraw.Draw(img)
for y in range(h):
    t = y / (h - 1)
    r = int(13 + 10 * t)
    g = int(19 + 20 * t)
    b = int(33 + 38 * t)
    draw.line([(0, y), (w, y)], fill=(r, g, b))
os.makedirs(os.path.expanduser("~/.config"), exist_ok=True)
img.save(os.path.expanduser("~/.config/megaram-wallpaper.png"))
PY

mkdir -p "${HOME}/.config/xfce4/xfconf/xfce-perchannel-xml" "${HOME}/Desktop"
cat > "${HOME}/.config/xfce4/xfconf/xfce-perchannel-xml/xsettings.xml" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xsettings" version="1.0">
  <property name="Net" type="empty">
    <property name="ThemeName" type="string" value="Yaru-dark"/>
    <property name="IconThemeName" type="string" value="Papirus-Dark"/>
  </property>
  <property name="Gtk" type="empty">
    <property name="FontName" type="string" value="Inter 10"/>
  </property>
  <property name="Xft" type="empty">
    <property name="Antialias" type="int" value="1"/>
    <property name="HintStyle" type="string" value="hintslight"/>
    <property name="RGBA" type="string" value="rgb"/>
  </property>
</channel>
EOF

cat > "${HOME}/.config/xfce4/xfconf/xfce-perchannel-xml/xfwm4.xml" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfwm4" version="1.0">
  <property name="general" type="empty">
    <property name="theme" type="string" value="Yaru-dark"/>
    <property name="title_font" type="string" value="Inter Bold 10"/>
    <property name="use_compositing" type="bool" value="false"/>
  </property>
</channel>
EOF

cat > "${HOME}/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-desktop.xml" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-desktop" version="1.0">
  <property name="backdrop" type="empty">
    <property name="screen0" type="empty">
      <property name="monitorVNC-0" type="empty">
        <property name="workspace0" type="empty">
          <property name="last-image" type="string" value="${HOME}/.config/megaram-wallpaper.png"/>
          <property name="image-style" type="int" value="5"/>
        </property>
      </property>
    </property>
  </property>
</channel>
EOF

cat > "${HOME}/Desktop/MEGA-RAM-Dashboard.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=MEGA RAM Cluster Dashboard
Comment=Open Live Memory Cluster Telemetry
Exec=google-chrome-container http://127.0.0.1:18080/
Icon=utilities-system-monitor
Terminal=false
EOF

mkdir -p "${HOME}/.config/xfce4" "${HOME}/.local/share/applications"
cat > "${HOME}/.config/xfce4/helpers.rc" <<'EOF'
WebBrowser=google-chrome
TerminalEmulator=xfce4-terminal
FileManager=Thunar
EOF
if [[ -f /usr/share/applications/xfce4-mail-reader.desktop ]]; then
  cp /usr/share/applications/xfce4-mail-reader.desktop "${HOME}/.local/share/applications/xfce4-mail-reader.desktop"
  echo 'NoDisplay=true' >> "${HOME}/.local/share/applications/xfce4-mail-reader.desktop"
fi
sudo update-desktop-database /usr/share/applications "${HOME}/.local/share/applications" 2>/dev/null || true

cat > "${HOME}/Desktop/Cluster-Status.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Cluster Status (Live)
Comment=Live MEGA RAM Memory Pool Status
Exec=xfce4-terminal --title="MEGA RAM Cluster Status" -e "bash -c 'cd /workspaces/mega-ram-gaming-cluster && watch -n 2 python3 -m megaram status'"
Icon=utilities-terminal
Terminal=false
EOF

cat > "${HOME}/Desktop/System-Monitor.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=System Monitor (btop)
Comment=CPU and Memory Usage Monitor
Exec=xfce4-terminal --title="System Monitor" -e btop
Icon=org.xfce.taskmanager
Terminal=false
EOF

chmod +x "${HOME}/Desktop/"*.desktop

cat > "${HOME}/.xsession" <<'EOF'
#!/bin/sh
unset DBUS_SESSION_BUS_ADDRESS
unset SESSION_MANAGER
exec dbus-run-session -- startxfce4
EOF
chmod +x "${HOME}/.xsession"
echo "Polished Ubuntu 24.04 desktop setup complete."
