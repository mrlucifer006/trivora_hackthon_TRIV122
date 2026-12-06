"""Kubernetes backend: monitor Deployments and their pods, and run allowlisted actions.

Plugs into SentinelEngine through its sample/logs/events/deps/execute/images hooks, so
detection, the AI debate, governance and verification are shared with the Docker backend.

Each managed Deployment (label ``sentinel.managed=true`` in ``SENTINEL_K8S_NAMESPACE``) is
one *service*. Its sample aggregates the pods (worst pod CPU, service-level p95/error rate)
and carries a ``pods`` list with per-pod detail for the dashboard and the evidence pack.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import PurePosixPath
import threading
import time
from typing import Any

import httpx

logger = logging.getLogger("sentinel.k8s")

MANAGED_SELECTOR = "sentinel.managed=true"
DEPENDS_ON_ANNOTATION = "sentinel.depends_on"
REVISION_ANNOTATION = "deployment.kubernetes.io/revision"
DEFAULT_NAMESPACE = "sentinel-demo"
API_TIMEOUT_S = 5
UNHEALTHY_DELAY_S = 15.0
YOUNG_POD_GRACE_S = 60.0
RECENT_RESTART_WINDOW_S = 300.0

# Prometheus relabels each scraped pod with job=<app label> and pod=<pod name> (k8s/prometheus.yaml).
_Q_P95_SVC = 'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{pod=~"%s"}[15s])))'
_Q_P95_POD = "histogram_quantile(0.95, sum by (pod, le) (rate(http_request_duration_seconds_bucket[15s])))"
_Q_RPS_POD = "sum by (pod) (rate(http_requests_total[15s]))"
_Q_ERR_POD = "sum by (pod) (rate(http_errors_total[15s]))"
_Q_CPU_POD = "sum by (pod) (rate(process_cpu_seconds_total[15s])) * 100"
_Q_MEM_POD = "sum by (pod) (process_resident_memory_bytes) / 1048576"


def _query(prom_url: str, expr: str, label: str) -> dict[str, float] | None:
    """Instant PromQL query -> {label value: number}; None when Prometheus is unreachable."""
    try:
        resp = httpx.get(f"{prom_url.rstrip('/')}/api/v1/query", params={"query": expr}, timeout=3.0)
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "vector" or not isinstance(data.get("result"), list):
        return None
    out: dict[str, float] = {}
    for item in data["result"]:
        try:
            key = item["metric"].get(label) if label else ""
            val = float(item["value"][1])
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
            return None
        if (key or not label) and math.isfinite(val):
            out[str(key)] = val
    return out


def _error_rate(rps: float | None, err: float | None) -> float | None:
    if rps is None:
        return None
    if rps <= 0.0:
        return 0.0 if not err else 1.0
    return min(1.0, max(0.0, (err or 0.0) / rps))


def _round(val: float | None, digits: int = 2) -> float | None:
    return None if val is None else round(val, digits)


def _controller_uid(obj: Any, kind: str) -> str | None:
    return next((o.uid for o in obj.metadata.owner_references or [] if o.controller and o.kind == kind), None)


def _ready(pod: Any) -> bool:
    return any(c.type == "Ready" and c.status == "True" for c in pod.status.conditions or [])


def _ready_false_ts(pod: Any) -> float | None:
    for c in pod.status.conditions or []:
        if c.type == "Ready" and c.status == "False":
            ts = getattr(c, "last_transition_time", None)
            return ts.timestamp() if ts is not None else None
    return None


def _recently_restarted(pod: Any, now: float) -> bool:
    for st in pod.status.container_statuses or []:
        term = getattr(getattr(st, "last_state", None), "terminated", None)
        finished = getattr(term, "finished_at", None)
        # Kubelet marks containers lost to a node/Docker restart as "Unknown"; that is not a pod fault.
        if getattr(term, "reason", None) == "Unknown":
            continue
        if finished is not None and (now - finished.timestamp()) <= RECENT_RESTART_WINDOW_S:
            return True
    return False


def _workload_container(containers: list[Any], service: str) -> Any:
    return next((c for c in containers if c.name == service), containers[0])


class Cluster:
    """Thin wrapper over the Kubernetes API, scoped to one namespace and managed Deployments."""

    def __init__(self, core: Any, apps: Any, *, namespace: str = DEFAULT_NAMESPACE, prom_url: str = "") -> None:
        self.core, self.apps, self.namespace, self.prom_url = core, apps, namespace, prom_url
        self._lock = threading.Lock()
        self._restarts: dict[str, int] = {}  # "pod/container" -> last seen restartCount
        self._pod_health: dict[str, tuple[bool, float | None, bool]] = {}  # uid -> (was_ready, not_ready_since, emitted)
        self._pod_cpu: dict[str, float] = {}
        self._last_node_warn_ts: float | None = None

    @classmethod
    def from_env(cls) -> "Cluster":
        from kubernetes import client, config  # imported lazily: only needed in k8s mode

        if os.environ.get("KUBERNETES_SERVICE_HOST"):
            config.load_incluster_config()
        else:
            config.load_kube_config()
        return cls(
            client.CoreV1Api(),
            client.AppsV1Api(),
            namespace=os.environ.get("SENTINEL_K8S_NAMESPACE", DEFAULT_NAMESPACE),
            prom_url=os.environ.get("PROM_URL", "http://prometheus:9090"),
        )

    # ---- discovery -------------------------------------------------------------------
    def _deployments(self) -> list[Any]:
        return list(self.apps.list_namespaced_deployment(
            self.namespace, label_selector=MANAGED_SELECTOR, _request_timeout=API_TIMEOUT_S,
        ).items)

    def _deployment(self, name: str) -> Any:
        for dep in self._deployments():
            if dep.metadata.name == name:
                return dep
        raise ValueError(f"{name} is not a managed Deployment in namespace {self.namespace}")

    def _selector(self, dep: Any) -> str:
        labels = dep.spec.selector.match_labels or {}
        return ",".join(f"{k}={v}" for k, v in sorted(labels.items()))

    def _replica_sets(self, dep: Any) -> list[Any]:
        candidates = self.apps.list_namespaced_replica_set(
            self.namespace, label_selector=self._selector(dep), _request_timeout=API_TIMEOUT_S,
        ).items
        return [rs for rs in candidates if _controller_uid(rs, "Deployment") == dep.metadata.uid]

    def _pods(self, dep: Any) -> list[Any]:
        owners = {rs.metadata.uid for rs in self._replica_sets(dep)}
        candidates = self.core.list_namespaced_pod(
            self.namespace, label_selector=self._selector(dep), _request_timeout=API_TIMEOUT_S,
        ).items
        return [p for p in candidates if _controller_uid(p, "ReplicaSet") in owners and not p.metadata.deletion_timestamp]

    def _node_readiness(self) -> dict[str, bool] | None:
        try:
            nodes = self.core.list_node(_request_timeout=API_TIMEOUT_S).items
        except Exception as exc:
            now = time.monotonic()
            with self._lock:
                if self._last_node_warn_ts is None or (now - self._last_node_warn_ts) >= 60.0:
                    self._last_node_warn_ts = now
                    logger.warning("Node list failed (%s)", type(exc).__name__)
            return None
        return {
            n.metadata.name: _ready(n)
            for n in nodes
            if getattr(getattr(n, "metadata", None), "name", None)
        }

    # ---- monitor hooks ---------------------------------------------------------------
    def sample(self) -> list[dict[str, Any]]:
        node_ready_map = self._node_readiness()
        q = {name: (_query(self.prom_url, expr, label) if self.prom_url else None)
             for name, expr, label in (
                 ("p95_pod", _Q_P95_POD, "pod"), ("rps_pod", _Q_RPS_POD, "pod"), ("err_pod", _Q_ERR_POD, "pod"),
                 ("cpu_pod", _Q_CPU_POD, "pod"), ("mem_pod", _Q_MEM_POD, "pod"))}
        get = lambda name, key: (q[name] or {}).get(key)  # noqa: E731
        samples: list[dict[str, Any]] = []
        pod_cpu: dict[str, float] = {}
        for dep in self._deployments():
            svc = dep.metadata.name
            desired = int(dep.spec.replicas or 0)
            ready = int(dep.status.ready_replicas or 0)
            expects_http = (dep.spec.template.metadata.annotations or {}).get("prometheus.io/scrape") == "true"
            pods = []
            for pod in self._pods(dep):
                name = pod.metadata.name
                cpu = get("cpu_pod", name)
                if cpu is not None:
                    pod_cpu[pod.metadata.uid] = cpu
                statuses = pod.status.container_statuses or []
                rps = get("rps_pod", name)
                node_name = pod.spec.node_name
                node_ready = node_ready_map.get(node_name) if (node_ready_map is not None and node_name) else None
                pods.append({
                    "name": name,
                    "node": node_name,
                    "node_ready": node_ready,
                    "phase": pod.status.phase,
                    "ready": _ready(pod),
                    "restarts": sum(int(s.restart_count or 0) for s in statuses),
                    "recently_restarted": _recently_restarted(pod, time.time()),
                    "image": _workload_container(pod.spec.containers, svc).image,
                    "cpu": _round(cpu),
                    "mem": _round(get("mem_pod", name)),
                    "p95": _round(get("p95_pod", name), 4),
                    "rps": _round(rps),
                    "error_rate": _round(_error_rate(rps, get("err_pod", name)), 4) if q["err_pod"] is not None else None,
                })
            names = [p["name"] for p in pods]
            rates = [get("rps_pod", name) for name in names]
            rps = sum(rates) if rates and all(r is not None for r in rates) else None
            errors = sum(get("err_pod", name) or 0 for name in names)
            p95 = None
            if self.prom_url and names and (expects_http or rps is not None):
                # Kubernetes names are DNS subdomains. A character class quotes dots in both PromQL and RE2.
                pattern = "|".join(name.replace(".", "[.]") for name in names)
                p95 = (_query(self.prom_url, _Q_P95_SVC % pattern, "") or {}).get("")
            cpus = [p["cpu"] for p in pods if p["cpu"] is not None]
            mems = [p["mem"] for p in pods if p["mem"] is not None]
            samples.append({
                "service": svc,
                "p95": p95,
                "rps": rps,
                "error_rate": _error_rate(rps, errors) if q["err_pod"] is not None else None,
                "http": expects_http or any(r is not None for r in rates),
                "cpu": max(cpus) if cpus else None,  # worst pod: one hot replica must be visible
                "mem": max(mems) if mems else None,
                "state": "running" if ready > 0 else "exited",
                "health": "healthy" if desired and ready >= desired else ("starting" if ready > 0 else "unhealthy"),
                "replicas": f"{ready}/{desired}",
                "pods": pods,
                "nodes_not_ready": sorted({p["node"] for p in pods if p["node"] and p["node_ready"] is False}),
                "backend": "k8s",
            })
        with self._lock:
            self._pod_cpu = pod_cpu
        return samples

    def logs(self, service: str, tail: int = 100) -> list[str]:
        if tail <= 0:
            return []
        pods = self._pods(self._deployment(service))
        per_pod = max(1, tail // max(1, len(pods)))
        lines: list[str] = []
        for pod in pods:
            try:
                text = self.core.read_namespaced_pod_log(
                    pod.metadata.name, self.namespace, tail_lines=per_pod,
                    container=_workload_container(pod.spec.containers, service).name, _request_timeout=API_TIMEOUT_S,
                )
            except Exception:
                continue
            lines.extend(f"[{pod.metadata.name}] {line}" for line in str(text).splitlines())
        return lines[-tail:]

    def events(self, since: float) -> list[dict[str, Any]]:
        """Container restarts and sustained NotReady pods since the last poll.

        Sentinel's own restarts delete the pod, so the replacement starts at restartCount 0
        and never shows up here as a crash.
        """
        out: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        health: dict[str, tuple[bool, float | None, bool]] = {}
        now = time.time()
        for dep in self._deployments():
            for pod in self._pods(dep):
                uid = pod.metadata.uid
                was_ready, not_ready_since, emitted = self._pod_health.get(uid, (False, None, False))
                if _ready(pod):
                    health[uid] = (True, None, False)
                else:
                    if not_ready_since is None:
                        trans = _ready_false_ts(pod)
                        not_ready_since = trans if trans is not None else now
                    created = getattr(pod.metadata, "creation_timestamp", None)
                    older_than_grace = created is not None and (now - created.timestamp()) >= YOUNG_POD_GRACE_S
                    if not emitted and (was_ready or older_than_grace) and (now - not_ready_since) >= UNHEALTHY_DELAY_S:
                        out.append({
                            "service": dep.metadata.name,
                            "type": "unhealthy",
                            "ts": now,
                            "pod": pod.metadata.name,
                            "reason": "NotReady",
                        })
                        emitted = True
                    health[uid] = (was_ready, not_ready_since, emitted)

                for st in pod.status.container_statuses or []:
                    key = f"{uid}/{st.name}"
                    count = int(st.restart_count or 0)
                    prev = self._restarts.get(key)
                    counts[key] = count
                    term = getattr(getattr(st, "last_state", None), "terminated", None)
                    finished = getattr(term, "finished_at", None)
                    if count <= (prev or 0) or (prev is None and (not finished or finished.timestamp() < since)):
                        continue
                    reason = str(getattr(term, "reason", "") or "")
                    out.append({
                        "service": dep.metadata.name,
                        "type": "oom" if reason == "OOMKilled" else "die",
                        "ts": finished.timestamp() if finished else now,
                        "pod": pod.metadata.name,
                        "reason": reason or "restart",
                    })
        self._restarts = counts  # Commit only after a complete poll, dropping departed pod UIDs.
        self._pod_health = health
        return out

    def dependencies(self) -> dict[str, list[str]]:
        deps: dict[str, list[str]] = {}
        for dep in self._deployments():
            raw = (dep.metadata.annotations or {}).get(DEPENDS_ON_ANNOTATION) or ""
            deps[dep.metadata.name] = [d.strip() for d in raw.split(",") if d.strip()]
        return deps

    def image_tags(self) -> dict[str, str]:
        return {d.metadata.name: _workload_container(d.spec.template.spec.containers, d.metadata.name).image
                for d in self._deployments()}

    # ---- execute hook ----------------------------------------------------------------
    def execute(self, action_type: str, target: str) -> str:
        dep = self._deployment(target)  # raises unless managed and in our namespace
        if action_type == "restart_container":
            return self._restart_worst_pod(dep)
        if action_type == "rollback_deployment":
            if target != "api":
                raise ValueError("rollback_deployment only supports target 'api'")
            return self._rollback(dep)
        raise ValueError(f"action {action_type} is not supported on Kubernetes")

    def _restart_worst_pod(self, dep: Any) -> str:
        """Delete faulty pod(s): all not-ready if >=2, else worst by (not_ready, recently_restarted, cpu)."""
        pods = self._pods(dep)
        if not pods:
            raise ValueError(f"Deployment {dep.metadata.name} has no pods")
        with self._lock:
            cpu = dict(self._pod_cpu)
        now = time.time()
        not_ready = [p for p in pods if not _ready(p)]

        def badness(pod: Any) -> tuple[int, int, float]:
            return int(not _ready(pod)), int(_recently_restarted(pod, now)), cpu.get(pod.metadata.uid, 0.0)

        victims = not_ready if len(not_ready) >= 2 else [max(pods, key=badness)]
        if dep.metadata.name == "postgres":
            for victim in victims:
                container = _workload_container(victim.spec.containers, "postgres")
                data_dir = next((e.value for e in container.env or [] if e.name == "PGDATA"), "/var/lib/postgresql/data")
                claims = {v.name for v in victim.spec.volumes or [] if v.persistent_volume_claim}
                if not data_dir or not any(m.name in claims and PurePosixPath(data_dir).is_relative_to(m.mount_path)
                                           for m in container.volume_mounts or []):
                    raise ValueError("Restart would discard PostgreSQL data. Mount PGDATA on a persistent volume claim first.")
        current = self._deployment(dep.metadata.name)
        if current.metadata.uid != dep.metadata.uid or current.metadata.deletion_timestamp:
            raise ValueError("Deployment changed during pod selection")
        for victim in victims:
            self.core.delete_namespaced_pod(
                victim.metadata.name, self.namespace, _request_timeout=API_TIMEOUT_S,
                body={"preconditions": {"uid": victim.metadata.uid, "resourceVersion": victim.metadata.resource_version}},
            )
        if len(victims) == 1:
            return f"deleted pod {victims[0].metadata.name}; Deployment {dep.metadata.name} recreates it"
        names = ", ".join(v.metadata.name for v in victims)
        return f"deleted pods {names}; Deployment {dep.metadata.name} recreates them"

    def _rollback(self, dep: Any) -> str:
        """Roll the Deployment back to the previous ReplicaSet revision's container images."""
        current = int((dep.metadata.annotations or {}).get(REVISION_ANNOTATION) or 0)
        older = []
        for rs in self._replica_sets(dep):
            rev = int((rs.metadata.annotations or {}).get(REVISION_ANNOTATION) or 0)
            if 0 < rev < current:
                older.append((rev, rs))
        if not older:
            raise ValueError(f"Deployment {dep.metadata.name} has no previous revision to roll back to")
        rev, rs = max(older, key=lambda item: item[0])
        containers = [{"name": c.name, "image": c.image} for c in rs.spec.template.spec.containers]
        if {c["name"] for c in containers} != {c.name for c in dep.spec.template.spec.containers}:
            raise ValueError("Cannot roll back only images across different container sets")
        self.apps.patch_namespaced_deployment(
            dep.metadata.name, self.namespace, {
                "metadata": {"resourceVersion": dep.metadata.resource_version, "uid": dep.metadata.uid},
                "spec": {"template": {"spec": {"containers": containers}}},
            }, _request_timeout=API_TIMEOUT_S,
        )
        images = ", ".join(c["image"] for c in containers)
        return f"rolled back Deployment {dep.metadata.name} to revision {rev} ({images})"
