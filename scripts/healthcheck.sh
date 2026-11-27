#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
HTTP_HOST="${1:-127.0.0.1}"
HTTP_PORT="${2:-18080}"

echo "=== MEGA RAM GAMING CLUSTER: Healthcheck ==="
PYTHONPATH="${REPO_DIR}" python3 - <<PY
import json, sys, urllib.request

url = "http://${HTTP_HOST}:${HTTP_PORT}"
try:
    with urllib.request.urlopen(f"{url}/healthz", timeout=3) as r:
        hz = json.loads(r.read().decode("utf-8"))
    with urllib.request.urlopen(f"{url}/status", timeout=3) as r:
        st = json.loads(r.read().decode("utf-8"))
except Exception as exc:
    print(f"CRITICAL: Coordinator unreachable at {url}: {exc}", file=sys.stderr)
    sys.exit(2)

online = st["nodes_online"]
total = st["nodes_total"]
lost = st["telemetry"]["lost_pages"]
alloc_fail = st["telemetry"]["allocation_failures"]
h = st["memory_tiers"]["human"]

print(f"Healthz        : {hz}")
print(f"Nodes Online   : {online}/{total}")
print(f"Physical DRAM  : {h['physical_ram_gib']} GiB (Avail Fast: {h['available_local_ram_gib']} GiB)")
print(f"Remote Pool    : {h['remote_pool_used_mib']} / {h['remote_pool_capacity_mib']} MiB (simulated={st['memory_tiers']['remote_pool_simulated']})")
print(f"Lost Pages     : {lost} | Alloc Failures: {alloc_fail}")

if online == 0:
    print("ERROR: Zero remote memory nodes online.", file=sys.stderr)
    sys.exit(1)
PY

if command -v glxinfo >/dev/null 2>&1 && [[ -n "${DISPLAY:-}" ]]; then
  echo "OpenGL Check   : $(glxinfo -B 2>/dev/null | grep -m1 'OpenGL renderer' || echo 'unavailable')"
fi
if systemctl is-active --quiet xrdp 2>/dev/null; then
  echo "XRDP Service   : ACTIVE"
else
  echo "XRDP Service   : NOT ACTIVE"
fi
