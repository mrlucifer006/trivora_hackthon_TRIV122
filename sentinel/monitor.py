"""Monitoring collectors for Prometheus metrics and Docker containers."""

from collections.abc import Mapping
import json
import math
import time
from typing import Any

import httpx

MANAGED_LABEL_KEY = "sentinel.managed"
MANAGED_LABEL_VAL = "true"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_PROJECT_VAL = "sentinel"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
DEPENDS_ON_LABEL = "sentinel.depends_on"


def _container_labels(container: Any) -> dict[str, Any]:
    """Return container labels from `labels` or `attrs.Config.Labels`."""
    labels = getattr(container, "labels", None)
    if isinstance(labels, Mapping):
        return dict(labels)
    attrs = getattr(container, "attrs", None) or {}
    config_labels = (attrs.get("Config") or {}).get("Labels")
    return dict(config_labels) if isinstance(config_labels, Mapping) else {}


def _is_managed_labels(labels: Mapping[str, Any]) -> bool:
    """Return True only for Compose project 'sentinel' containers with sentinel.managed=true."""
    managed = str(labels.get(MANAGED_LABEL_KEY) or "").strip().lower()
    project = str(labels.get(COMPOSE_PROJECT_LABEL) or "").strip()
    return managed == MANAGED_LABEL_VAL and project == COMPOSE_PROJECT_VAL


def _managed_containers(docker_client: Any) -> list[Any]:
    """List containers in Compose project 'sentinel' explicitly labelled sentinel.managed=true."""
    if docker_client is None:
        return []
    filters = {
        "label": [
            f"{MANAGED_LABEL_KEY}={MANAGED_LABEL_VAL}",
            f"{COMPOSE_PROJECT_LABEL}={COMPOSE_PROJECT_VAL}",
        ]
    }
    try:
        containers = docker_client.containers.list(all=True, filters=filters)
    except TypeError:
        containers = docker_client.containers.list()
    return [
        c
        for c in containers
        if _is_managed_labels(_container_labels(c))
    ]


def _service_name(container: Any) -> str:
    """Resolve Compose service name or fallback container name."""
    labels = _container_labels(container)
    svc = labels.get(COMPOSE_SERVICE_LABEL)
    if svc:
        return str(svc)
    name = getattr(container, "name", "") or ""
    return str(name).lstrip("/")


def _container_resources(container: Any) -> tuple[float, float, str, str]:
    """Extract (cpu_pct, mem_mb, state, health) from a Docker container."""
    attrs = getattr(container, "attrs", None) or {}
    state_info = attrs.get("State") or {}
    state = str(
        getattr(container, "status", None) or state_info.get("Status") or "unknown"
    ).lower()
    health_info = state_info.get("Health") or {}
    health = str(health_info.get("Status") or "none").lower()

    cpu_pct = 0.0
    mem_mb = 0.0
    if state == "running":
        try:
            stats = container.stats(stream=False) or {}
            cpu_stats = stats.get("cpu_stats") or {}
            precpu_stats = stats.get("precpu_stats") or {}
            cpu_usage = cpu_stats.get("cpu_usage") or {}
            precpu_usage = precpu_stats.get("cpu_usage") or {}

            cpu_delta = float(cpu_usage.get("total_usage", 0)) - float(
                precpu_usage.get("total_usage", 0)
            )
            system_delta = float(cpu_stats.get("system_cpu_usage", 0)) - float(
                precpu_stats.get("system_cpu_usage", 0)
            )
            percpu = cpu_usage.get("percpu_usage") or []
            online_cpus = int(cpu_stats.get("online_cpus") or len(percpu) or 1)
            if system_delta > 0.0 and cpu_delta >= 0.0:
                cpu_pct = (cpu_delta / system_delta) * online_cpus * 100.0

            mem_stats = stats.get("memory_stats") or {}
            usage = float(mem_stats.get("usage", 0))
            mem_detail = mem_stats.get("stats") or {}
            cache = float(
                mem_detail.get("cache") or mem_detail.get("inactive_file") or 0.0
            )
            mem_mb = max(0.0, usage - cache) / (1024.0 * 1024.0)
        except Exception:
            cpu_pct = 0.0
            mem_mb = 0.0

    return round(cpu_pct, 2), round(mem_mb, 2), state, health


def _query_prom(prom_url: str, expr: str) -> dict[str, float] | None:
    """Run an instant PromQL query and return {job_or_service: value}, or None on failure."""
    if not prom_url:
        return None
    url = f"{prom_url.rstrip('/')}/api/v1/query"
    try:
        resp = httpx.get(url, params={"query": expr}, timeout=3.0)
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        return None

    if not isinstance(payload, dict) or payload.get("status") != "success":
        return None
    results = (payload.get("data") or {}).get("result") or []
    out: dict[str, float] = {}
    for item in results:
        metric = item.get("metric") or {}
        job = metric.get("job") or metric.get("service")
        if not job:
            continue
        raw_val = (item.get("value") or [None, None])[1]
        if raw_val is None:
            continue
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        if math.isnan(val) or math.isinf(val):
            continue
        out[str(job)] = val
    return out


def sample(prom_url: str, docker_client: Any) -> list[dict[str, Any]]:
    """Collect one metric and container-state snapshot per managed service."""
    p95_map = _query_prom(
        prom_url,
        "histogram_quantile(0.95, sum by (job, le) (rate(http_request_duration_seconds_bucket[10s])))",
    )
    rps_map = _query_prom(
        prom_url,
        "sum by (job) (rate(http_requests_total[10s]))",
    )
    err_rps_map = _query_prom(
        prom_url,
        "sum by (job) (rate(http_errors_total[10s]))",
    )

    samples: list[dict[str, Any]] = []
    for container in _managed_containers(docker_client):
        svc = _service_name(container)
        if not svc:
            continue
        p95 = p95_map.get(svc) if p95_map is not None else None
        rps = rps_map.get(svc) if rps_map is not None else None
        if rps is None or err_rps_map is None:
            error_rate: float | None = None
        elif rps > 0.0:
            err_rps = err_rps_map.get(svc, 0.0)
            error_rate = min(1.0, max(0.0, err_rps / rps))
        else:
            err_rps = err_rps_map.get(svc)
            error_rate = 0.0 if (err_rps is None or err_rps == 0.0) else 1.0
        cpu, mem, state, health = _container_resources(container)
        samples.append(
            {
                "service": svc,
                "p95": p95,
                "error_rate": error_rate,
                "rps": rps,
                # False = Prometheus answered but does not scrape this service (e.g. postgres): no HTTP metrics by design.
                "http": None if rps_map is None else svc in rps_map,
                "cpu": cpu,
                "mem": mem,
                "state": state,
                "health": health,
            }
        )
    return samples


def logs(docker_client: Any, service: str, tail: int = 100) -> list[str]:
    """Return the last `tail` log lines for a managed service container."""
    for container in _managed_containers(docker_client):
        if _service_name(container) == service:
            raw = container.logs(tail=tail)
            if isinstance(raw, bytes):
                text = raw.decode("utf-8", errors="replace")
            else:
                text = str(raw)
            return text.splitlines()
    return []


def events(docker_client: Any, since: float) -> list[dict[str, Any]]:
    """Return die, oom, and health_status events since `since` for managed containers."""
    if docker_client is None:
        return []
    until = time.time()
    try:
        stream = docker_client.events(since=since, until=until, decode=True)
    except TypeError:
        stream = docker_client.events(since=since)

    results: list[dict[str, Any]] = []
    for raw in stream:
        if isinstance(raw, (bytes, str)):
            try:
                ev = json.loads(raw)
            except Exception:
                continue
        elif isinstance(raw, dict):
            ev = raw
        else:
            continue

        ev_type_group = ev.get("Type")
        if ev_type_group and ev_type_group != "container":
            continue

        actor = ev.get("Actor") or {}
        attrs = actor.get("Attributes") or {}
        if not _is_managed_labels(attrs):
            continue

        action = str(ev.get("Action") or ev.get("status") or "").strip()
        if action in ("die", "oom"):
            norm_type = action
        elif action.startswith("health_status"):
            if ":" in action:
                norm_type = action.split(":", 1)[1].strip().lower()
            else:
                norm_type = str(attrs.get("health_status") or "health_status").lower()
        else:
            continue

        service = str(
            attrs.get(COMPOSE_SERVICE_LABEL)
            or attrs.get("name")
            or ev.get("service")
            or ""
        ).lstrip("/")
        if not service:
            continue

        if "timeNano" in ev and ev["timeNano"] is not None:
            ts = float(ev["timeNano"]) / 1e9
        elif "time" in ev and ev["time"] is not None:
            ts = float(ev["time"])
        else:
            ts = float(ev.get("ts") or until)

        results.append({"service": service, "type": norm_type, "ts": ts})
    return results


def dependencies(docker_client: Any) -> dict[str, list[str]]:
    """Build {service: [deps...]} from sentinel.depends_on labels on managed containers."""
    deps: dict[str, list[str]] = {}
    for container in _managed_containers(docker_client):
        svc = _service_name(container)
        if not svc:
            continue
        labels = _container_labels(container)
        raw_deps = labels.get(DEPENDS_ON_LABEL) or ""
        deps[svc] = [d.strip() for d in str(raw_deps).split(",") if d.strip()]
    return deps
