"""Label-scoped remediation executor for Project Sentinel."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

COMPOSE_PROJECT = "sentinel"
MANAGED_LABEL_KEY = "sentinel.managed"
MANAGED_LABEL_VALUE = "true"
SUPPORTED_ACTIONS = frozenset({"restart_container", "rollback_deployment"})


def _container_labels(container: Any) -> Mapping[str, Any]:
    """Return container labels from `labels` or `attrs.Config.Labels`."""
    labels = getattr(container, "labels", None)
    if isinstance(labels, Mapping):
        return labels
    attrs = getattr(container, "attrs", None)
    if isinstance(attrs, Mapping):
        config = attrs.get("Config")
        if isinstance(config, Mapping) and isinstance(config.get("Labels"), Mapping):
            return config["Labels"]
    return {}


def _has_managed_label(container: Any) -> bool:
    """Return True only when the container explicitly carries sentinel.managed=true."""
    labels = _container_labels(container)
    if not labels:
        return False
    val = labels.get(MANAGED_LABEL_KEY)
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() == MANAGED_LABEL_VALUE if val is not None else False


def _matches_compose_target(container: Any, target: str, project: str = COMPOSE_PROJECT) -> bool:
    """Return True only when container belongs to Compose project `sentinel` and service `target`."""
    labels = _container_labels(container)
    proj_label = labels.get("com.docker.compose.project")
    svc_label = labels.get("com.docker.compose.service")
    name = str(getattr(container, "name", "") or "").lstrip("/")
    expected_names = {f"{project}-{target}-1", f"{project}_{target}_1"}

    if proj_label is not None:
        if str(proj_label) != project:
            return False
        if svc_label is not None:
            return str(svc_label) == target
        return name in expected_names

    if name in expected_names:
        return svc_label is None or str(svc_label) == target
    return False


def _find_containers(client: Any, target: str) -> list[Any]:
    """Locate Docker container(s) scoped to Compose project `sentinel` and `target`."""
    containers_api = client.containers
    listed: Any = None
    try:
        listed = containers_api.list(all=True)
    except TypeError:
        try:
            listed = containers_api.list()
        except Exception:
            listed = None
    except Exception:
        listed = None

    if isinstance(listed, list):
        return [c for c in listed if _matches_compose_target(c, target)]

    for candidate_name in (f"{COMPOSE_PROJECT}-{target}-1", f"{COMPOSE_PROJECT}_{target}_1"):
        try:
            container = containers_api.get(candidate_name)
        except Exception:
            continue
        if container is not None and _matches_compose_target(container, target):
            return [container]
    return []


def _require_managed_containers(client: Any, target: str) -> list[Any]:
    """Resolve sentinel-scoped target containers and enforce sentinel.managed=true."""
    containers = _find_containers(client, target)
    if not containers:
        raise LookupError(f"Managed container not found for target '{target}' in project '{COMPOSE_PROJECT}'")
    for container in containers:
        if not _has_managed_label(container):
            raise PermissionError(
                f"Refusing action on '{target}': missing {MANAGED_LABEL_KEY}={MANAGED_LABEL_VALUE} label"
            )
    return containers


def execute(
    action_type: str,
    target: str,
    *,
    docker_client: Any = None,
    run_cmd: Callable[..., Any] | None = None,
    compose_file: str | None = None,
) -> str:
    """Execute an allowlisted remediation action against a sentinel.managed=true target."""
    if action_type not in SUPPORTED_ACTIONS:
        raise ValueError(f"Unsupported action type: {action_type}")

    if docker_client is None:
        import docker  # imported lazily so mocked unit tests do not require a Docker daemon

        client = docker.from_env()
    else:
        client = docker_client

    containers = _require_managed_containers(client, target)

    if action_type == "restart_container":
        for container in containers:
            container.restart(timeout=10)
        return f"restarted {target}"

    if target != "api":
        raise ValueError(f"rollback_deployment only supports target 'api', got '{target}'")

    env = os.environ.copy()
    env["API_TAG"] = "v1"
    cmd = ["docker", "compose", "-p", COMPOSE_PROJECT]
    cf = compose_file if compose_file is not None else os.environ.get("COMPOSE_FILE")
    if cf:
        cmd.extend(["-f", str(cf)])
    cmd.extend(["up", "-d", "--no-deps", "api"])

    runner = run_cmd if run_cmd is not None else subprocess.run
    runner(cmd, env=env, check=True, capture_output=True, text=True, timeout=60)
    return f"rolled back {target} to v1"
