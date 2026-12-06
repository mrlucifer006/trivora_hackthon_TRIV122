"""Unit tests for sentinel.k8s.Cluster using SimpleNamespace fakes."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from sentinel import k8s


def _dep(
    name: str,
    *,
    uid: str | None = None,
    replicas: int = 2,
    ready_replicas: int = 2,
    image: str = "api:v1",
    annotations: dict[str, str] | None = None,
    match_labels: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            uid=uid or f"uid-{name}",
            annotations=annotations or {},
            labels={"sentinel.managed": "true"},
            resource_version="42",
            deletion_timestamp=None,
        ),
        spec=SimpleNamespace(
            replicas=replicas,
            selector=SimpleNamespace(match_labels=match_labels or {"app": name}),
            template=SimpleNamespace(
                metadata=SimpleNamespace(annotations={"prometheus.io/scrape": "true"} if name == "api" else {}),
                spec=SimpleNamespace(
                    containers=[SimpleNamespace(name=name, image=image)]
                )
            ),
        ),
        status=SimpleNamespace(ready_replicas=ready_replicas),
    )


def _pod(
    name: str,
    *,
    node: str = "worker-1",
    phase: str = "Running",
    ready: bool = True,
    restarts: int = 0,
    image: str = "api:v1",
    container_name: str = "api",
    owner: str | None = None,
    terminated_reason: str | None = None,
) -> SimpleNamespace:
    last_state = SimpleNamespace(
        terminated=SimpleNamespace(reason=terminated_reason) if terminated_reason else None
    )
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name, uid=f"pod-{name}", deletion_timestamp=None, resource_version="7",
            owner_references=[SimpleNamespace(kind="ReplicaSet", controller=True, uid=owner or f"rs-{name.split('-')[0]}")],
        ),
        spec=SimpleNamespace(
            node_name=node,
            containers=[SimpleNamespace(name=container_name, image=image)],
        ),
        status=SimpleNamespace(
            phase=phase,
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
            container_statuses=[
                SimpleNamespace(
                    name=container_name,
                    ready=ready,
                    restart_count=restarts,
                    image=image,
                    last_state=last_state,
                )
            ],
        ),
    )


def _rs(
    name: str,
    *,
    owner_uid: str,
    revision: int,
    image: str,
    container_name: str = "api",
) -> SimpleNamespace:
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            uid=name, owner_references=[SimpleNamespace(kind="Deployment", controller=True, uid=owner_uid)],
            annotations={k8s.REVISION_ANNOTATION: str(revision)},
        ),
        spec=SimpleNamespace(
            template=SimpleNamespace(
                spec=SimpleNamespace(
                    containers=[SimpleNamespace(name=container_name, image=image)]
                )
            )
        ),
    )


def _node(name: str, *, ready: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        status=SimpleNamespace(
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")]
        ),
    )


class _FakeCore:
    def __init__(
        self,
        pods_by_selector: dict[str, list[SimpleNamespace]],
        logs: dict[str, str] | None = None,
        nodes: list[SimpleNamespace] | None = None,
    ):
        self.pods_by_selector = pods_by_selector
        self.logs = logs or {}
        self.nodes = list(nodes) if nodes is not None else []
        self.deleted = []

    def list_node(self, *, _request_timeout):
        return SimpleNamespace(items=list(self.nodes))

    def list_namespaced_pod(self, namespace: str, label_selector: str = "", *, _request_timeout):
        return SimpleNamespace(items=list(self.pods_by_selector.get(label_selector, [])))

    def read_namespaced_pod_log(self, name: str, namespace: str, tail_lines: int = 100, *, container: str, _request_timeout) -> str:
        return self.logs.get(name, "")

    def delete_namespaced_pod(self, name: str, namespace: str, body: dict, *, _request_timeout) -> None:
        self.deleted.append((name, namespace, body))


class _FakeApps:
    def __init__(
        self,
        deployments: list[SimpleNamespace],
        replica_sets: list[SimpleNamespace] | None = None,
    ):
        self.deployments = deployments
        self.replica_sets = replica_sets if replica_sets is not None else [
            _rs(f"rs-{d.metadata.name}", owner_uid=d.metadata.uid, revision=1, image="api:v1")
            for d in deployments
        ]
        self.patched: list[tuple[str, str, dict]] = []

    def list_namespaced_deployment(self, namespace: str, label_selector: str = "", *, _request_timeout):
        assert label_selector == "sentinel.managed=true"
        return SimpleNamespace(items=[d for d in self.deployments if d.metadata.labels.get("sentinel.managed") == "true"])

    def list_namespaced_replica_set(self, namespace: str, label_selector: str = "", *, _request_timeout):
        return SimpleNamespace(items=list(self.replica_sets))

    def patch_namespaced_deployment(self, name: str, namespace: str, body: dict, *, _request_timeout) -> None:
        self.patched.append((name, namespace, body))


def test_sample_aggregation_health_replicas_and_pods(monkeypatch):
    deps = [
        _dep("api", replicas=2, ready_replicas=2),
        _dep("worker", replicas=2, ready_replicas=1),
        _dep("db", replicas=1, ready_replicas=0, image="postgres:16-alpine"),
    ]
    pods_by_sel = {
        "app=api": [
            _pod("api-1", node="w1", ready=True, restarts=0, image="api:v1"),
            _pod("api-2", node="w2", ready=True, restarts=1, image="api:v1"),
        ],
        "app=worker": [
            _pod("worker-1", node="w1", ready=True, restarts=0, image="worker:v1"),
            _pod("worker-2", node="w2", ready=False, restarts=2, image="worker:v1"),
        ],
        "app=db": [
            _pod("db-0", node="w1", phase="Pending", ready=False, restarts=0, image="postgres:16-alpine"),
        ],
    }
    prom_data = {
        k8s._Q_P95_SVC % "api-1|api-2": {"": 0.12},
        k8s._Q_P95_POD: {"api-1": 0.04, "api-2": 0.25},
        k8s._Q_RPS_POD: {"api-1": 10.0, "api-2": 10.0},
        k8s._Q_ERR_POD: {"api-1": 0.0, "api-2": 1.0},
        k8s._Q_CPU_POD: {"api-1": 12.345, "api-2": 91.678, "worker-1": 5.0},
        k8s._Q_MEM_POD: {"api-1": 100.0, "api-2": 140.5},
    }
    monkeypatch.setattr(k8s, "_query", lambda url, expr, label: prom_data.get(expr, {}))

    cluster = k8s.Cluster(
        _FakeCore(pods_by_sel, nodes=[_node("w1", ready=True), _node("w2", ready=True)]),
        _FakeApps(deps),
        prom_url="http://prom:9090",
    )
    samples = {s["service"]: s for s in cluster.sample()}

    api = samples["api"]
    assert api["backend"] == "k8s"
    assert api["health"] == "healthy"
    assert api["state"] == "running"
    assert api["replicas"] == "2/2"
    assert api["cpu"] == 91.68
    assert api["mem"] == 140.5
    assert api["p95"] == 0.12
    assert api["error_rate"] == pytest.approx(0.05)
    assert api["nodes_not_ready"] == []

    p1, p2 = api["pods"]
    assert p1 == {
        "name": "api-1",
        "node": "w1",
        "node_ready": True,
        "phase": "Running",
        "ready": True,
        "restarts": 0,
        "recently_restarted": False,
        "image": "api:v1",
        "cpu": 12.35,
        "mem": 100.0,
        "p95": 0.04,
        "rps": 10.0,
        "error_rate": 0.0,
    }
    assert p2["name"] == "api-2"
    assert p2["restarts"] == 1
    assert p2["cpu"] == 91.68
    assert p2["error_rate"] == 0.1

    assert samples["worker"]["health"] == "starting"
    assert samples["worker"]["replicas"] == "1/2"
    assert samples["db"]["health"] == "unhealthy"
    assert samples["db"]["state"] == "exited"
    assert samples["db"]["replicas"] == "0/1"


def test_events_restart_oom_first_sight_and_deleted_pod():
    dep = _dep("api")
    pod_a = _pod("api-a", restarts=1)
    pod_b = _pod("api-b", restarts=0)
    core = _FakeCore({"app=api": [pod_a, pod_b]})
    cluster = k8s.Cluster(core, _FakeApps([dep]))

    # First sight records baseline counts and emits nothing.
    assert cluster.events(0.0) == []

    # Normal restart increment -> 'die'.
    pod_a.status.container_statuses[0].restart_count = 2
    evs1 = cluster.events(0.0)
    assert len(evs1) == 1
    assert evs1[0]["service"] == "api"
    assert evs1[0]["type"] == "die"
    assert evs1[0]["pod"] == "api-a"

    # OOMKilled increment -> 'oom'.
    pod_b.status.container_statuses[0].restart_count = 1
    pod_b.status.container_statuses[0].last_state = SimpleNamespace(
        terminated=SimpleNamespace(reason="OOMKilled")
    )
    evs2 = cluster.events(0.0)
    assert len(evs2) == 1
    assert evs2[0]["type"] == "oom"
    assert evs2[0]["pod"] == "api-b"

    # Sentinel deletes pod_a and Deployment creates replacement pod_c with restartCount 0 -> not emitted.
    core.pods_by_selector["app=api"] = [pod_b, _pod("api-c", restarts=0)]
    assert cluster.events(0.0) == []


def test_logs_dependencies_and_image_tags():
    deps = [
        _dep("api", image="api:v2", annotations={k8s.DEPENDS_ON_ANNOTATION: "postgres, redis"}),
        _dep("postgres", image="postgres:16-alpine"),
    ]
    core = _FakeCore(
        {
            "app=api": [_pod("api-1"), _pod("api-2")],
            "app=postgres": [_pod("pg-0", container_name="postgres", image="postgres:16-alpine")],
        },
        logs={"api-1": "line one\nline two", "api-2": "error 500"},
    )
    cluster = k8s.Cluster(core, _FakeApps(deps))

    log_lines = cluster.logs("api", tail=10)
    assert log_lines == ["[api-1] line one", "[api-1] line two", "[api-2] error 500"]
    assert cluster.dependencies() == {"api": ["postgres", "redis"], "postgres": []}
    assert cluster.image_tags() == {"api": "api:v2", "postgres": "postgres:16-alpine"}


def test_execute_restart_prefers_not_ready_else_hottest_cpu(monkeypatch):
    dep = _dep("api", replicas=2, ready_replicas=1)
    p1 = _pod("api-1", ready=True)
    p2 = _pod("api-2", ready=False)
    core = _FakeCore({"app=api": [p1, p2]})
    monkeypatch.setattr(
        k8s,
        "_query",
        lambda url, expr, label: {"api-1": 95.0, "api-2": 5.0} if expr == k8s._Q_CPU_POD else {},
    )
    cluster = k8s.Cluster(core, _FakeApps([dep]), namespace="sentinel-demo", prom_url="http://prom:9090")
    cluster.sample()

    msg1 = cluster.execute("restart_container", "api")
    assert "api-2" in msg1
    assert core.deleted == [("api-2", "sentinel-demo", {"preconditions": {"uid": "pod-api-2", "resourceVersion": "7"}})]

    # When all pods are ready, delete the hottest-CPU pod.
    p2.status.container_statuses[0].ready = True
    p2.status.conditions[0].status = "True"
    msg2 = cluster.execute("restart_container", "api")
    assert "api-1" in msg2
    assert core.deleted[-1][:2] == ("api-1", "sentinel-demo")


def test_execute_rollback_patches_previous_revision_and_ignores_other_owners():
    dep_api = _dep(
        "api",
        uid="uid-api",
        image="api:v2",
        annotations={k8s.REVISION_ANNOTATION: "3"},
    )
    rs_other = _rs("other-rs", owner_uid="uid-other", revision=2, image="evil:v9")
    rs_rev1 = _rs("api-rs-1", owner_uid="uid-api", revision=1, image="api:v0")
    rs_rev2 = _rs("api-rs-2", owner_uid="uid-api", revision=2, image="api:v1")
    rs_rev3 = _rs("api-rs-3", owner_uid="uid-api", revision=3, image="api:v2")

    apps = _FakeApps([dep_api], replica_sets=[rs_other, rs_rev1, rs_rev3, rs_rev2])
    cluster = k8s.Cluster(_FakeCore({}), apps, namespace="sentinel-demo")

    msg = cluster.execute("rollback_deployment", "api")
    assert "revision 2" in msg
    assert "api:v1" in msg
    assert apps.patched == [
        (
            "api",
            "sentinel-demo",
            {"metadata": {"resourceVersion": "42", "uid": "uid-api"},
             "spec": {"template": {"spec": {"containers": [{"name": "api", "image": "api:v1"}]}}}},
        )
    ]


def test_execute_unknown_or_unmanaged_target_raises():
    cluster = k8s.Cluster(_FakeCore({}), _FakeApps([_dep("api")]))
    with pytest.raises(ValueError, match="not a managed Deployment"):
        cluster.execute("restart_container", "unmanaged")
    with pytest.raises(ValueError, match="not supported"):
        cluster.execute("delete_database", "api")


def test_pod_selection_requires_controller_chain_and_skips_terminating(monkeypatch):
    dep = _dep("api", match_labels={"component": "web"})
    active = _pod("web.1", owner="rs-api")
    foreign = _pod("foreign", owner="rs-elsewhere", ready=False)
    secondary = _pod("secondary", owner="rs-api", ready=False)
    secondary.metadata.owner_references[0].controller = False
    terminating = _pod("departing", owner="rs-api", ready=False)
    terminating.metadata.deletion_timestamp = object()
    core = _FakeCore({"component=web": [foreign, secondary, terminating, active]})
    apps = _FakeApps([dep])
    cluster = k8s.Cluster(core, apps, prom_url="http://prom")
    queries = {
        k8s._Q_P95_SVC % "web[.]1": {"": 0.1},
        k8s._Q_RPS_POD: {"web.1": 2.0, "foreign": 100.0},
        k8s._Q_ERR_POD: {"foreign": 100.0},
    }
    monkeypatch.setattr(k8s, "_query", lambda url, expr, label: queries.get(expr, {}))
    sample, = cluster.sample()
    assert [p["name"] for p in sample["pods"]] == ["web.1"]
    assert (sample["rps"], sample["error_rate"], sample["p95"]) == (2, 0, 0.1)
    cluster.execute("restart_container", "api")
    assert core.deleted[0][0] == active.metadata.name

    apps.replica_sets[0].metadata.owner_references[0].controller = False
    with pytest.raises(ValueError, match="no pods"):
        cluster.execute("restart_container", "api")
    assert len(core.deleted) == 1


def test_restart_rechecks_managed_deployment_before_delete(monkeypatch):
    dep = _dep("api")
    core = _FakeCore({"app=api": [_pod("api-1")]})
    cluster = k8s.Cluster(core, _FakeApps([dep]))
    list_pods = core.list_namespaced_pod

    def opt_out(*args, **kwargs):
        dep.metadata.labels.clear()
        return list_pods(*args, **kwargs)

    monkeypatch.setattr(core, "list_namespaced_pod", opt_out)
    with pytest.raises(ValueError, match="not a managed Deployment"):
        cluster.execute("restart_container", "api")
    assert core.deleted == []


def test_missing_scrape_or_error_query_cannot_verify_http_service(monkeypatch):
    from sentinel import verifier

    core = _FakeCore({"app=api": [_pod("api-1")]})
    cluster = k8s.Cluster(core, _FakeApps([_dep("api")]), prom_url="http://prom")
    for data in ({}, {k8s._Q_RPS_POD: {"api-1": 2.0}, k8s._Q_ERR_POD: None}):
        monkeypatch.setattr(k8s, "_query", lambda url, expr, label: data.get(expr, {}))
        sample, = cluster.sample()
        assert sample["http"] and sample["error_rate"] is None
        assert sample["pods"][0]["error_rate"] is None
        assert not verifier._sample_passes(sample, None)

    # Complete request counters cannot certify that an unsampled replica's CPU burn stopped.
    data = {k8s._Q_RPS_POD: {"api-1": 2.0}}
    sample, = cluster.sample()
    assert sample["error_rate"] == 0 and not verifier._sample_passes(sample, None)
    data[k8s._Q_CPU_POD] = {"api-1": 1.0}
    sample, = cluster.sample()
    assert verifier._sample_passes(sample, None)


def test_event_poll_retries_without_losing_restarts(monkeypatch):
    api = _pod("api-1")
    core = _FakeCore({"app=api": [api]})
    cluster = k8s.Cluster(core, _FakeApps([_dep("api"), _dep("db")]))
    assert cluster.events(100) == []
    api.status.container_statuses[0].restart_count = 1
    list_pods = core.list_namespaced_pod

    def fail_on_second(namespace, label_selector, **kwargs):
        if label_selector == "app=db":
            raise OSError()
        return list_pods(namespace, label_selector, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(core, "list_namespaced_pod", fail_on_second)
        with pytest.raises(OSError):
            cluster.events(100)

    new = _pod("api-2", restarts=1, terminated_reason="OOMKilled")
    new.status.container_statuses[0].last_state.terminated.finished_at = datetime.fromtimestamp(105, timezone.utc)
    core.pods_by_selector["app=api"].append(new)
    assert [e["type"] for e in cluster.events(100)] == ["die", "oom"]
    assert cluster.events(100) == []
    core.pods_by_selector.clear()
    assert cluster.events(110) == [] and not cluster._restarts


def test_incluster_config_failure_does_not_switch_context(monkeypatch):
    config = Mock()
    config.load_incluster_config.side_effect = RuntimeError()
    monkeypatch.setitem(sys.modules, "kubernetes", SimpleNamespace(config=config, client=Mock()))
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "cluster")
    with pytest.raises(RuntimeError):
        k8s.Cluster.from_env()
    config.load_kube_config.assert_not_called()


def test_named_container_selected_for_logs_and_image_history(monkeypatch):
    dep = _dep("api")
    pod = _pod("api-1")
    sidecar = SimpleNamespace(name="proxy", image="proxy:v1")
    dep.spec.template.spec.containers.insert(0, sidecar)
    pod.spec.containers.insert(0, sidecar)
    core = _FakeCore({"app=api": [pod]})
    log = Mock(return_value="work")
    monkeypatch.setattr(core, "read_namespaced_pod_log", log)
    cluster = k8s.Cluster(core, _FakeApps([dep]))
    assert cluster.logs("api", 0) == []
    assert cluster.logs("api", 2) == ["[api-1] work"]
    assert log.call_args.kwargs["container"] == "api"
    assert cluster.image_tags() == {"api": "api:v1"}
    assert cluster.sample()[0]["pods"][0]["image"] == "api:v1"


def test_manifest_permissions_storage_and_probes():
    base = Path(__file__).resolve().parents[2] / "k8s"
    def resources(name):
        return {r["kind"]: r for r in yaml.safe_load_all((base / name).read_text())}

    sentinel = resources("sentinel.yaml")
    assert sentinel["Deployment"]["spec"]["strategy"]["type"] == "Recreate"
    assert sentinel["Role"]["metadata"]["namespace"] == "sentinel-demo"
    rules = sentinel["Role"]["rules"]
    assert [(r["resources"], r.get("resourceNames")) for r in rules if "patch" in r["verbs"]] == [
        (["deployments"], ["api"])
    ]
    assert {(r["resources"][0], v) for r in rules for v in r["verbs"]} == {
        ("pods", "list"), ("pods", "delete"), ("pods/log", "get"),
        ("deployments", "list"), ("deployments", "patch"), ("replicasets", "list")
    }
    assert sentinel["ClusterRole"]["metadata"]["name"] == "sentinel-node-reader"
    assert sentinel["ClusterRole"]["rules"] == [
        {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list"]}
    ]
    assert sentinel["ClusterRoleBinding"]["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "sentinel-node-reader",
    }
    assert sentinel["ClusterRoleBinding"]["subjects"] == [
        {"kind": "ServiceAccount", "name": "sentinel", "namespace": "sentinel-demo"}
    ]
    prom = resources("prometheus.yaml")
    assert prom["Role"]["rules"][0]["verbs"] == ["list", "watch"]
    pg = resources("postgres.yaml")
    pg_spec = pg["Deployment"]["spec"]["template"]["spec"]
    claim = pg["PersistentVolumeClaim"]["metadata"]["name"]
    assert pg_spec["volumes"][0]["persistentVolumeClaim"]["claimName"] == claim
    assert pg_spec["containers"][0]["volumeMounts"][0]["name"] == pg_spec["volumes"][0]["name"]
    api = resources("api.yaml")["Deployment"]["spec"]["template"]["spec"]
    assert api["containers"][0]["readinessProbe"]["httpGet"]["path"] == "/health"
    assert api["containers"][0]["livenessProbe"]["tcpSocket"]["port"] == 8000
    assert not api["automountServiceAccountToken"] and not pg_spec["automountServiceAccountToken"]


def test_k8s_monitor_recovers_without_stale_samples_or_lost_event_window():
    from sentinel import db
    from sentinel.app import SentinelEngine

    conn = db.connect(":memory:")
    sampler = Mock(side_effect=[[{"service": "api"}], OSError(), []])
    events = Mock(side_effect=[OSError(), [{"service": "api", "type": "die", "pod": "api-1", "ts": 101}], []])
    engine = SentinelEngine(conn, sample_fn=sampler, events_fn=events, poll_interval_s=5,
                            deps_fn=Mock(side_effect=[{"api": []}, {"api": []}, {}, {}]))
    engine._resume_incident = Mock()
    try:
        engine.suppress_events("api")
        engine.step(now=100)
        assert "api" in engine.latest_samples
        engine.step(now=105)
        assert engine.latest_samples == {} and engine.deps == {}
        assert engine._recent_events["api"][0]["type"] == "die"
        assert events.call_args_list[0] == events.call_args_list[1]
        engine.step(now=110)
        assert events.call_args.args == (105,)
    finally:
        engine.stop()
        conn.close()


def test_interrupted_approved_k8s_action_does_not_run_twice():
    from sentinel import db
    from sentinel.app import SentinelEngine

    conn = db.connect(":memory:")
    execute = Mock()
    engine = SentinelEngine(conn, execute_fn=execute, replay_approved=False, spawn_workers=False)
    try:
        iid = db.insert(conn, "incidents", state="REMEDIATING", severity="critical", service="api", opened_at=1)
        aid = db.insert(conn, "actions", incident_id=iid, type="rollback_deployment", target="api",
                        risk="high", status="APPROVED", ts=2)
        incident, = db.query(conn, "SELECT * FROM incidents WHERE id=?", (iid,))
        engine._resume_incident(incident, 3)
        assert db.query(conn, "SELECT status FROM actions WHERE id=?", (aid,))[0]["status"] == "APPROVED"
        engine.resume_unfinished_incidents(now=4)
        assert db.query(conn, "SELECT state FROM incidents WHERE id=?", (iid,))[0]["state"] == "ESCALATED"
        assert db.query(conn, "SELECT outcome FROM audit")[0]["outcome"] == "escalated"
        execute.assert_not_called()
    finally:
        engine.stop()
        conn.close()


def test_pod_log_prefix_preserves_traceback_evidence():
    from sentinel.app import _select_log_snippets

    logs = ["[api-1] Traceback (most recent call last):", '[api-1]   File "main.py", line 4, in work',
            "[api-1] RuntimeError: failed"]
    snippet, = _select_log_snippets(logs, 1)
    assert snippet.splitlines() == [logs[0], '  File "main.py", line 4, in work', "RuntimeError: failed"]


def test_query_parses_unlabelled_service_histogram_and_fails_soft_on_bad_vector(monkeypatch):
    response = Mock()
    monkeypatch.setattr(k8s.httpx, "get", lambda *args, **kwargs: response)
    item = {"metric": {}, "value": [1, "0.25"]}
    response.json.return_value = {"status": "success", "data": {"resultType": "vector", "result": [item]}}
    assert k8s._query("http://prom", "query", "") == {"": 0.25}
    assert k8s._query("http://prom", "query", "pod") == {}
    item["value"] = []
    assert k8s._query("http://prom", "query", "") is None


def test_rollback_rejects_database_and_container_layout_changes():
    dep = _dep("api", annotations={k8s.REVISION_ANNOTATION: "2"})
    previous = _rs("rs", owner_uid="uid-api", revision=1, image="old:v1", container_name="removed")
    apps = _FakeApps([dep, _dep("postgres")], [previous])
    cluster = k8s.Cluster(_FakeCore({}), apps)
    with pytest.raises(ValueError, match="only supports target 'api'"):
        cluster.execute("rollback_deployment", "postgres")
    with pytest.raises(ValueError, match="different container sets"):
        cluster.execute("rollback_deployment", "api")
    assert apps.patched == []


def test_pod_evidence_includes_hot_replica_and_zero_pod_outage():
    from sentinel import db
    from sentinel.app import SentinelEngine

    conn = db.connect(":memory:")
    engine = SentinelEngine(conn, logs_fn=lambda *args: [])
    try:
        pods = [{"name": f"api-{i}", "ready": True, "cpu": 1} for i in range(7)]
        pods[-1]["cpu"] = 99
        engine.latest_samples["api"] = {"pods": pods, "replicas": "7/7"}
        engine._recent_events["api"].append({"pod": "api-6", "type": "oom", "ts": 10})
        iid = db.insert(conn, "incidents", state="OPEN", severity="critical", service="api", opened_at=10)
        pack = engine._build_evidence_pack(iid, "api", 11)
        assert any(e["kind"] == "pods" and "api-6" in e["content"] for e in pack)
        assert any(e["kind"] == "k8s_event" and "api-6 oom" in e["content"] for e in pack)
        engine.latest_samples["api"] = {"pods": [], "replicas": "0/7"}
        pack = engine._build_evidence_pack(iid, "api", 12, refresh=True)
        assert any(e["kind"] == "pods" and "0/7): none" in e["content"] for e in pack)
    finally:
        engine.stop()
        conn.close()


def test_restart_preserves_legacy_postgres_data():
    dep = _dep("postgres")
    pod = _pod("postgres-1", container_name="postgres")
    container = pod.spec.containers[0]
    container.env = []
    container.volume_mounts = []
    pod.spec.volumes = []
    core = _FakeCore({"app=postgres": [pod]})
    cluster = k8s.Cluster(core, _FakeApps([dep]))
    with pytest.raises(ValueError, match="discard PostgreSQL data"):
        cluster.execute("restart_container", "postgres")
    assert core.deleted == []
    container.volume_mounts = [SimpleNamespace(name="data", mount_path="/var/lib/postgresql/data")]
    pod.spec.volumes = [SimpleNamespace(name="data", persistent_volume_claim=object())]
    cluster.execute("restart_container", "postgres")
    assert core.deleted[0][0] == "postgres-1"


def test_events_unhealthy_emitted_once_after_15s_and_rearmed_on_recovery(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(k8s.time, "time", lambda: clock[0])
    pod = _pod("api-1", ready=True)
    cluster = k8s.Cluster(_FakeCore({"app=api": [pod]}), _FakeApps([_dep("api")]))

    assert cluster.events(0.0) == []

    pod.status.conditions = [
        SimpleNamespace(type="Ready", status="False", last_transition_time=datetime.fromtimestamp(105, timezone.utc))
    ]
    clock[0] = 119.0
    assert cluster.events(0.0) == []

    clock[0] = 120.0
    assert cluster.events(0.0) == [
        {"service": "api", "type": "unhealthy", "ts": 120.0, "pod": "api-1", "reason": "NotReady"}
    ]

    clock[0] = 130.0
    assert cluster.events(0.0) == []

    # Recovery resets episode state and re-arms emission.
    pod.status.conditions = [SimpleNamespace(type="Ready", status="True")]
    clock[0] = 135.0
    assert cluster.events(0.0) == []

    # Without last_transition_time, falls back to first observation time.
    pod.status.conditions = [SimpleNamespace(type="Ready", status="False")]
    clock[0] = 140.0
    assert cluster.events(0.0) == []
    clock[0] = 154.0
    assert cluster.events(0.0) == []
    clock[0] = 155.0
    assert cluster.events(0.0) == [
        {"service": "api", "type": "unhealthy", "ts": 155.0, "pod": "api-1", "reason": "NotReady"}
    ]


def test_events_unhealthy_skips_young_never_ready_and_terminating_pods(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(k8s.time, "time", lambda: clock[0])
    young = _pod("api-young", ready=False)
    young.metadata.creation_timestamp = datetime.fromtimestamp(90, timezone.utc)
    term = _pod("api-term", ready=False)
    term.metadata.creation_timestamp = datetime.fromtimestamp(0, timezone.utc)
    term.metadata.deletion_timestamp = datetime.fromtimestamp(95, timezone.utc)
    old = _pod("api-old", ready=False)
    old.metadata.creation_timestamp = datetime.fromtimestamp(20, timezone.utc)

    core = _FakeCore({"app=api": [young, term, old]})
    cluster = k8s.Cluster(core, _FakeApps([_dep("api")]))

    assert cluster.events(0.0) == []
    clock[0] = 120.0
    evs = cluster.events(0.0)
    assert [e["pod"] for e in evs] == ["api-old"]
    assert term.metadata.uid not in cluster._pod_health


def test_execute_restart_prefers_recently_restarted_over_hotter_sibling(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(k8s.time, "time", lambda: clock[0])
    p_hot = _pod("api-hot", ready=True)
    p_stale = _pod("api-stale", ready=True, restarts=1, terminated_reason="Error")
    p_stale.status.container_statuses[0].last_state.terminated.finished_at = datetime.fromtimestamp(600, timezone.utc)
    p_crashed = _pod("api-crashed", ready=True, restarts=1, terminated_reason="OOMKilled")
    p_crashed.status.container_statuses[0].last_state.terminated.finished_at = datetime.fromtimestamp(900, timezone.utc)

    core = _FakeCore({"app=api": [p_hot, p_stale, p_crashed]})
    monkeypatch.setattr(
        k8s,
        "_query",
        lambda url, expr, label: {"api-hot": 95.0, "api-stale": 50.0, "api-crashed": 10.0}
        if expr == k8s._Q_CPU_POD else {},
    )
    cluster = k8s.Cluster(core, _FakeApps([_dep("api", replicas=3, ready_replicas=3)]), prom_url="http://prom")
    cluster.sample()

    msg = cluster.execute("restart_container", "api")
    assert "api-crashed" in msg
    assert [d[0] for d in core.deleted] == ["api-crashed"]


def test_execute_restart_multi_not_ready_deletes_all_not_ready_and_no_ready_pod():
    dep = _dep("api", replicas=4, ready_replicas=1)
    r1 = _pod("api-1", ready=True)
    nr1 = _pod("api-2", ready=False)
    nr2 = _pod("api-3", ready=False)
    term = _pod("api-4", ready=False)
    term.metadata.deletion_timestamp = datetime.fromtimestamp(100, timezone.utc)
    foreign = _pod("foreign-1", owner="rs-other", ready=False)

    core = _FakeCore({"app=api": [r1, nr1, nr2, term, foreign]})
    cluster = k8s.Cluster(core, _FakeApps([dep]), namespace="sentinel-demo")

    msg = cluster.execute("restart_container", "api")
    assert [d[0] for d in core.deleted] == ["api-2", "api-3"]
    assert all(d[2] == {"preconditions": {"uid": f"pod-{d[0]}", "resourceVersion": "7"}} for d in core.deleted)
    assert "api-2" in msg and "api-3" in msg and "api-1" not in msg


def test_sample_node_readiness_and_nodes_not_ready():
    dep = _dep("api", replicas=3, ready_replicas=1)
    core = _FakeCore(
        {
            "app=api": [
                _pod("api-1", node="worker-1", ready=True),
                _pod("api-2", node="worker-2", ready=False),
                _pod("api-3", node="worker-2", ready=False),
            ]
        },
        nodes=[_node("worker-1", ready=True), _node("worker-2", ready=False)],
    )
    cluster = k8s.Cluster(core, _FakeApps([dep]))
    sample, = cluster.sample()
    by_name = {p["name"]: p for p in sample["pods"]}
    assert by_name["api-1"]["node_ready"] is True
    assert by_name["api-2"]["node_ready"] is False
    assert by_name["api-3"]["node_ready"] is False
    assert sample["nodes_not_ready"] == ["worker-2"]


def test_sample_list_node_403_fail_soft_and_rate_limited_warning(monkeypatch, caplog):
    clock = [100.0]
    monkeypatch.setattr(k8s.time, "monotonic", lambda: clock[0])
    core = _FakeCore({"app=api": [_pod("api-1", node="worker-1", ready=True)]})

    def deny_list_node(*, _request_timeout):
        raise RuntimeError("403 Forbidden: secret-bearer-token")

    monkeypatch.setattr(core, "list_node", deny_list_node)
    cluster = k8s.Cluster(core, _FakeApps([_dep("api", replicas=1, ready_replicas=1)]))

    with caplog.at_level(logging.WARNING, logger="sentinel.k8s"):
        s1, = cluster.sample()
        clock[0] = 130.0
        s2, = cluster.sample()
        clock[0] = 160.0
        s3, = cluster.sample()

    for s in (s1, s2, s3):
        assert s["pods"][0]["node_ready"] is None
        assert s["nodes_not_ready"] == []

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("RuntimeError" in r.getMessage() for r in warnings)
    assert all("secret-bearer-token" not in r.getMessage() for r in warnings)


def test_recently_restarted_ignores_node_restart_but_flags_crash():
    now = 1000.0
    node_restart = _pod("api-node", restarts=2, terminated_reason="Unknown")
    crash = _pod("api-crash", restarts=1, terminated_reason="Error")
    for p in (node_restart, crash):
        p.status.container_statuses[0].last_state.terminated.finished_at = datetime.fromtimestamp(950, timezone.utc)
    assert k8s._recently_restarted(node_restart, now) is False
    assert k8s._recently_restarted(crash, now) is True
