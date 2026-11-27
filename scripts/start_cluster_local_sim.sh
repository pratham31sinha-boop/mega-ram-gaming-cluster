#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
RUNTIME_DIR="${REPO_DIR}/.runtime"

NODE_COUNT="${1:-9}"
NODE_CAP_MB="${2:-64}"
REPLICAS="${3:-2}"
NET_NAME="megaram-net"
SUBNET="172.29.0.0/24"
GW_IP="172.29.0.1"
COORD_IP="172.29.0.10"
COORD_PORT=19000
HTTP_PORT=18080
NBD_PORT=10809

mkdir -p "${RUNTIME_DIR}"

if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon is not accessible for user $(whoami)." >&2
  exit 1
fi

echo "Building local Docker cluster image (megaram-node:local)..."
docker build -t megaram-node:local -f "${REPO_DIR}/docker/Dockerfile.node" "${REPO_DIR}" >/dev/null

if ! docker network inspect "${NET_NAME}" >/dev/null 2>&1; then
  echo "Creating Docker bridge network ${NET_NAME} (${SUBNET})..."
  docker network create --driver bridge --subnet "${SUBNET}" --gateway "${GW_IP}" "${NET_NAME}" >/dev/null
fi

# Stop stale local sim if running
"${SCRIPT_DIR}/stop_cluster_local_sim.sh" >/dev/null 2>&1 || true

echo "Starting containerized MemoryCoordinator at ${COORD_IP}:${COORD_PORT} (HTTP 127.0.0.1:${HTTP_PORT}, NBD 127.0.0.1:${NBD_PORT}, replicas=${REPLICAS})..."
docker run -d --rm \
  --name megaram-coordinator \
  --network "${NET_NAME}" \
  --ip "${COORD_IP}" \
  -p "127.0.0.1:${COORD_PORT}:19000" \
  -p "127.0.0.1:${HTTP_PORT}:18080" \
  -p "127.0.0.1:${NBD_PORT}:10809" \
  megaram-node:local \
  coordinator \
  --host 0.0.0.0 \
  --port 19000 \
  --http-host 0.0.0.0 \
  --http-port 18080 \
  --enable-nbd \
  --nbd-host 0.0.0.0 \
  --nbd-port 10809 \
  --nbd-size-mb "$((NODE_COUNT * NODE_CAP_MB))" \
  --heartbeat-timeout 6.0 \
  --replicas "${REPLICAS}" >/dev/null

for _ in $(seq 1 30); do
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${HTTP_PORT}/status', timeout=1)" >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

echo "Launching ${NODE_COUNT} Docker memory-node containers on ${NET_NAME}..."
for idx in $(seq 1 "${NODE_COUNT}"); do
  name="$(printf 'megaram-node-%02d' "${idx}")"
  node_ip="172.29.0.$((10 + idx))"
  docker run -d --rm \
    --name "${name}" \
    --network "${NET_NAME}" \
    --ip "${node_ip}" \
    --memory "$((NODE_CAP_MB + 96))m" \
    megaram-node:local \
    node \
    --node-id "${name}" \
    --host 0.0.0.0 \
    --port 19101 \
    --advertise-host "${node_ip}" \
    --coordinator-host "${COORD_IP}" \
    --coordinator-port 19000 \
    --capacity-mb "${NODE_CAP_MB}" \
    --heartbeat-interval 1.5 \
    --backing ram \
    --simulated >/dev/null
done

echo "Waiting for ${NODE_COUNT} nodes to register..."
for _ in $(seq 1 30); do
  online="$(python3 -c "import json, urllib.request; print(json.loads(urllib.request.urlopen('http://127.0.0.1:${HTTP_PORT}/status', timeout=2).read())['nodes_online'])" 2>/dev/null || echo 0)"
  if [[ "${online}" -ge "${NODE_COUNT}" ]]; then
    break
  fi
  sleep 0.25
done
PYTHONPATH="${REPO_DIR}" python3 -m megaram status --http-host 127.0.0.1 --http-port "${HTTP_PORT}"
