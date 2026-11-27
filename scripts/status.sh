#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
HTTP_HOST="${1:-127.0.0.1}"
HTTP_PORT="${2:-18080}"

PYTHONPATH="${REPO_DIR}" python3 -m megaram status --http-host "${HTTP_HOST}" --http-port "${HTTP_PORT}"
