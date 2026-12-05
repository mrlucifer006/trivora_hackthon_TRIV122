"""Unit tests for sentinel.monitor."""

import pytest

from sentinel import monitor


class _FakeContainer:
    def __init__(self, name, labels, status="running", health="healthy", stats=None, log_text=""):
        self.name = name
        self.labels = labels
        self.status = status
        self.attrs = {"State": {"Status": status, "Health": {"Status": health}}, "Config": {"Labels": labels}}
        self._stats = stats or {
            "cpu_stats": {"cpu_usage": {"total_usage": 200, "percpu_usage": [100, 100]}, "system_cpu_usage": 2000, "online_cpus": 2},
            "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 1000},
            "memory_stats": {"usage": 100 * 1024 * 1024, "stats": {"cache": 20 * 1024 * 1024}},
        }
        self._log_text = log_text

    def stats(self, stream=False):
        return self._stats

    def logs(self, tail=100):
        return self._log_text.encode("utf-8")


class _FakeContainersAPI:
    def __init__(self, containers):
        self._containers = containers
        self.last_filters = None

    def list(self, all=True, filters=None):
        self.last_filters = filters
        return self._containers


class _FakeDockerClient:
    def __init__(self, containers, raw_events=()):
        self.containers = _FakeContainersAPI(containers)
        self._raw_events = list(raw_events)

    def events(self, since=0, until=None, decode=True):
        return iter(self._raw_events)


def test_scope_filters_compose_project_and_managed_label():
    """Only containers in Compose project 'sentinel' with sentinel.managed=true are collected."""
    sentinel_api = _FakeContainer(
        "sentinel-api-1",
        {
            "sentinel.managed": "true",
            "com.docker.compose.project": "sentinel",
            "com.docker.compose.service": "api",
            "sentinel.depends_on": "postgres",
        },
        log_text="line1\nline2",
    )
    other_project_api = _FakeContainer(
        "other-api-1",
        {
            "sentinel.managed": "true",
            "com.docker.compose.project": "other_project",
            "com.docker.compose.service": "api",
        },
    )
    unmanaged = _FakeContainer(
        "sentinel-prometheus-1",
        {
            "com.docker.compose.project": "sentinel",
            "com.docker.compose.service": "prometheus",
        },
    )
    client = _FakeDockerClient([other_project_api, sentinel_api, unmanaged])

    samples = monitor.sample("", client)
    assert len(samples) == 1
    assert samples[0]["service"] == "api"
    assert samples[0]["cpu"] == pytest.approx(20.0)
    assert samples[0]["mem"] == pytest.approx(80.0)
    assert client.containers.last_filters == {
        "label": ["sentinel.managed=true", "com.docker.compose.project=sentinel"]
    }
    assert monitor.dependencies(client) == {"api": ["postgres"]}
    assert monitor.logs(client, "api") == ["line1", "line2"]


def test_events_scoped_by_project_and_managed_label():
    """Docker events ignore other Compose projects and unmanaged containers."""
    raw_events = [
        {
            "Type": "container",
            "Action": "die",
            "time": 100.0,
            "Actor": {
                "Attributes": {
                    "sentinel.managed": "true",
                    "com.docker.compose.project": "other",
                    "com.docker.compose.service": "api",
                }
            },
        },
        {
            "Type": "container",
            "Action": "health_status: unhealthy",
            "time": 101.0,
            "Actor": {
                "Attributes": {
                    "sentinel.managed": "true",
                    "com.docker.compose.project": "sentinel",
                    "com.docker.compose.service": "api",
                }
            },
        },
    ]
    client = _FakeDockerClient([], raw_events=raw_events)
    evs = monitor.events(client, since=90.0)
    assert evs == [{"service": "api", "type": "unhealthy", "ts": 101.0}]


def test_missing_prometheus_data_returns_none_and_uses_10s_window(monkeypatch):
    """Prometheus failures, missing series, and NaN produce None (never 0) and queries use [10s]."""
    seen_queries = []

    class _FakeResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError("http error")

        def json(self):
            return self._payload

    def fake_get(url, params=None, timeout=3.0):
        q = params["query"]
        seen_queries.append(q)
        if "http_request_duration_seconds_bucket" in q:
            return _FakeResp({"status": "success", "data": {"result": [{"metric": {"job": "api"}, "value": [1, "NaN"]}]}})
        if "http_requests_total" in q:
            return _FakeResp({"status": "success", "data": {"result": [{"metric": {"job": "api"}, "value": [1, "10.0"]}]}})
        return _FakeResp({"status": "success", "data": {"result": []}})

    monkeypatch.setattr(monitor.httpx, "get", fake_get)

    api = _FakeContainer(
        "sentinel-api-1",
        {"sentinel.managed": "true", "com.docker.compose.project": "sentinel", "com.docker.compose.service": "api"},
    )
    pg = _FakeContainer(
        "sentinel-postgres-1",
        {"sentinel.managed": "true", "com.docker.compose.project": "sentinel", "com.docker.compose.service": "postgres"},
    )
    client = _FakeDockerClient([api, pg])

    rows = {r["service"]: r for r in monitor.sample("http://prom:9090", client)}
    assert all("[10s]" in q for q in seen_queries)
    assert rows["api"]["p95"] is None
    assert rows["api"]["rps"] == pytest.approx(10.0)
    assert rows["api"]["error_rate"] == pytest.approx(0.0)
    assert rows["postgres"]["p95"] is None
    assert rows["postgres"]["rps"] is None
    assert rows["postgres"]["error_rate"] is None
    assert rows["api"]["http"] is True and rows["postgres"]["http"] is False

    # Total Prometheus outage -> all Prometheus metrics are None
    def down_get(url, params=None, timeout=3.0):
        raise ConnectionError("prom down")

    monkeypatch.setattr(monitor.httpx, "get", down_get)
    down_rows = {r["service"]: r for r in monitor.sample("http://prom:9090", client)}
    assert down_rows["api"]["p95"] is None
    assert down_rows["api"]["rps"] is None
    assert down_rows["api"]["error_rate"] is None
    assert down_rows["api"]["http"] is None and down_rows["postgres"]["http"] is None
