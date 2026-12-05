#!/usr/bin/env bash
set -euo pipefail

FAULT="${1:-F1}"
FAULT="$(printf '%s' "$FAULT" | tr '[:lower:]' '[:upper:]')"

if [[ "$FAULT" != "F1" && "$FAULT" != "F2" ]]; then
  echo "Usage: $0 [F1|F2]" >&2
  exit 1
fi

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

SENTINEL_URL="${SENTINEL_URL:-http://localhost:8080}"
API_URL="${API_URL:-http://localhost:8000}"
BASELINE_WAIT_S="${BASELINE_WAIT_S:-75}"
POLL_TIMEOUT_S="${POLL_TIMEOUT_S:-240}"
SENTINEL_TOKEN="${SENTINEL_TOKEN:-}"

if [[ -z "$SENTINEL_TOKEN" ]]; then
  echo "Error: SENTINEL_TOKEN must be set (e.g. in .env)." >&2
  exit 1
fi

LOAD_PID=""
cleanup() {
  if [[ -n "$LOAD_PID" ]] && kill -0 "$LOAD_PID" 2>/dev/null; then
    kill "$LOAD_PID" 2>/dev/null || true
    wait "$LOAD_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

wait_for_api() {
  local expected_ver="${1:-}"
  local deadline=$((SECONDS + 60))
  while (( SECONDS < deadline )); do
    local body
    if body="$(curl -sf "$API_URL/health" 2>/dev/null)"; then
      if [[ -z "$expected_ver" ]]; then
        return 0
      fi
      local ver
      ver="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' <<<"$body" 2>/dev/null || true)"
      if [[ "$ver" == "$expected_ver" ]]; then
        return 0
      fi
    fi
    sleep 2
  done
  echo "Error: demo api at $API_URL/health did not become ready${expected_ver:+ (version=$expected_ver)}." >&2
  return 1
}

echo "Checking Sentinel ($SENTINEL_URL) and demo API ($API_URL)..."
if ! curl -sf "$SENTINEL_URL/api/incidents" >/dev/null; then
  echo "Error: Sentinel is not reachable at $SENTINEL_URL. Run 'make up' first." >&2
  exit 1
fi
wait_for_api

cur_ver="$(curl -sf "$API_URL/health" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))')"
if [[ "$cur_ver" != "v1" ]]; then
  echo "Resetting managed service api to v1..."
  API_TAG=v1 docker compose -p sentinel up -d --no-deps api
  wait_for_api "v1"
fi

PREV_MAX_ID="$(curl -sf "$SENTINEL_URL/api/incidents" | python3 -c '
import json, sys
items = json.load(sys.stdin)
print(max((int(x["id"]) for x in items), default=0))
')"

echo "Starting steady load against $API_URL/work..."
bash scripts/load.sh "$API_URL/work" &
LOAD_PID=$!

echo "Waiting ${BASELINE_WAIT_S}s for baseline warm-up..."
sleep "$BASELINE_WAIT_S"

if [[ "$FAULT" == "F1" ]]; then
  echo "Injecting F1 (CPU burn on api)..."
  curl -sf -X POST -H "X-Sentinel-Token: $SENTINEL_TOKEN" "$API_URL/fault/cpu" >/dev/null
  echo "F1 injected."
else
  echo "Injecting F2 (deploying api:v2 with 50% HTTP 500 errors)..."
  API_TAG=v2 docker compose -p sentinel up -d --no-deps api
  wait_for_api "v2"
  echo "F2 injected (api:v2 running)."
fi

echo "Dashboard URL: $SENTINEL_URL"
echo "Watching incident state transitions..."

INC_ID=""
LAST_STATE=""
APPROVAL_HINT_SHOWN=0
DEADLINE=$((SECONDS + POLL_TIMEOUT_S))

while (( SECONDS < DEADLINE )); do
  RESP="$(curl -sf "$SENTINEL_URL/api/incidents" || echo "[]")"
  PARSED="$(python3 -c '
import json, sys
prev = int(sys.argv[1])
target_id = sys.argv[2]
items = json.load(sys.stdin)
match = None
if target_id:
    for item in items:
        if str(item["id"]) == target_id:
            match = item
            break
else:
    newer = [item for item in items if int(item["id"]) > prev]
    if newer:
        match = min(newer, key=lambda x: int(x["id"]))
if match is not None:
    mid = match["id"]
    mstate = match["state"]
    mttr = match.get("mttr_s")
    mttr_str = "" if mttr is None else f"{float(mttr):.2f}"
    print(f"{mid}|{mstate}|{mttr_str}")
' "$PREV_MAX_ID" "$INC_ID" <<<"$RESP")"

  if [[ -n "$PARSED" ]]; then
    IFS="|" read -r INC_ID CUR_STATE CUR_MTTR <<<"$PARSED"
    if [[ "$CUR_STATE" != "$LAST_STATE" ]]; then
      TS="$(date '+%H:%M:%S')"
      if [[ -n "$CUR_MTTR" ]]; then
        echo "[$TS] Incident #$INC_ID -> $CUR_STATE (mttr=${CUR_MTTR}s)"
      else
        echo "[$TS] Incident #$INC_ID -> $CUR_STATE"
      fi
      LAST_STATE="$CUR_STATE"

      if [[ "$CUR_STATE" == "AWAITING_APPROVAL" && "$APPROVAL_HINT_SHOWN" -eq 0 ]]; then
        echo "Action requires human approval. Open $SENTINEL_URL and Approve/Reject with SENTINEL_TOKEN."
        APPROVAL_HINT_SHOWN=1
      fi
    fi

    if [[ "$CUR_STATE" == "RESOLVED" || "$CUR_STATE" == "ESCALATED" ]]; then
      echo "Demo finished: Incident #$INC_ID is $CUR_STATE${CUR_MTTR:+ (MTTR: ${CUR_MTTR}s)}."
      echo "Dashboard URL: $SENTINEL_URL"
      if [[ "$CUR_STATE" == "RESOLVED" ]]; then
        exit 0
      fi
      exit 1
    fi
  fi

  sleep 2
done

echo "Timed out after ${POLL_TIMEOUT_S}s waiting for incident completion." >&2
echo "Dashboard URL: $SENTINEL_URL"
exit 1
