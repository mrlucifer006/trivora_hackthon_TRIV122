#!/usr/bin/env bash
set -euo pipefail
set +x

export PATH="$HOME/.local/bin:$PATH"

usage() {
  cat >&2 <<EOF
Usage: $0 [F1|F2|F3|F4|F5|F6|F7|F8]
Optional env: POD=<name> to target one Running+Ready api pod.

Faults:
  F1  CPU burn on one api pod (/fault/cpu)
  F2  Bad deploy: api:v2 with 50% HTTP 500 errors
  F3  Multi-node failure: CPU burn + errors on one api pod (/fault/multi)
  F4  Database runaway rollup queries pinning postgres CPU (/fault/db)
  F5  Crash one api pod (/fault/crash)
  F6  OOM-kill one api pod (/fault/oom)
  F7  Make one api pod unready (/fault/unready)
  F8  Stop the worker node hosting the target api pod (restored on exit)
EOF
}

FAULT="${1:-F1}"
FAULT="$(printf '%s' "$FAULT" | tr '[:lower:]' '[:upper:]')"

case "$FAULT" in
  F1|F2|F3|F4|F5|F6|F7|F8) ;;
  *)
    usage
    exit 1
    ;;
esac

# Read the same literal dotenv syntax as the evaluation script. Only import demo settings.
readarray -d '' -t settings < <(python3 - <<'PYENV'
import os
import sys
from pathlib import Path
from scripts.eval import load_dotenv

load_dotenv(Path(".env"))
for name in ("SENTINEL_URL", "API_URL", "BASELINE_WAIT_S", "POLL_TIMEOUT_S", "SENTINEL_TOKEN"):
    sys.stdout.buffer.write(os.environ.get(name, "").encode() + b"\0")
PYENV
)
[[ ${#settings[@]} -eq 5 ]] || { echo "Cannot load demo settings." >&2; exit 1; }
SENTINEL_URL="${settings[0]:-http://localhost:30080}"
API_URL="${settings[1]:-http://localhost:30800}"
BASELINE_WAIT_S="${settings[2]:-75}"
POLL_TIMEOUT_S="${settings[3]:-300}"
SENTINEL_TOKEN="${settings[4]}"
k=(kubectl --context kind-sentinel -n sentinel-demo)

if [[ -z "$SENTINEL_TOKEN" ]]; then
  echo "Error: SENTINEL_TOKEN must be set (e.g. in .env)." >&2
  exit 1
fi

LOAD_PID=""
STOPPED_NODE=""
restore_node() {
  if [[ -n "$STOPPED_NODE" ]]; then
    local node="$STOPPED_NODE"
    STOPPED_NODE=""
    docker start "$node" >/dev/null || true
    echo "Node $node restored."
  fi
}
cleanup() {
  restore_node
  if [[ -n "$LOAD_PID" ]] && kill -0 "$LOAD_PID" 2>/dev/null; then
    kill "$LOAD_PID" 2>/dev/null || true
    wait "$LOAD_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait_for_api() {
  local expected_ver="${1:-}"
  local deadline=$((SECONDS + 90))
  while (( SECONDS < deadline )); do
    local body
    if body="$(curl --max-time 5 -sf "$API_URL/health" 2>/dev/null)"; then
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
if ! curl --max-time 5 -sf "$SENTINEL_URL/api/incidents" >/dev/null; then
  echo "Error: Sentinel is not reachable at $SENTINEL_URL. Run 'make k8s-up' first." >&2
  exit 1
fi
if [[ "$FAULT" == "F4" ]]; then
  pg_pvc="$("${k[@]}" get deployment postgres --ignore-not-found -o jsonpath='{.spec.template.spec.volumes[*].persistentVolumeClaim.claimName}')"
  if [[ -z "$pg_pvc" ]]; then
    echo "F4 needs the PVC-backed postgres: run make k8s-down && make k8s-up" >&2
    exit 1
  fi
fi
set_api_image() {
  "${k[@]}" patch deployment api --type=json -p "[
    {\"op\":\"test\",\"path\":\"/metadata/labels/sentinel.managed\",\"value\":\"true\"},
    {\"op\":\"test\",\"path\":\"/spec/template/spec/containers/0/name\",\"value\":\"api\"},
    {\"op\":\"replace\",\"path\":\"/spec/template/spec/containers/0/image\",\"value\":\"api:$1\"}
  ]"
  "${k[@]}" rollout status deployment/api --timeout=120s
  wait_for_api "$1"
}
set_api_image v1

api_worker_nodes() {
  local api_json
  api_json="$("${k[@]}" get pods -l app=api -o json)"
  python3 - "$api_json" <<'PYNODES'
import json
import sys

items = json.loads(sys.argv[1] or "{}").get("items", [])

def is_ready(pod):
    if pod.get("status", {}).get("phase") != "Running":
        return False
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in pod.get("status", {}).get("conditions", [])
    )

nodes = sorted({
    p.get("spec", {}).get("nodeName", "")
    for p in items
    if is_ready(p)
})
nodes = [n for n in nodes if n and not n.endswith("-control-plane")]
print(len(nodes))
PYNODES
}

if [[ "$FAULT" == "F8" ]]; then
  if (( "$(api_worker_nodes)" < 2 )); then
    echo "Rebalancing api pods across workers..."
    "${k[@]}" rollout restart deployment/api
    "${k[@]}" rollout status deployment/api --timeout=180s
    if (( "$(api_worker_nodes)" < 2 )); then
      echo "Error: Ready api pods are still on fewer than 2 worker nodes after rebalance; refusing F8 to avoid total outage." >&2
      exit 1
    fi
  fi
fi

echo "Starting steady load against $API_URL/work..."
bash scripts/load.sh "$API_URL/work" &
LOAD_PID=$!

echo "Waiting ${BASELINE_WAIT_S}s for baseline warm-up..."
sleep "$BASELINE_WAIT_S"

PREV_MAX_ID="$(curl --max-time 5 -sf "$SENTINEL_URL/api/incidents" | python3 -c '
import json, sys
items = json.load(sys.stdin)
print(max((int(x["id"]) for x in items), default=0))
')"

select_target_pod() {
  local api_json ns_json
  api_json="$("${k[@]}" get pods -l app=api -o json)"
  ns_json=""
  if [[ "$FAULT" == "F8" ]]; then
    ns_json="$("${k[@]}" get pods -o json)"
  fi
  python3 - "$FAULT" "$api_json" "$ns_json" <<'PYPOD'
import json
import os
import sys

fault = sys.argv[1]
api_items = json.loads(sys.argv[2] or "{}").get("items", [])
ns_items = json.loads(sys.argv[3] or "{}").get("items", []) if sys.argv[3] else []
wanted = os.environ.get("POD", "").strip()

def is_ready(pod):
    if pod.get("status", {}).get("phase") != "Running":
        return False
    for cond in pod.get("status", {}).get("conditions", []):
        if cond.get("type") == "Ready" and cond.get("status") == "True":
            return True
    return False

non_api_nodes = {}
for p in ns_items:
    if p.get("metadata", {}).get("labels", {}).get("app") == "api":
        continue
    p_node = p.get("spec", {}).get("nodeName", "")
    if p_node:
        non_api_nodes.setdefault(p_node, []).append(p.get("metadata", {}).get("name", ""))

def valid_f8_node(node):
    return bool(node) and not node.endswith("-control-plane") and node not in non_api_nodes

if wanted:
    matches = [p for p in api_items if p.get("metadata", {}).get("name") == wanted]
    if not matches:
        sys.exit(f"Error: POD={wanted!r} not found among api pods.")
    chosen = matches[0]
    if not is_ready(chosen):
        sys.exit(f"Error: POD={wanted!r} is not Running and Ready.")
    node = chosen.get("spec", {}).get("nodeName", "")
    if fault == "F8" and not valid_f8_node(node):
        if node in non_api_nodes:
            sys.exit(
                f"Error: cannot stop node {node!r} for POD={wanted!r} "
                f"(hosts non-api pods: {sorted(non_api_nodes[node])})."
            )
        sys.exit(
            f"Error: cannot stop node {node!r} for POD={wanted!r} "
            f"(must be a worker node without non-api pods; non-api nodes: {sorted(non_api_nodes)})."
        )
else:
    ready_pods = sorted(
        [p for p in api_items if is_ready(p)],
        key=lambda p: p.get("metadata", {}).get("name", ""),
    )
    if not ready_pods:
        sys.exit("Error: no Running and Ready api pod found.")
    if fault == "F8":
        eligible = [p for p in ready_pods if valid_f8_node(p.get("spec", {}).get("nodeName", ""))]
        if not eligible:
            sys.exit(
                "Error: no api pod is running on a worker node without non-api pods "
                f"(non-api nodes: {sorted(non_api_nodes)})."
            )
        chosen = eligible[0]
    else:
        chosen = ready_pods[0]

name = chosen["metadata"]["name"]
node = chosen.get("spec", {}).get("nodeName", "")
if fault == "F8" and not any(
    is_ready(p) and p.get("spec", {}).get("nodeName", "") != node
    for p in api_items
):
    sys.exit(
        f"Error: cannot stop node {node!r} because it hosts every Ready api pod; "
        "stopping it would leave zero Ready api pods."
    )
print(f"{name}|{node}")
PYPOD
}

exec_pod_fault() {
  local path="$1"
  local tolerate_crash="${2:-0}"
  local out
  if ! out="$("${k[@]}" exec "$TARGET_POD" -- python -c "import os,sys,urllib.request; tok=os.environ.get('SENTINEL_TOKEN',''); sys.exit('Error: SENTINEL_TOKEN is not set in api pod environment.') if not tok else None; r=urllib.request.Request('http://127.0.0.1:8000${path}', method='POST', headers={'X-Sentinel-Token': tok}); print(urllib.request.urlopen(r, timeout=5).status)" 2>&1)"; then
    if [[ "$tolerate_crash" -eq 1 && "$out" != *"SENTINEL_TOKEN is not set"* ]]; then
      echo "Exec exited non-zero (expected as pod process dies)."
      return 0
    fi
    printf '%s\n' "$out" >&2
    return 1
  fi
  printf '%s\n' "$out"
}

TARGET_SERVICE="api"
TARGET_POD=""
TARGET_NODE=""
if [[ "$FAULT" != "F2" ]]; then
  IFS="|" read -r TARGET_POD TARGET_NODE < <(select_target_pod)
  echo "Target api pod: $TARGET_POD${TARGET_NODE:+ (node: $TARGET_NODE)}"
fi

case "$FAULT" in
  F1)
    echo "Injecting F1 (CPU burn on pod $TARGET_POD)..."
    exec_pod_fault "/fault/cpu"
    echo "F1 injected."
    ;;
  F2)
    echo "Injecting F2 (deploying api:v2 with 50% HTTP 500 errors)..."
    set_api_image v2
    echo "F2 injected (api:v2 running)."
    echo "Action requires human approval. Open $SENTINEL_URL and Approve/Reject with SENTINEL_TOKEN."
    ;;
  F3)
    echo "Injecting F3 (multi-node failure on pod $TARGET_POD)..."
    exec_pod_fault "/fault/multi"
    echo "F3 injected."
    ;;
  F4)
    TARGET_SERVICE="postgres"
    echo "Injecting F4 (database runaway rollup queries via pod $TARGET_POD)..."
    exec_pod_fault "/fault/db"
    echo "F4 injected."
    echo "Action requires human approval. Open $SENTINEL_URL and Approve/Reject with SENTINEL_TOKEN."
    ;;
  F5)
    echo "Injecting F5 (crashing pod $TARGET_POD)..."
    exec_pod_fault "/fault/crash" 1
    echo "F5 injected."
    ;;
  F6)
    echo "Injecting F6 (OOM-killing pod $TARGET_POD)..."
    exec_pod_fault "/fault/oom"
    echo "F6 injected."
    ;;
  F7)
    echo "Injecting F7 (marking pod $TARGET_POD unready)..."
    exec_pod_fault "/fault/unready"
    echo "F7 injected."
    ;;
  F8)
    echo "Injecting F8 (stopping worker node $TARGET_NODE hosting pod $TARGET_POD)..."
    STOPPED_NODE="$TARGET_NODE"
    docker stop "$TARGET_NODE" >/dev/null
    echo "F8 injected (node $TARGET_NODE stopped)."
    ;;
esac

echo "Dashboard URL: $SENTINEL_URL"
echo "Watching incident state transitions..."

INC_ID=""
LAST_STATE=""
APPROVAL_HINT_SHOWN=0
DEADLINE=$((SECONDS + POLL_TIMEOUT_S))

while (( SECONDS < DEADLINE )); do
  RESP="$(curl --max-time 5 -sf "$SENTINEL_URL/api/incidents")" || { sleep 2; continue; }
  PARSED="$(python3 -c '
import json, sys
prev = int(sys.argv[1])
target_id = sys.argv[2]
target_service = sys.argv[3]
try:
    items = json.load(sys.stdin)
except json.JSONDecodeError:
    sys.exit(0)
match = None
if target_id:
    for item in items:
        if str(item["id"]) == target_id:
            match = item
            break
else:
    newer = [item for item in items if item["service"] == target_service and int(item["id"]) > prev]
    if newer:
        match = min(newer, key=lambda x: int(x["id"]))
if match is not None:
    mid = match["id"]
    mstate = match["state"]
    mttr = match.get("mttr_s")
    mttr_str = "" if mttr is None else f"{float(mttr):.2f}"
    print(f"{mid}|{mstate}|{mttr_str}")
' "$PREV_MAX_ID" "$INC_ID" "$TARGET_SERVICE" <<<"$RESP")"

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
      restore_node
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

restore_node
echo "Timed out after ${POLL_TIMEOUT_S}s waiting for incident completion." >&2
echo "Dashboard URL: $SENTINEL_URL"
exit 1
