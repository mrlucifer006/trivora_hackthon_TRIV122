#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

clusters="$(kind get clusters)"
if ! grep -Fxq sentinel <<<"$clusters"; then
  kind create cluster --name sentinel --config k8s/kind-config.yaml
else
  # kind nodes do not restart after Docker restarts; resume them before talking to the API.
  for node in $(kind get nodes --name sentinel); do
    if [[ "$(docker inspect -f '{{.State.Running}}' "$node")" != "true" ]]; then
      docker start "$node" >/dev/null
    fi
  done
  for _ in $(seq 1 60); do
    kubectl --context kind-sentinel get nodes >/dev/null 2>&1 && break
    sleep 3
  done
  kubectl --context kind-sentinel wait --for=condition=Ready nodes --all --timeout=180s
fi

k=(kubectl --context kind-sentinel -n sentinel-demo)

# Updating the original container-only Postgres would discard its database.
pg_storage="$("${k[@]}" get deployment postgres --ignore-not-found -o jsonpath='{.metadata.name}:{.spec.template.spec.volumes[?(@.name=="data")].persistentVolumeClaim.claimName}')"
pg_args=(-f k8s/postgres.yaml)
if [[ -n "$pg_storage" && "$pg_storage" != postgres:postgres-data ]]; then
  pg_args+=(-l '!sentinel.managed')
  echo "Preserving the existing postgres Deployment. Migrate its database to postgres-data before replacing it." >&2
fi

docker build --build-arg API_VERSION=v1 -t api:v1 ./demo-app/api
docker build --build-arg API_VERSION=v2 -t api:v2 ./demo-app/api
tar --exclude='.env*' -cf - requirements-sentinel.txt sentinel demo-app/api |
  docker build -t sentinel:latest -f sentinel/Dockerfile -

for img in postgres:16-alpine prom/prometheus:v2.55.1; do
  if ! docker image inspect "$img" >/dev/null 2>&1; then
    docker pull "$img"
  fi
done

kind load docker-image --name sentinel \
  api:v1 \
  api:v2 \
  sentinel:latest \
  postgres:16-alpine \
  prom/prometheus:v2.55.1

"${k[@]}" apply -f k8s/namespace.yaml

# Keep credential values out of process arguments and the last-applied annotation.
previous_version="$("${k[@]}" get secret sentinel-secrets --ignore-not-found -o jsonpath='{.metadata.resourceVersion}')"
secret_command=create
if [[ -n "$previous_version" ]]; then secret_command=replace; fi
secret_version="$(python3 - "$previous_version" <<'PYSECRET' | "${k[@]}" "$secret_command" -f - -o jsonpath='{.metadata.resourceVersion}'
import base64
import json
import os
import sys
from pathlib import Path
from scripts.eval import load_dotenv

load_dotenv(Path(".env"))
keys = (
    "ADAPTION_API_KEY", "ADAPTION_BASE_URL", "ADAPTION_MODEL", "ADAPTION_STACK", "ADAPTION_STACK_ID",
    "ADAPTION_CRITIC_MODEL", "ADAPTION_KB_DATASET_ID", "ADAPTION_EVAL_DATASET_ID",
    "ADAPTION_REASONING_EFFORT", "ADAPTION_CALL_TIMEOUT_S", "SENTINEL_TOKEN", "AUTONOMY",
)
if not os.environ.get("ADAPTION_API_KEY"):
    os.environ["ADAPTION_API_KEY"] = os.environ.get("ADOPTION_KEY", "")
data = {key: base64.b64encode(os.environ[key].encode()).decode() for key in keys if os.environ.get(key)}
metadata = {"name": "sentinel-secrets"}
if sys.argv[1]:
    metadata["resourceVersion"] = sys.argv[1]
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "metadata": metadata, "data": data}))
PYSECRET
)"

"${k[@]}" apply "${pg_args[@]}"
"${k[@]}" apply \
  -f k8s/api.yaml \
  -f k8s/prometheus.yaml \
  -f k8s/sentinel.yaml

# Secret-backed environment variables and local image tags only refresh when pods are replaced.
for deployment in api sentinel; do
  image="$deployment:latest"
  if [[ "$deployment" == api ]]; then image=api:v1; fi
  image_id="$(docker image inspect --format '{{.Id}}' "$image")"
  "${k[@]}" patch deployment "$deployment" --type=merge -p \
    "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"sentinel.config-version\":\"${secret_version}/${image_id}\"}}}}}"
done

"${k[@]}" rollout status deployment/postgres --timeout=180s
"${k[@]}" rollout status deployment/api --timeout=180s
"${k[@]}" rollout status deployment/prometheus --timeout=180s
"${k[@]}" rollout status deployment/sentinel --timeout=180s

echo "Dashboard URL: http://localhost:30080"
