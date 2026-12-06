#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

usage() {
  cat >&2 <<'EOF'
Usage:
  scripts/start.sh [compose|k8s|all] [--rebuild]
  scripts/start.sh stop [compose|k8s|all]
EOF
}

action="start"
mode=""
rebuild=0

if [[ "${1:-}" == "stop" ]]; then
  action="stop"
  shift
  if [[ $# -gt 1 ]]; then
    usage
    exit 2
  fi
  if [[ $# -eq 1 ]]; then
    case "$1" in
      compose|k8s|all) mode="$1" ;;
      *) usage; exit 2 ;;
    esac
  fi
  mode="${mode:-all}"
else
  for arg in "$@"; do
    case "$arg" in
      compose|k8s|all)
        if [[ -n "$mode" ]]; then
          usage
          exit 2
        fi
        mode="$arg"
        ;;
      --rebuild)
        rebuild=1
        ;;
      *)
        usage
        exit 2
        ;;
    esac
  done
  mode="${mode:-all}"
fi

ensure_docker() {
  if docker info >/dev/null 2>&1; then
    return 0
  fi
  local ctx
  ctx="$(docker context show 2>/dev/null || true)"
  if [[ "$ctx" != "desktop-linux" ]]; then
    echo "Start the Docker daemon (e.g. sudo systemctl start docker) and re-run" >&2
    exit 1
  fi
  systemctl --user start docker-desktop
  local deadline=$((SECONDS + ${DOCKER_WAIT_S:-120}))
  local interval="${DOCKER_POLL_S:-3}"
  while ! docker info >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      echo "Timed out waiting for Docker to become ready." >&2
      exit 1
    fi
    sleep "$interval"
  done
}

stop_compose() {
  docker compose -p sentinel stop
}

stop_k8s() {
  local clusters
  clusters="$(kind get clusters 2>/dev/null || true)"
  if ! grep -Fxq sentinel <<<"$clusters"; then
    return 0
  fi
  local nodes=()
  mapfile -t nodes < <(kind get nodes --name sentinel 2>/dev/null || true)
  if (( ${#nodes[@]} > 0 )); then
    docker stop "${nodes[@]}"
  fi
}

ensure_docker

if [[ "$action" == "stop" ]]; then
  if [[ "$mode" == "compose" || "$mode" == "all" ]]; then
    stop_compose
  fi
  if [[ "$mode" == "k8s" || "$mode" == "all" ]]; then
    stop_k8s
  fi
  exit 0
fi

resolve_path() {
  local p="$1"
  if command -v realpath >/dev/null 2>&1; then
    realpath -m -- "$p"
    return
  fi
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$p"
}

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
RUN_DIR="${SENTINEL_RUN_DIR:-$HOME/sentinel-run}"
RUN_DIR_REAL="$(resolve_path "$RUN_DIR")"
HOME_REAL="$(resolve_path "$HOME")"

if [[ "$RUN_DIR_REAL" == "/" ]]; then
  echo "Refusing SENTINEL_RUN_DIR=$RUN_DIR: cannot sync into '/'." >&2
  exit 1
fi
if [[ "$RUN_DIR_REAL" == "$HOME_REAL" ]]; then
  echo "Refusing SENTINEL_RUN_DIR=$RUN_DIR: cannot sync into HOME ($HOME_REAL)." >&2
  exit 1
fi
if [[ "$SRC" == "$RUN_DIR_REAL/"* ]]; then
  echo "Refusing SENTINEL_RUN_DIR=$RUN_DIR: $RUN_DIR_REAL is an ancestor of source directory $SRC." >&2
  exit 1
fi
if [[ "$RUN_DIR_REAL" != "$SRC" && -d "$RUN_DIR_REAL" ]]; then
  if [[ ! -f "$RUN_DIR_REAL/.sentinel-run-dir" ]] && \
     ! [[ -f "$RUN_DIR_REAL/docker-compose.yml" && -d "$RUN_DIR_REAL/sentinel" ]]; then
    if [[ -n "$(find "$RUN_DIR_REAL" -mindepth 1 -maxdepth 1 ! -name '.env' -print -quit 2>/dev/null)" ]]; then
      echo "Refusing SENTINEL_RUN_DIR=$RUN_DIR: directory is non-empty and does not look like a Sentinel run copy." >&2
      exit 1
    fi
  fi
fi

mkdir -p "$RUN_DIR"

if [[ "$RUN_DIR_REAL" != "$SRC" ]]; then
  rsync_args=(
    -a --delete
    --exclude=.git
    --exclude='*.pdf'
    --exclude=__pycache__
    --exclude=.playwright-mcp
    --exclude=.pytest_cache
    --exclude='*.db'
    --exclude='*.db-wal'
    --exclude='*.db-shm'
    --filter='P .env'
    --filter='P .sentinel-run-dir'
  )
  if [[ ! -f "$SRC/.env" ]]; then
    rsync_args+=(--exclude=.env)
  fi
  rsync "${rsync_args[@]}" "$SRC/" "$RUN_DIR/"
  touch "$RUN_DIR/.sentinel-run-dir"
fi

cd "$RUN_DIR"

if [[ ! -f "$RUN_DIR/.env" ]]; then
  echo "cp .env.example .env and fill in ADAPTION_API_KEY / SENTINEL_TOKEN" >&2
  exit 1
fi

if [[ "$mode" == "all" ]]; then
  mem_bytes="$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)"
  if [[ "$mem_bytes" =~ ^[0-9]+$ ]] && (( mem_bytes > 0 && mem_bytes < 7516192768 )); then
    echo "Warning: running both Compose and Kubernetes needs about 6-8 GB for Docker (Docker reports < 7 GiB); consider 'compose' or 'k8s' mode." >&2
  else
    echo "Note: running both Compose and Kubernetes needs about 6-8 GB for Docker."
  fi
fi

wait_for_url() {
  local url="$1"
  local timeout="${HEALTH_WAIT_S:-180}"
  local deadline=$((SECONDS + timeout))
  while ! curl -fsS --max-time 3 "$url" >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      echo "Timed out waiting for $url" >&2
      return 1
    fi
    sleep 2
  done
  return 0
}

all_nodes_ready() {
  local out
  out="$(kubectl --context kind-sentinel get nodes 2>/dev/null || true)"
  [[ -n "$out" ]] || return 1
  awk '
    NR == 1 && $1 == "NAME" { next }
    NF == 0 { next }
    { total++; if ($2 != "Ready") bad++ }
    END { exit (total > 0 && bad == 0) ? 0 : 1 }
  ' <<<"$out"
}

compose_failed=0
k8s_failed=0

if [[ "$mode" == "compose" || "$mode" == "all" ]]; then
  make up
  if ! wait_for_url "http://localhost:8080/health"; then
    compose_failed=1
  fi
fi

if [[ "$mode" == "k8s" || "$mode" == "all" ]]; then
  clusters="$(kind get clusters 2>/dev/null || true)"
  if grep -Fxq sentinel <<<"$clusters" && (( rebuild == 0 )); then
    nodes=()
    mapfile -t nodes < <(kind get nodes --name sentinel 2>/dev/null || true)
    for node in "${nodes[@]}"; do
      [[ -n "$node" ]] || continue
      running="$(docker inspect -f '{{.State.Running}}' "$node" 2>/dev/null || echo false)"
      if [[ "$running" != "true" ]]; then
        docker start "$node"
      fi
    done
    k8s_deadline=$((SECONDS + ${K8S_WAIT_S:-180}))
    while ! all_nodes_ready; do
      if (( SECONDS >= k8s_deadline )); then
        echo "Timed out waiting for kind-sentinel nodes to become Ready." >&2
        k8s_failed=1
        break
      fi
      sleep 2
    done
    if (( k8s_failed == 0 )); then
      for dep in api postgres prometheus sentinel; do
        if ! kubectl --context kind-sentinel -n sentinel-demo rollout status "deployment/$dep" --timeout="${K8S_WAIT_S:-180}s"; then
          k8s_failed=1
        fi
      done
    fi
  else
    make k8s-up
  fi

  if ! wait_for_url "http://localhost:30080/health"; then
    k8s_failed=1
  fi
fi

echo ""
echo "=== Project Sentinel Summary ==="
if [[ "$mode" == "compose" || "$mode" == "all" ]]; then
  status="RUNNING"
  if (( compose_failed )); then status="TIMEOUT"; fi
  printf "%-12s %-8s %-26s %-30s %s\n" "Mode" "Status" "Dashboard" "Fault Page" "Other"
  printf "%-12s %-8s %-26s %-30s %s\n" "Docker" "$status" "http://localhost:8080" "http://localhost:8000/fault" "Prometheus: http://localhost:9090"
fi
if [[ "$mode" == "k8s" || "$mode" == "all" ]]; then
  status="RUNNING"
  if (( k8s_failed )); then status="TIMEOUT"; fi
  if [[ "$mode" == "k8s" ]]; then
    printf "%-12s %-8s %-26s %-30s %s\n" "Mode" "Status" "Dashboard" "Fault Page" "Other"
  fi
  printf "%-12s %-8s %-26s %-30s %s\n" "Kubernetes" "$status" "http://localhost:30080" "http://localhost:30800/fault" ""
fi

echo ""
echo "Next steps:"
if [[ "$mode" == "compose" || "$mode" == "all" ]]; then
  echo "  make demo F=F1"
fi
if [[ "$mode" == "k8s" || "$mode" == "all" ]]; then
  echo "  make k8s-demo F=F1"
fi

if (( compose_failed || k8s_failed )); then
  exit 1
fi
