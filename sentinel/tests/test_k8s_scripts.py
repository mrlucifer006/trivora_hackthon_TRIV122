"""Exercise the kind scripts with isolated settings and command stubs."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
POD_FAULT_PATHS = {
    "F1": "/fault/cpu",
    "F3": "/fault/multi",
    "F4": "/fault/db",
    "F5": "/fault/crash",
    "F6": "/fault/oom",
    "F7": "/fault/unready",
}


@pytest.fixture
def script_env(tmp_path):
    (tmp_path / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    binaries = tmp_path / ".local" / "bin"
    binaries.mkdir(parents=True)

    def stub(name, body):
        path = binaries / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
        path.chmod(0o755)

    return stub, {"HOME": str(tmp_path), "PATH": os.pathsep.join([os.path.dirname(sys.executable), os.defpath]), "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.mark.parametrize("pg_storage", ["", "postgres:postgres-data", "postgres:"])
def test_setup_context_and_secret_rotation(tmp_path, script_env, pg_storage):
    stub, env = script_env
    (tmp_path / "sentinel").mkdir()
    (tmp_path / "demo-app/api").mkdir(parents=True)
    (tmp_path / "requirements-sentinel.txt").touch()
    env["AUTONOMY"] = "on"
    env["PG_STORAGE"] = pg_storage
    env["PREVIOUS"] = "12" if pg_storage else ""
    stub("kind", 'if [[ "$1" == get ]]; then echo sentinel; fi')
    stub("docker", 'if [[ "${!#}" == - ]]; then cat >/dev/null; elif [[ "$1" == image ]]; then echo sha256:fixture; elif [[ "$1" == inspect ]]; then echo false; elif [[ "$1" == start ]]; then touch "node-started-$2"; fi')
    stub("kubectl", '''
if [[ "$1 $2 $3" == "--context kind-sentinel get" || "$1 $2 $3" == "--context kind-sentinel wait" ]]; then exit 0; fi
[[ "$1 $2 $3 $4" == "--context kind-sentinel -n sentinel-demo" ]]
shift 4
case "$1 $2" in
  "get deployment") printf %s "$PG_STORAGE" ;;
  "apply -f")
    if [[ $3 == k8s/postgres.yaml ]]; then
      if [[ $PG_STORAGE == postgres: ]]; then [[ $4 == -l && $5 == '!sentinel.managed' ]]; else [[ $# == 3 ]]; fi
      touch pg-applied
    fi ;;
  "get secret") printf %s "$PREVIOUS" ;;
  "create -f"|"replace -f")
    if [[ -n "$PREVIOUS" ]]; then [[ "$1" == replace ]]; else [[ "$1" == create ]]; fi
    python3 -c 'import json, os, sys
s = json.load(sys.stdin)
assert s["data"] == {"AUTONOMY": "b24="}
assert s["metadata"].get("resourceVersion", "") == os.environ["PREVIOUS"]'
    echo 13 ;;
  "patch deployment")
    python3 -c 'import json,sys
assert json.loads(sys.argv[1])["spec"]["template"]["metadata"]["annotations"]["sentinel.config-version"] == "13/sha256:fixture"' "${!#}"
    echo "$3" >> patched ;;
esac''')
    subprocess.run(["bash", "scripts/k8s-up.sh"], cwd=tmp_path, env=env, check=True, capture_output=True)
    assert (tmp_path / "node-started-sentinel").exists()  # stopped kind node is resumed
    assert (tmp_path / "pg-applied").exists()
    assert (tmp_path / "patched").read_text().splitlines() == ["api", "sentinel"]


def _pods_json(specs):
    return json.dumps({
        "items": [
            {
                "metadata": {"name": name},
                "spec": {"nodeName": node},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            }
            for name, node in specs
        ]
    })


def _install_demo_stubs(stub, initial_api_pods=None, after_rebalance_pods=None, select_api_pods=""):
    api_pods = initial_api_pods or _pods_json([
        ("api-aaa", "sentinel-worker"),
        ("api-bbb", "sentinel-worker2"),
    ])
    rebalanced_pods = after_rebalance_pods or api_pods
    ns_pods = json.dumps({
        "items": [
            {
                "metadata": {"name": "api-aaa", "labels": {"app": "api"}},
                "spec": {"nodeName": "sentinel-worker"},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            },
            {
                "metadata": {"name": "api-bbb", "labels": {"app": "api"}},
                "spec": {"nodeName": "sentinel-worker2"},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            },
            {
                "metadata": {"name": "postgres-0", "labels": {"app": "postgres"}},
                "spec": {"nodeName": "sentinel-control-plane"},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            },
            {
                "metadata": {"name": "prometheus-0", "labels": {"app": "prometheus"}},
                "spec": {"nodeName": "sentinel-worker"},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            },
            {
                "metadata": {"name": "sentinel-0", "labels": {"app": "sentinel"}},
                "spec": {"nodeName": "sentinel-control-plane"},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            },
        ]
    })
    stub("kubectl", f'''
[[ "$1 $2 $3 $4" == "--context kind-sentinel -n sentinel-demo" ]]
shift 4
case "$1" in
  patch)
    python3 -c 'import json,sys
p=json.loads(sys.argv[1])
assert p[0] == {{"op":"test","path":"/metadata/labels/sentinel.managed","value":"true"}}
assert p[1]["value"] == "api"
print(p[2]["value"].split(":")[1])' "${{!#}}" > version ;;
  get)
    if [[ "$2" == deployment ]]; then
      printf %s "${{PG_PVC-postgres-data}}"
    elif [[ "$2" == pods && "$*" == *"app=api"* ]]; then
      count=$(($(cat api_get_count 2>/dev/null || echo 0) + 1))
      echo "$count" > api_get_count
      if [[ -n '{select_api_pods}' && "$count" -ge 2 ]]; then
        printf '%s' '{select_api_pods}'
      elif [[ -f rebalanced ]]; then
        printf '%s' '{rebalanced_pods}'
      else
        printf '%s' '{api_pods}'
      fi
    elif [[ "$2" == pods ]]; then
      printf '%s' '{ns_pods}'
    fi ;;
  rollout)
    echo "$*" >> rollout_calls
    if [[ "$2" == restart ]]; then
      touch rebalanced
    fi ;;
  exec)
    [[ "$*" != *"$SENTINEL_TOKEN"* ]]
    printf '%s' "$2" > exec_pod
    printf '%s' "${{!#}}" > exec_cmd
    touch injected
    if [[ "${{EXEC_FAIL:-0}}" == "1" ]]; then
      echo "connection lost" >&2
      exit 1
    fi
    echo 200 ;;
esac''')
    stub("docker", '''
echo "$*" >> docker_calls
if [[ "$1" == stop ]]; then
  touch injected
fi''')
    stub("curl", '''
case "${!#}" in
  */health) printf '{"version":"%s"}' "$(cat version)" ;;
  */incidents)
    if [[ -f injected || "$(cat version 2>/dev/null || true)" == v2 ]]; then
      if [[ "${FAIL_INCIDENT:-0}" == "1" ]]; then
        echo '[{"id":3,"service":"api","state":"ESCALATED"}]'
      else
        echo '[{"id":3,"service":"api","state":"RESOLVED"},{"id":4,"service":"postgres","state":"RESOLVED"}]'
      fi
    else echo '[]'; fi ;;
esac''')


@pytest.mark.parametrize("fault", ["F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8"])
def test_demo_tracks_incident_and_guards_mutations(tmp_path, script_env, fault):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10")
    _install_demo_stubs(stub)
    result = subprocess.run(["bash", "-x", "scripts/k8s-demo.sh", fault], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 0
    expected_id = 4 if fault == "F4" else 3
    assert f"Incident #{expected_id} is RESOLVED" in result.stdout
    assert env["SENTINEL_TOKEN"] not in result.stdout + result.stderr

    if fault in POD_FAULT_PATHS:
        assert (tmp_path / "exec_pod").read_text() == "api-aaa"
        cmd = (tmp_path / "exec_cmd").read_text()
        assert POD_FAULT_PATHS[fault] in cmd
        assert "os.environ.get('SENTINEL_TOKEN'" in cmd
        assert env["SENTINEL_TOKEN"] not in cmd
    elif fault == "F8":
        assert (tmp_path / "docker_calls").read_text().splitlines() == [
            "stop sentinel-worker2",
            "start sentinel-worker2",
        ]


def test_demo_rejects_invalid_fault(tmp_path, script_env):
    stub, env = script_env
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F9"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode != 0
    for f in ("F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8"):
        assert f in result.stderr


def test_demo_pod_override_and_f5_tolerates_exec_exit(tmp_path, script_env):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10",
               POD="api-bbb", EXEC_FAIL="1")
    _install_demo_stubs(stub)
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F5"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 0
    assert (tmp_path / "exec_pod").read_text() == "api-bbb"
    assert "Incident #3 is RESOLVED" in result.stdout


def test_demo_f4_refuses_without_pvc(tmp_path, script_env):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10", PG_PVC="")
    _install_demo_stubs(stub)
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F4"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 1
    assert "F4 needs the PVC-backed postgres: run make k8s-down && make k8s-up" in result.stderr


def test_demo_f8_restores_node_in_exit_trap_on_failure(tmp_path, script_env):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10", FAIL_INCIDENT="1")
    _install_demo_stubs(stub)
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F8"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 1
    assert (tmp_path / "docker_calls").read_text().splitlines() == [
        "stop sentinel-worker2",
        "start sentinel-worker2",
    ]
    assert "Node sentinel-worker2 restored." in result.stdout


def test_demo_f8_refuses_node_with_non_api_pod(tmp_path, script_env):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10", POD="api-aaa")
    _install_demo_stubs(stub)
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F8"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 1
    assert "hosts non-api pods: ['prometheus-0']" in result.stderr
    assert not (tmp_path / "docker_calls").exists()


def test_demo_f8_rebalances_when_api_pods_share_node(tmp_path, script_env):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10")
    single_node = _pods_json([
        ("api-aaa", "sentinel-worker2"),
        ("api-bbb", "sentinel-worker2"),
        ("api-ccc", "sentinel-worker2"),
    ])
    spread_nodes = _pods_json([
        ("api-aaa", "sentinel-worker"),
        ("api-bbb", "sentinel-worker2"),
        ("api-ccc", "sentinel-worker2"),
    ])
    _install_demo_stubs(stub, initial_api_pods=single_node, after_rebalance_pods=spread_nodes)
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F8"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 0
    assert "Rebalancing api pods across workers..." in result.stdout
    rollout_calls = (tmp_path / "rollout_calls").read_text().splitlines()
    assert "rollout restart deployment/api" in rollout_calls
    assert "rollout status deployment/api --timeout=180s" in rollout_calls
    assert (tmp_path / "docker_calls").read_text().splitlines() == [
        "stop sentinel-worker2",
        "start sentinel-worker2",
    ]


def test_demo_f8_refuses_when_rebalance_leaves_pods_on_one_node(tmp_path, script_env):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10")
    single_node = _pods_json([
        ("api-aaa", "sentinel-worker2"),
        ("api-bbb", "sentinel-worker2"),
        ("api-ccc", "sentinel-worker2"),
    ])
    _install_demo_stubs(stub, initial_api_pods=single_node)
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F8"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 1
    assert "Rebalancing api pods across workers..." in result.stdout
    assert "fewer than 2 worker nodes after rebalance" in result.stderr
    rollout_calls = (tmp_path / "rollout_calls").read_text().splitlines()
    assert "rollout restart deployment/api" in rollout_calls
    assert "rollout status deployment/api --timeout=180s" in rollout_calls
    assert not (tmp_path / "docker_calls").exists()


def test_demo_f8_refuses_target_node_hosting_all_ready_api_pods(tmp_path, script_env):
    stub, env = script_env
    env.update(SENTINEL_TOKEN="fixture", BASELINE_WAIT_S="0", POLL_TIMEOUT_S="10")
    all_on_worker2 = _pods_json([
        ("api-aaa", "sentinel-worker2"),
        ("api-bbb", "sentinel-worker2"),
    ])
    _install_demo_stubs(stub, select_api_pods=all_on_worker2)
    result = subprocess.run(["bash", "scripts/k8s-demo.sh", "F8"], cwd=tmp_path, env=env,
                            timeout=15, capture_output=True, text=True)
    assert result.returncode == 1
    assert "hosts every Ready api pod" in result.stderr
    assert not (tmp_path / "docker_calls").exists()
