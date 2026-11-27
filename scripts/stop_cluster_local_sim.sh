#!/usr/bin/env bash
set -euo pipefail

echo "Stopping simulated Docker memory nodes and coordinator..."
CONTAINERS="$(docker ps -q --filter 'name=^/megaram-node-')"
if [[ -n "${CONTAINERS}" ]]; then
  docker stop -t 10 ${CONTAINERS} >/dev/null || true
fi

if docker ps -q --filter 'name=^/megaram-coordinator$' | grep -q .; then
  docker stop -t 5 megaram-coordinator >/dev/null || true
fi

echo "Local simulated cluster stopped."
