#!/usr/bin/env bash
set -euo pipefail

echo "=== MEGA RAM GAMING CLUSTER: Prerequisite Check ==="
echo "Host       : $(hostname)"
echo "OS         : $(grep PRETTY_NAME /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '\"' || uname -s)"
echo "Kernel     : $(uname -r) ($(uname -m))"
echo "CPU Cores  : $(nproc)"
VIRT_MODE="$(systemd-detect-virt 2>/dev/null || true)"
echo "Virt Detect: ${VIRT_MODE:-none}"
echo
echo "--- Memory ---"
free -h
echo
echo "--- Swap ---"
cat /proc/swaps 2>/dev/null || true
echo
echo "--- GPU ---"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader || true
else
  echo "nvidia-smi not found (no NVIDIA driver/GPU detected)."
fi
lspci 2>/dev/null | grep -iE 'vga|3d|display' || true
if command -v glxinfo >/dev/null 2>&1 && [[ -n "${DISPLAY:-}" ]]; then
  glxinfo -B 2>/dev/null | grep -E 'OpenGL renderer|OpenGL version|Accelerated' || true
fi
echo
echo "--- Network Interfaces ---"
for iface_path in /sys/class/net/*; do
  iface="$(basename "$iface_path")"
  [[ "$iface" == "lo" ]] && continue
  state="$(cat "$iface_path/operstate" 2>/dev/null || echo '?')"
  raw_speed="$(cat "$iface_path/speed" 2>/dev/null || echo '')"
  if [[ -n "${raw_speed}" && "${raw_speed}" -gt 0 ]] 2>/dev/null; then
    speed="${raw_speed}Mbps"
  else
    speed="n/a"
  fi
  ip4="$(ip -4 -o addr show dev "$iface" 2>/dev/null | awk '{print $4}' | paste -sd ',' -)"
  echo "  $iface: state=$state speed=${speed} ipv4=${ip4:-none}"
done
echo
echo "--- Privileges & Kernel Interfaces ---"
if sudo -n true 2>/dev/null; then
  echo "sudo (passwordless): YES"
else
  echo "sudo (passwordless): NO (password prompt required for system installs / swap / xrdp)"
fi
echo "userfaultfd unprivileged: $(cat /proc/sys/vm/unprivileged_userfaultfd 2>/dev/null || echo 'n/a')"
echo "/dev/fuse rw           : $(test -r /dev/fuse && test -w /dev/fuse && echo 'YES' || echo 'NO')"
echo "docker access          : $(docker info >/dev/null 2>&1 && echo 'YES' || echo 'NO')"
for cmd in python3 nbd-client nbd-server nbdkit xrdp iperf3 wg; do
  if command -v "$cmd" >/dev/null 2>&1; then
    echo "tool [$cmd]: INSTALLED ($(command -v "$cmd"))"
  else
    echo "tool [$cmd]: MISSING"
  fi
done
