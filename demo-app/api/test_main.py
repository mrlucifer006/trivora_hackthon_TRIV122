"""Unit tests for the demo FastAPI application."""

from fastapi.testclient import TestClient

import main as demo_main


def test_metrics_use_route_templates_and_fixed_unmatched_label(monkeypatch):
    """Unmatched 404 paths must share the fixed 'unmatched' label to bound cardinality."""
    monkeypatch.setattr(demo_main, "check_db", lambda: None)
    client = TestClient(demo_main.app)

    assert client.get("/health").status_code == 200
    assert client.get("/nonexistent-path-alpha").status_code == 404
    assert client.get("/nonexistent-path-beta").status_code == 404

    metrics_text = client.get("/metrics").text
    assert 'path="/health"' in metrics_text
    assert 'path="unmatched"' in metrics_text
    assert "/nonexistent-path-alpha" not in metrics_text
    assert "/nonexistent-path-beta" not in metrics_text


def test_fault_cpu_requires_configured_token(monkeypatch):
    """POST /fault/cpu rejects requests when token is unset or mismatched."""
    client = TestClient(demo_main.app)

    monkeypatch.delenv("SENTINEL_TOKEN", raising=False)
    assert client.post("/fault/cpu").status_code == 403
    assert client.post("/fault/cpu", headers={"X-Sentinel-Token": "changeme"}).status_code == 403

    monkeypatch.setenv("SENTINEL_TOKEN", "strong-secret")
    assert client.post("/fault/cpu", headers={"X-Sentinel-Token": "wrong"}).status_code == 403


def test_fault_page_and_error_fault(monkeypatch):
    """The fault page renders; /fault/errors needs the token and makes /work fail."""
    client = TestClient(demo_main.app)
    assert "F1: CPU burn" in client.get("/fault").text

    monkeypatch.setenv("SENTINEL_TOKEN", "strong-secret")
    monkeypatch.setattr(demo_main, "_error_fault_on", False)
    assert client.post("/fault/errors", headers={"X-Sentinel-Token": "wrong"}).status_code == 403
    assert demo_main._error_fault_on is False
    assert client.post("/fault/errors", headers={"X-Sentinel-Token": "strong-secret"}).status_code == 200

    monkeypatch.setattr(demo_main.random, "random", lambda: 0.0)
    assert client.get("/work").status_code == 500


def test_multi_node_and_db_faults_need_token_and_start_workers(monkeypatch):
    """/fault/multi turns on both code-node faults; /fault/db starts the postgres rollup workers once."""
    client = TestClient(demo_main.app)
    started = []

    class FakeThread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            started.append(self.target.__name__)

    monkeypatch.setattr(demo_main.threading, "Thread", FakeThread)
    monkeypatch.setattr(demo_main, "_cpu_fault_running", False)
    monkeypatch.setattr(demo_main, "_error_fault_on", False)
    monkeypatch.setattr(demo_main, "_db_fault_running", False)
    monkeypatch.setenv("SENTINEL_TOKEN", "strong-secret")
    ok = {"X-Sentinel-Token": "strong-secret"}

    assert client.post("/fault/multi", headers={"X-Sentinel-Token": "wrong"}).status_code == 403
    assert client.post("/fault/db").status_code == 403
    assert started == []

    assert client.post("/fault/multi", headers=ok).status_code == 200
    assert demo_main._error_fault_on is True and started == ["process_report_batch"]

    assert client.post("/fault/db", headers=ok).status_code == 200
    assert client.post("/fault/db", headers=ok).status_code == 200  # idempotent while running
    assert started == ["process_report_batch", "run_analytics_rollup", "run_analytics_rollup"]

    page = client.get("/fault").text
    assert "F3: Multi-node failure" in page and "F4: Database runaway query (needs approval)" in page
