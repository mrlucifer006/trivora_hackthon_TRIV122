"""Exercise scripts/start.sh with isolated settings and command stubs."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def start_env(tmp_path):
    (tmp_path / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    binaries = tmp_path / ".local" / "bin"
    binaries.mkdir(parents=True)
    run_dir = tmp_path / "sentinel-run"
    run_dir.mkdir()
    (run_dir / ".env").write_text("SENTINEL_TOKEN=fixture\n")

    def stub(name, body):
        path = binaries / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
        path.chmod(0o755)

    stub("sudo", 'echo "sudo must not be called" >&2\nexit 99\n')
    stub("rsync", 'mkdir -p "${!#}"\nprintf "%s\\n" "$*" >> "${RUN_LOG_DIR}/rsync_calls"\n')

    env = {
        "HOME": str(tmp_path),
        "PATH": os.pathsep.join([os.path.dirname(sys.executable), os.defpath]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "SENTINEL_RUN_DIR": str(run_dir),
        "RUN_LOG_DIR": str(tmp_path),
        "DOCKER_POLL_S": "0",
        "DOCKER_WAIT_S": "5",
        "HEALTH_WAIT_S": "2",
        "K8S_WAIT_S": "2",
    }
    return stub, env, run_dir


def test_docker_down_desktop_linux_starts_user_service(tmp_path, start_env):
    stub, env, _ = start_env
    stub("docker", '''
case "$1" in
  info)
    if [[ -f "${RUN_LOG_DIR}/docker_started" ]]; then
      exit 0
    fi
    exit 1 ;;
  context)
    echo "desktop-linux" ;;
esac''')
    stub("systemctl", '''
printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/systemctl_calls"
touch "${RUN_LOG_DIR}/docker_started"''')
    stub("make", 'printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/make_calls"')
    stub("curl", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "compose"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert (tmp_path / "systemctl_calls").read_text().splitlines() == ["--user start docker-desktop"]


def test_existing_k8s_cluster_starts_stopped_nodes_without_k8s_up(tmp_path, start_env):
    stub, env, _ = start_env
    stub("docker", '''
case "$1" in
  info) exit 0 ;;
  inspect)
    if [[ "${!#}" == "sentinel-control-plane" ]]; then echo "true"; else echo "false"; fi ;;
  start)
    printf "%s\\n" "$2" >> "${RUN_LOG_DIR}/docker_start_calls" ;;
esac''')
    stub("kind", '''
case "$1 $2" in
  "get clusters") echo "sentinel" ;;
  "get nodes") printf "sentinel-control-plane\\nsentinel-worker\\nsentinel-worker2\\n" ;;
esac''')
    stub("kubectl", '''
if [[ "$*" == *"get nodes"* ]]; then
  printf "NAME STATUS ROLES AGE VERSION\\nsentinel-control-plane Ready control-plane 1d v1.31.0\\nsentinel-worker Ready <none> 1d v1.31.0\\nsentinel-worker2 Ready <none> 1d v1.31.0\\n"
elif [[ "$*" == *"rollout status"* ]]; then
  printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/rollout_calls"
fi''')
    stub("make", 'printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/make_calls"')
    stub("curl", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "k8s"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert (tmp_path / "docker_start_calls").read_text().splitlines() == [
        "sentinel-worker",
        "sentinel-worker2",
    ]
    assert not (tmp_path / "make_calls").exists()
    rollouts = (tmp_path / "rollout_calls").read_text()
    for dep in ("api", "postgres", "prometheus", "sentinel"):
        assert f"deployment/{dep}" in rollouts


def test_missing_k8s_cluster_runs_make_k8s_up(tmp_path, start_env):
    stub, env, _ = start_env
    stub("docker", "exit 0")
    stub("kind", 'if [[ "$1 $2" == "get clusters" ]]; then exit 0; fi')
    stub("make", 'printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/make_calls"')
    stub("curl", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "k8s"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert (tmp_path / "make_calls").read_text().splitlines() == ["k8s-up"]


def test_rebuild_runs_make_k8s_up(tmp_path, start_env):
    stub, env, _ = start_env
    stub("docker", "exit 0")
    stub("kind", 'if [[ "$1 $2" == "get clusters" ]]; then echo "sentinel"; fi')
    stub("make", 'printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/make_calls"')
    stub("curl", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "k8s", "--rebuild"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert (tmp_path / "make_calls").read_text().splitlines() == ["k8s-up"]


def test_compose_mode_runs_make_up(tmp_path, start_env):
    stub, env, _ = start_env
    stub("docker", "exit 0")
    stub("make", 'printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/make_calls"')
    stub("curl", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "compose"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert (tmp_path / "make_calls").read_text().splitlines() == ["up"]
    assert "http://localhost:8080" in result.stdout
    assert "http://localhost:8000/fault" in result.stdout
    assert "http://localhost:9090" in result.stdout
    assert "make demo F=F1" in result.stdout


def test_missing_env_exits_1_with_hint(tmp_path, start_env):
    stub, env, run_dir = start_env
    (run_dir / ".env").unlink()
    stub("docker", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "compose"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert "cp .env.example .env and fill in ADAPTION_API_KEY / SENTINEL_TOKEN" in result.stderr


def test_stop_k8s_stops_kind_nodes_without_delete(tmp_path, start_env):
    stub, env, _ = start_env
    stub("docker", '''
case "$1" in
  info) exit 0 ;;
  stop) printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/docker_calls" ;;
esac''')
    stub("kind", '''
case "$1" in
  delete) echo "kind delete must not be called" >&2; exit 99 ;;
  get)
    if [[ "$2" == "clusters" ]]; then echo "sentinel"
    elif [[ "$2" == "nodes" ]]; then printf "sentinel-control-plane\\nsentinel-worker\\nsentinel-worker2\\n"
    fi ;;
esac''')

    result = subprocess.run(["bash", "scripts/start.sh", "stop", "k8s"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert (tmp_path / "docker_calls").read_text().splitlines() == [
        "stop sentinel-control-plane sentinel-worker sentinel-worker2"
    ]


def test_invalid_mode_prints_usage_and_exits_2(tmp_path, start_env):
    _, env, _ = start_env
    result = subprocess.run(["bash", "scripts/start.sh", "invalid-mode"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 2
    assert "Usage:" in result.stderr


def test_refuses_run_dir_equal_to_home(tmp_path, start_env):
    stub, env, _ = start_env
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    (fake_home / "keep.txt").write_text("do not delete\n")
    env["HOME"] = str(fake_home)
    env["PATH"] = os.pathsep.join([str(tmp_path / ".local" / "bin"), env["PATH"]])
    env["SENTINEL_RUN_DIR"] = str(fake_home)
    stub("docker", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "compose"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert result.stderr.strip() != ""
    assert (fake_home / "keep.txt").read_text() == "do not delete\n"
    assert not (tmp_path / "rsync_calls").exists()


def test_refuses_non_empty_unrelated_run_dir(tmp_path, start_env):
    stub, env, _ = start_env
    unrelated = tmp_path / "unrelated-dir"
    unrelated.mkdir()
    (unrelated / "notes.txt").write_text("important\n")
    env["SENTINEL_RUN_DIR"] = str(unrelated)
    stub("docker", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "compose"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert result.stderr.strip() != ""
    assert (unrelated / "notes.txt").read_text() == "important\n"
    assert not (tmp_path / "rsync_calls").exists()


def test_empty_new_run_dir_succeeds_and_writes_marker(tmp_path, start_env):
    stub, env, _ = start_env
    new_dir = tmp_path / "brand-new-run"
    env["SENTINEL_RUN_DIR"] = str(new_dir)
    stub("docker", "exit 0")
    stub("rsync", 'mkdir -p "${!#}"\ntouch "${!#}/.env"\nprintf "%s\\n" "$*" >> "${RUN_LOG_DIR}/rsync_calls"\n')
    stub("make", 'printf "%s\\n" "$*" >> "${RUN_LOG_DIR}/make_calls"')
    stub("curl", "exit 0")

    result = subprocess.run(["bash", "scripts/start.sh", "compose"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert (new_dir / ".sentinel-run-dir").is_file()
    rsync_args = (tmp_path / "rsync_calls").read_text()
    assert "P .sentinel-run-dir" in rsync_args
