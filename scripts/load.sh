#!/usr/bin/env bash
set -euo pipefail

URL="${1:-${TARGET_URL:-http://localhost:8000/work}}"

trap 'exit 0' INT TERM

while true; do
  curl -sf -o /dev/null "$URL" || true
  sleep 0.1
done
