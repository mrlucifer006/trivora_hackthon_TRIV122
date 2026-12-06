"""Unit and integration tests for Stage S4: FastAPI dashboard, loop, AST SVG, and endpoints."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
import threading
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from sentinel import adaption_client, db
from sentinel.app import SentinelEngine, create_app

DEMO_API_DIR = str(Path(__file__).resolve().parents[2] / "demo-app" / "api")


def _close_connection(conn: sqlite3.Connection, *engines: SentinelEngine | None) -> None:
    for engine in engines:
        if engine is not None:
            engine.stop()
    conn.close()


def _make_fake_llm(action: str = "restart_container", verdict: str = "agree"):
    """Return a fake two/three-turn Ollama callable citing E1."""
    calls: list[str] = []

    def llm(system: str, prompt: str, schema: dict, num_predict: int, timeout: float) -> str:
        calls.append(system)
        if "Critic" in system:
            return json.dumps(
                {
                    "verdict": verdict,
                    "objections": (
                        []
                        if verdict == "agree"
                        else [{"text": "Evidence points to image change", "evidence_ids": ["E1"]}]
                    ),
                    "suggested_action": action,
                }
            )
        return json.dumps(
            {
                "root_cause": f"Diagnosed issue requiring {action}",
                "confidence": 0.9,
                "claims": [{"text": "Observed anomaly in evidence", "evidence_ids": ["E1"]}],
                "recommended_action": action,
            }
        )

    return llm, calls


def _healthy_sample(service: str = "api", p95: float = 0.05, cpu: float = 10.0, err: float = 0.0):
    return {
        "service": service,
        "p95": p95,
        "error_rate": err,
        "rps": 10.0,
        "cpu": cpu,
        "mem": 120.0,
        "state": "running",
        "health": "healthy",
    }


def test_dashboard_renders_sections_thinking_conversation_and_autoescaping(monkeypatch):
    """Dashboard renders health, incidents, alerts, debate turns, thinking state, and escapes XSS."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            sample_fn=lambda: [_healthy_sample("api"), _healthy_sample("postgres", p95=None)],
            spawn_workers=False,
        )
        engine.latest_samples = {
            "api": _healthy_sample("api", p95=0.05, cpu=12.0, err=0.0),
            "postgres": _healthy_sample("postgres", p95=None, cpu=5.0, err=0.0),
        }

        # 1. Investigating incident with partial debate shows thinking state
        inc1 = db.insert(
            conn,
            "incidents",
            state="INVESTIGATING",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "evidence",
            incident_id=inc1,
            kind="log",
            content="WARNING CPU fault active node=burn_cpu <script>alert(1)</script>",
            ts=1001.0,
        )
        db.insert(
            conn,
            "debate",
            incident_id=inc1,
            turn=1,
            agent="Detective",
            content_json=json.dumps(
                {
                    "root_cause": "CPU burn <script>alert(2)</script>",
                    "confidence": 0.9,
                    "claims": [{"text": "burn_cpu active", "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            ts=1002.0,
        )

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            resp = client.get("/")
            assert resp.status_code == 200
            html = resp.text
            assert "Project Sentinel" in html
            assert "hx-get=\"/partials/dashboard" in html
            assert "every 2s" in html
            assert "HEALTHY" in html
            assert "postgres" in html
            assert 'id="agent-chat"' not in html

            html = client.get(f"/?incident_id={inc1}").text
            assert "Critic is thinking" in html
            assert "<script>alert(1)</script>" not in html
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
            assert "<script>alert(2)</script>" not in html
            assert "&lt;script&gt;alert(2)&lt;/script&gt;" in html

            # 2. Complete diagnosis + Critic object + Detective revision
            db.insert(
                conn,
                "debate",
                incident_id=inc1,
                turn=2,
                agent="Critic",
                content_json=json.dumps(
                    {
                        "verdict": "object",
                        "objections": [{"text": "Check error rate", "evidence_ids": ["E1"]}],
                        "suggested_action": "restart_container",
                    }
                ),
                ts=1003.0,
            )
            db.insert(
                conn,
                "debate",
                incident_id=inc1,
                turn=3,
                agent="Detective",
                content_json=json.dumps(
                    {
                        "root_cause": "CPU saturation in burn_cpu",
                        "confidence": 0.92,
                        "claims": [{"text": "burn_cpu logged", "evidence_ids": ["E1"]}],
                        "recommended_action": "restart_container",
                    }
                ),
                ts=1004.0,
            )
            db.insert(
                conn,
                "diagnosis",
                incident_id=inc1,
                root_cause="CPU saturation in burn_cpu <img src=x onerror=alert(3)>",
                confidence=0.92,
                consensus=1,
                claims_json=json.dumps([{"text": "burn_cpu logged", "evidence_ids": ["E1"]}]),
                citations_valid=1,
                recommended_action="restart_container",
            )
            db.update(conn, "incidents", inc1, state="RESOLVED", resolved_at=1030.0, mttr_s=30.0)

            part = client.get(f"/partials/dashboard?incident_id={inc1}")
            assert part.status_code == 200
            phtml = part.text
            assert "Detective (Revision)" in phtml
            assert phtml.count('class="chat-turn"') == 2
            assert phtml.count('class="chat-turn chat-turn-critic"') == 1
            assert "OBJECT" in phtml
            assert "CONSENSUS REACHED" in phtml
            assert "30.0s" in phtml
            assert "<img src=x onerror=alert(3)>" not in phtml
            assert "&lt;img src=x onerror=alert(3)&gt;" in phtml

            db.update(conn, "incidents", inc1, ai_available=0)
            assert "RULE FALLBACK USED" in client.get(f"/partials/dashboard?incident_id={inc1}").text
    finally:
        _close_connection(conn, engine)


def test_ast_svg_node_map_f1_f2_and_recovery(monkeypatch):
    """The AST map marks failed nodes and clears their fault details on recovery."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            spawn_workers=False,
        )
        engine.latest_samples = {
            "api": _healthy_sample("api"),
            "postgres": _healthy_sample("postgres", p95=None),
        }
        app = create_app(engine=engine, enable_loop=False)

        with TestClient(app) as client:
            # Healthy baseline: all nodes HEALTHY with docstrings
            res0 = client.get("/partials/dashboard")
            assert res0.status_code == 200
            assert "<svg" in res0.text
            assert "process_report_batch" in res0.text
            assert "run_work_query" in res0.text
            assert "FAILED" not in res0.text

            # F1: CPU worker marker maps to func:process_report_batch
            inc1 = db.insert(
                conn,
                "incidents",
                state="INVESTIGATING",
                severity="critical",
                service="api",
                opened_at=1000.0,
                ai_available=1,
            )
            db.insert(
                conn,
                "alerts",
                incident_id=inc1,
                service="api",
                metric="cpu",
                value=98.5,
                baseline=10.0,
                z=8.5,
                ts=1001.0,
            )
            ev1 = db.insert(
                conn,
                "evidence",
                incident_id=inc1,
                kind="log",
                content="WARNING demo_api report batch still processing node=process_report_batch acc=42",
                ts=1002.0,
            )
            res_f1 = client.get("/partials/dashboard")
            assert res_f1.status_code == 200
            assert "FAILED" in res_f1.text
            assert f"Evidence E{ev1}" in res_f1.text
            assert "cpu: 98.500 vs 10.000" in res_f1.text

            # Resolved clears the fault presentation.
            db.update(conn, "incidents", inc1, state="RESOLVED", resolved_at=1030.0, mttr_s=30.0)
            res_ok = client.get("/partials/dashboard")
            assert "FAILED" not in res_ok.text

            # F2: traceback maps to func:run_work_query
            inc2 = db.insert(
                conn,
                "incidents",
                state="AWAITING_APPROVAL",
                severity="critical",
                service="api",
                opened_at=2000.0,
                ai_available=1,
            )
            db.insert(
                conn,
                "alerts",
                incident_id=inc2,
                service="api",
                metric="error_rate",
                value=0.5,
                baseline=0.0,
                z=9.0,
                ts=2001.0,
            )
            ev2 = db.insert(
                conn,
                "evidence",
                incident_id=inc2,
                kind="log",
                content=(
                    "Traceback (most recent call last):\n"
                    '  File "/app/main.py", line 149, in work\n'
                    '  File "/app/main.py", line 78, in run_work_query\n'
                    "RuntimeError: Simulated v2 failure"
                ),
                ts=2002.0,
            )
            res_f2 = client.get("/partials/dashboard")
            assert "FAILED" in res_f2.text
            assert f"Evidence E{ev2}" in res_f2.text
            assert "error_rate: 0.500 vs 0.000" in res_f2.text

            # Escalated is terminal too (matches the services table).
            db.update(conn, "incidents", inc2, state="ESCALATED")
            assert "FAILED" not in client.get("/partials/dashboard").text
    finally:
        _close_connection(conn, engine)


def test_approve_reject_with_token_and_report_download(monkeypatch):
    """Approve/reject enforces SENTINEL_TOKEN, triggers verification, and downloads Markdown report."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "super-secret")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        fake_exec = MagicMock(return_value="rolled back api to v1")
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            execute_fn=fake_exec,
            sample_fn=lambda: [_healthy_sample("api", p95=0.05, err=0.0)],
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )

        now = time.time()
        inc_id = db.insert(
            conn,
            "incidents",
            state="AWAITING_APPROVAL",
            severity="critical",
            service="api",
            opened_at=now - 2.0,
            ai_available=1,
        )
        ev_id = db.insert(
            conn,
            "evidence",
            incident_id=inc_id,
            kind="image_history",
            content="api image tag history: api:v1 -> api:v2",
            ts=now - 1.0,
        )
        db.insert(
            conn,
            "diagnosis",
            incident_id=inc_id,
            root_cause="Bad v2 deployment causing 500 errors",
            confidence=0.95,
            consensus=1,
            claims_json=json.dumps([{"text": "Image changed to v2", "evidence_ids": [f"E{ev_id}"]}]),
            citations_valid=1,
            recommended_action="rollback_deployment",
        )
        act_id = db.insert(
            conn,
            "actions",
            incident_id=inc_id,
            type="rollback_deployment",
            target="api",
            risk="high",
            status="AWAITING_APPROVAL",
            ts=now,
            expires_at=now + 300.0,
        )

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            # Wrong token -> 403, no execution
            bad = client.post(
                f"/actions/{act_id}/decide",
                data={"approve": "true", "token": "wrong"},
            )
            assert bad.status_code == 403
            fake_exec.assert_not_called()

            # Valid token -> executes and verifies -> RESOLVED
            good = client.post(
                f"/actions/{act_id}/decide",
                data={"approve": "true", "token": "super-secret"},
                follow_redirects=False,
            )
            assert good.status_code == 303
            assert good.headers["location"] == f"/?incident_id={inc_id}"
            assert 'id="agent-chat"' in client.get(good.headers["location"]).text
            fake_exec.assert_called_once_with("rollback_deployment", "api")

            inc = db.query(conn, "SELECT state, mttr_s FROM incidents WHERE id = ?", (inc_id,))[0]
            assert inc["state"] == "RESOLVED"
            assert inc["mttr_s"] is not None

            # Markdown report download
            rep = client.get(f"/incidents/{inc_id}/report")
            assert rep.status_code == 200
            assert "text/markdown" in rep.headers["content-type"]
            assert f"incident-{inc_id}-report.md" in rep.headers["content-disposition"]
            body = rep.text
            assert f"# Incident #{inc_id} Report" in body
            assert "Bad v2 deployment causing 500 errors" in body
            assert f"[E{ev_id}]" in body
            assert "rollback_deployment" in body
            assert "PASSED" in body
            assert "MTTR" in body

            # Reject path on another incident
            inc2 = db.insert(
                conn,
                "incidents",
                state="AWAITING_APPROVAL",
                severity="critical",
                service="api",
                opened_at=now - 2.0,
                ai_available=1,
            )
            act2 = db.insert(
                conn,
                "actions",
                incident_id=inc2,
                type="rollback_deployment",
                target="api",
                risk="high",
                status="AWAITING_APPROVAL",
                ts=now,
                expires_at=now + 300.0,
            )
            rej = client.post(
                f"/actions/{act2}/decide",
                json={"approve": False, "token": "super-secret"},
            )
            assert rej.status_code == 200
            assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act2,))[0]["status"] == "REJECTED"
            assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc2,))[0]["state"] == "ESCALATED"
    finally:
        _close_connection(conn, engine)


def test_full_loop_f1_worker_thread_and_fallback_next_action(monkeypatch):
    """Full loop warms up baseline, diagnoses in worker thread, executes, verifies, and falls back on failure."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        current_samples = [_healthy_sample("api", p95=0.05, cpu=10.0), _healthy_sample("postgres", p95=None)]
        fake_exec = MagicMock(return_value="restarted api")
        llm, llm_calls = _make_fake_llm("restart_container", "agree")

        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            llm=llm,
            execute_fn=fake_exec,
            sample_fn=lambda: list(current_samples),
            logs_fn=lambda svc, tail=50: ["WARNING demo_api report batch still processing node=process_report_batch acc=99"],
            events_fn=lambda since: [],
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            verify_sleep=lambda _: None,
            spawn_workers=True,
        )

        # Warm-up window (0s..65s)
        for t in (1000.0, 1020.0, 1040.0, 1065.0):
            assert engine.step(now=t) == []
        assert engine.detector.baseline_p95("api") is not None

        # Inject CPU spike -> 3-of-4 breaches trigger incident
        current_samples[:] = [_healthy_sample("api", p95=0.05, cpu=95.0), _healthy_sample("postgres", p95=None)]
        engine.step(now=1070.0)
        engine.step(now=1075.0)
        # Recover sample so verifier passes once restart runs
        def exec_and_heal(action_type: str, target: str) -> str:
            current_samples[:] = [_healthy_sample("api", p95=0.05, cpu=10.0), _healthy_sample("postgres", p95=None)]
            return fake_exec(action_type, target)

        engine._custom_execute = exec_and_heal
        new_ids = engine.step(now=1080.0)
        assert len(new_ids) == 1
        inc_id = new_ids[0]

        engine.wait_workers(timeout=5.0)
        assert len(llm_calls) == 2
        fake_exec.assert_called_once_with("restart_container", "api")

        ev_kinds = {r["kind"] for r in db.query(conn, "SELECT kind FROM evidence WHERE incident_id = ?", (inc_id,))}
        assert {"metric", "metric_window", "image_history", "dependency_status", "log"}.issubset(ev_kinds)
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] == "RESOLVED"

        # Now test failed verification -> verifier.next_action -> rollback_deployment AWAITING_APPROVAL
        conn2 = db.connect(":memory:")
        engine2 = None
        try:
            bad_samples = [_healthy_sample("api", p95=0.05, cpu=10.0)]
            engine2 = SentinelEngine(
                conn2,
                api_source_dir=DEMO_API_DIR,
                llm=llm,
                execute_fn=lambda a, t: "restarted api",
                sample_fn=lambda: list(bad_samples),
                logs_fn=lambda svc, tail=50: ["ERROR 500 on /work"],
                events_fn=lambda since: [],
                deps_fn=lambda: {"api": []},
                verify_sleep=lambda _: None,
                spawn_workers=False,
            )
            for t in (2000.0, 2020.0, 2040.0, 2065.0):
                engine2.step(now=t)
            bad_samples[:] = [_healthy_sample("api", p95=0.80, cpu=95.0)]
            engine2.step(now=2070.0)
            engine2.step(now=2075.0)
            ids2 = engine2.step(now=2080.0)
            assert len(ids2) == 1
            inc2 = ids2[0]

            # restart_container ran and failed verification (p95=0.80, cpu=95). With no image change there is
            # nothing to roll back, so the incident escalates instead of asking a human to approve a no-op.
            actions = db.query(conn2, "SELECT type, status FROM actions WHERE incident_id = ? ORDER BY id ASC", (inc2,))
            assert [(a["type"], a["status"]) for a in actions] == [("restart_container", "FAILED")]
            assert db.query(conn2, "SELECT state FROM incidents WHERE id = ?", (inc2,))[0]["state"] == "ESCALATED"
        finally:
            _close_connection(conn2, engine2)
    finally:
        _close_connection(conn, engine)


def test_redeploy_die_waits_for_error_evidence_and_ignores_own_action_events(monkeypatch):
    """Redeploy die event waits ~20s before diagnosis unless error evidence arrives; own-action die is ignored."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        pending_events: list[dict] = []
        llm, llm_calls = _make_fake_llm("rollback_deployment", "agree")

        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            llm=llm,
            execute_fn=lambda a, t: f"done {a}",
            sample_fn=lambda: [_healthy_sample("api")],
            logs_fn=lambda svc, tail=50: ["RuntimeError: Simulated v2 failure"],
            events_fn=lambda since: list(pending_events),
            deps_fn=lambda: {"api": []},
            verify_sleep=lambda _: None,
            deploy_wait_s=20.0,
            spawn_workers=False,
        )

        # Redeploy emits `die` at t=1000.0 after image tag changed v1 -> v2
        engine._image_history["api"] = [(900.0, "api:v1"), (1000.0, "api:v2")]
        pending_events[:] = [{"service": "api", "type": "die", "ts": 1000.0}]
        new_ids = engine.step(now=1000.0)
        assert len(new_ids) == 1
        inc_id = new_ids[0]
        pending_events.clear()

        # Must NOT diagnose immediately or at t=1010 (<20s with only die event)
        assert llm_calls == []
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] == "OPEN"

        engine.step(now=1010.0)
        assert llm_calls == []
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] == "OPEN"

        # At t=1020.0 (>= 20s), diagnosis proceeds
        engine.step(now=1020.0)
        assert len(llm_calls) == 2
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] == "AWAITING_APPROVAL"

        # Own-action execution suppresses die event from our own restart/rollback
        engine._guarded_execute("restart_container", "api")

        pending_events[:] = [{"service": "api", "type": "die", "ts": time.time()}]
        own_new = engine.step(now=time.time() + 1.0)
        assert own_new == []
        assert len(db.query(conn, "SELECT id FROM incidents")) == 1
    finally:
        _close_connection(conn, engine)


def test_expire_each_tick_and_resume_unfinished_incidents_on_restart(monkeypatch):
    """step() expires overdue approvals and a restarted engine resumes unfinished incidents."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        # Pre-seed an expired AWAITING_APPROVAL incident + an unfinished VERIFYING incident
        inc_exp = db.insert(
            conn,
            "incidents",
            state="AWAITING_APPROVAL",
            severity="critical",
            service="api",
            opened_at=900.0,
            ai_available=1,
        )
        act_exp = db.insert(
            conn,
            "actions",
            incident_id=inc_exp,
            type="rollback_deployment",
            target="api",
            risk="high",
            status="AWAITING_APPROVAL",
            ts=905.0,
            expires_at=1205.0,
        )

        inc_ver = db.insert(
            conn,
            "incidents",
            state="VERIFYING",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
        )
        act_ver = db.insert(
            conn,
            "actions",
            incident_id=inc_ver,
            type="restart_container",
            target="api",
            risk="low",
            status="EXECUTED",
            approved_by="auto",
            result="restarted api",
            ts=1010.0,
            expires_at=None,
        )

        # Fresh engine simulates Sentinel restart
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            sample_fn=lambda: [_healthy_sample("api", p95=0.04, err=0.0)],
            events_fn=lambda since: [],
            deps_fn=lambda: {"api": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )

        engine.step(now=1210.0)

        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_exp,))[0]["status"] == "EXPIRED"
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_exp,))[0]["state"] == "ESCALATED"

        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_ver,))[0]["status"] == "VERIFIED"
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_ver,))[0]["state"] == "RESOLVED"
    finally:
        _close_connection(conn, engine)


def test_api_routes_and_dashboard_unpinned_polling_and_ast_links(monkeypatch):
    """The dashboard keeps live page and incident links while the incident APIs serve existing callers."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        fake_exec = MagicMock(return_value="rolled back api to v1")
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            execute_fn=fake_exec,
            sample_fn=lambda: [_healthy_sample("api", p95=0.05, err=0.0), _healthy_sample("postgres", p95=None)],
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )

        # Past resolved incident #1
        inc1 = db.insert(
            conn,
            "incidents",
            state="RESOLVED",
            severity="warning",
            service="api",
            opened_at=100.0,
            resolved_at=130.0,
            mttr_s=30.0,
            ai_available=1,
        )
        # Active incident #2 on postgres with fault evidence
        now = time.time()
        inc2 = db.insert(
            conn,
            "incidents",
            state="AWAITING_APPROVAL",
            severity="critical",
            service="postgres",
            opened_at=now - 2.0,
            ai_available=1,
        )
        log_id = db.insert(
            conn, "evidence", incident_id=inc2, kind="log",
            content="postgres captured log", ts=now - 1.0,
        )
        ev2 = db.insert(
            conn,
            "evidence",
            incident_id=inc2,
            kind="event",
            content="postgres event=unhealthy",
            ts=now - 1.0,
        )
        db.insert(conn, "timeline", incident_id=inc2, event="Approval requested", ts=now)
        act2 = db.insert(
            conn,
            "actions",
            incident_id=inc2,
            type="restart_container",
            target="postgres",
            risk="high",
            status="AWAITING_APPROVAL",
            ts=now,
            expires_at=now + 300.0,
        )

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            # Unpinned `/` must NOT pin hx-get to an incident_id
            home = client.get("/")
            assert home.status_code == 200
            assert 'hx-get="/partials/dashboard"' in home.text

            # The overview map deep-links into incident evidence.
            assert f'href="/?incident_id={inc2}#evidence-E{ev2}"' in home.text

            directory = client.get("/?page=incidents")
            assert 'hx-get="/partials/dashboard?page=incidents"' in directory.text
            assert 'id="incidents-list"' in directory.text
            assert 'id="agent-chat"' not in directory.text

            # Legacy incident URLs open and pin the conversation.
            pinned = client.get(f"/?incident_id={inc1}")
            assert pinned.status_code == 200
            assert f'hx-get="/partials/dashboard?incident_id={inc1}"' in pinned.text
            assert 'id="agent-chat"' in pinned.text
            assert 'id="astmap-section"' not in pinned.text
            assert "No messages recorded for this incident." in pinned.text

            # The Logs page keeps its selection across live refreshes.
            logs = client.get(f"/?page=logs&incident_id={inc2}")
            assert f'hx-get="/partials/dashboard?page=logs&amp;incident_id={inc2}"' in logs.text
            partial = client.get(f"/partials/dashboard?page=logs&incident_id={inc2}")
            assert f'<option value="{inc2}" selected>' in partial.text
            assert f'href="/?incident_id={inc2}#evidence-E{log_id}"' in partial.text
            assert "postgres captured log" in partial.text
            assert "postgres event=unhealthy" not in partial.text
            assert "Approval requested" in partial.text
            assert "No logs were captured" in client.get(f"/?page=logs&incident_id={inc1}").text

            # GET /api/incidents
            inc_list = client.get("/api/incidents")
            assert inc_list.status_code == 200
            items = inc_list.json()
            assert [it["id"] for it in items] == [inc2, inc1]
            assert items[0]["pending_action_id"] == act2

            # GET /api/incidents/{id}
            detail = client.get(f"/api/incidents/{inc2}")
            assert detail.status_code == 200
            djson = detail.json()
            assert djson["incident"]["id"] == inc2
            assert len(djson["actions"]) == 1
            assert client.get("/api/incidents/9999").status_code == 404

            # POST /api/actions/{id}/decide
            bad = client.post(f"/api/actions/{act2}/decide", json={"approve": True, "token": "bad"})
            assert bad.status_code == 403
            ok = client.post(f"/api/actions/{act2}/decide", json={"approve": True, "token": "tok"})
            assert ok.status_code == 200
            assert ok.json()["ok"] is True
            assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc2,))[0]["state"] == "RESOLVED"
    finally:
        _close_connection(conn, engine)


def test_f2_rediagnoses_when_new_error_evidence_arrives_before_execution(monkeypatch):
    """If die triggers an initial crash diagnosis before errors arrive, new error evidence triggers re-diagnosis."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        current_samples = [_healthy_sample("api", p95=0.05, err=0.0)]
        pending_events: list[dict] = []
        current_logs = ["INFO api v2 starting"]
        llm_calls: list[str] = []

        def fake_llm(system: str, prompt: str, schema: dict, num_predict: int, timeout: float) -> str:
            llm_calls.append(prompt)
            if "Critic" in system:
                return json.dumps(
                    {
                        "verdict": "object" if "error_rate=0.5" not in prompt else "agree",
                        "objections": [],
                        "suggested_action": "rollback_deployment" if "error_rate=0.5" in prompt else "restart_container",
                    }
                )
            if "error_rate=0.5" in prompt or "RuntimeError" in prompt:
                return json.dumps(
                    {
                        "root_cause": "Bad v2 deployment causing 500 errors",
                        "confidence": 0.95,
                        "claims": [{"text": "Observed error spike", "evidence_ids": ["E1"]}],
                        "recommended_action": "rollback_deployment",
                    }
                )
            # First diagnosis without error evidence: low confidence restart -> AWAITING_APPROVAL
            return json.dumps(
                {
                    "root_cause": "Container exited unexpectedly",
                    "confidence": 0.5,
                    "claims": [{"text": "Observed die event", "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            )

        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            llm=fake_llm,
            execute_fn=lambda a, t: f"done {a}",
            sample_fn=lambda: list(current_samples),
            logs_fn=lambda svc, tail=50: list(current_logs),
            events_fn=lambda since: list(pending_events),
            deps_fn=lambda: {"api": []},
            verify_sleep=lambda _: None,
            deploy_wait_s=20.0,
            spawn_workers=False,
        )

        # Warm-up
        for t in (1000.0, 1020.0, 1040.0, 1065.0):
            engine.step(now=t)

        # Redeploy die at t=1070.0 (image changed v1 -> v2)
        engine._image_history["api"] = [(1000.0, "api:v1"), (1070.0, "api:v2")]
        pending_events[:] = [{"service": "api", "type": "die", "ts": 1070.0}]
        ids = engine.step(now=1070.0)
        assert len(ids) == 1
        inc_id = ids[0]
        pending_events.clear()

        # After 20s wait with no errors yet, initial diagnosis proposes restart_container (AWAITING_APPROVAL)
        engine.step(now=1090.0)
        acts1 = db.query(conn, "SELECT type, status FROM actions WHERE incident_id = ?", (inc_id,))
        assert [(a["type"], a["status"]) for a in acts1] == [("restart_container", "AWAITING_APPROVAL")]

        # Now v2 starts serving 500s -> error_rate alert arrives before restart_container executed
        current_samples[:] = [_healthy_sample("api", p95=0.05, err=0.5)]
        current_logs[:] = ["RuntimeError: Simulated v2 failure"]
        engine.step(now=1095.0)

        acts2 = db.query(conn, "SELECT type, status FROM actions WHERE incident_id = ? ORDER BY id ASC", (inc_id,))
        assert [(a["type"], a["status"]) for a in acts2] == [
            ("restart_container", "REJECTED"),
            ("rollback_deployment", "AWAITING_APPROVAL"),
        ]
        diag_latest = db.query(
            conn, "SELECT recommended_action FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1", (inc_id,)
        )[0]
        assert diag_latest["recommended_action"] == "rollback_deployment"
    finally:
        _close_connection(conn, engine)


def test_restart_recovery_reconciles_approved_action_checks_autonomy_and_keeps_baseline(monkeypatch):
    """Restart recovery reconciles already-executed actions, enforces AUTONOMY=off, and keeps baseline_p95."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    # 1. CPU-only F1 persists baseline_p95 across Sentinel restart
    conn1 = db.connect(":memory:")
    eng1 = eng_restarted = None
    try:
        samples = [_healthy_sample("api", p95=0.05, cpu=10.0)]
        llm, _ = _make_fake_llm("restart_container", "agree")
        eng1 = SentinelEngine(
            conn1,
            api_source_dir=DEMO_API_DIR,
            llm=llm,
            execute_fn=lambda a, t: "restarted api",
            sample_fn=lambda: list(samples),
            logs_fn=lambda svc, tail=50: ["WARNING report batch still processing node=process_report_batch"],
            events_fn=lambda since: [],
            deps_fn=lambda: {"api": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )
        for t in (1000.0, 1020.0, 1040.0, 1065.0):
            eng1.step(now=t)

        # Open CPU-only incident (p95 stays 0.05) and pause before verification by simulating crash in VERIFYING
        samples[:] = [_healthy_sample("api", p95=0.05, cpu=95.0)]
        eng1.detector.observe(samples, [], now=1070.0)
        eng1.detector.observe(samples, [], now=1075.0)
        inc_ids = eng1.detector.observe(samples, [], now=1080.0)
        assert len(inc_ids) == 1
        eng1._persist_incident_baselines()
        inc_row = db.query(conn1, "SELECT baseline_p95 FROM incidents WHERE id = ?", (inc_ids[0],))[0]
        assert inc_row["baseline_p95"] == pytest.approx(0.05)

        # Simulate crash after EXECUTED; new engine recovers and fails verification if p95 is still high (0.20 > 1.3 * 0.05)
        db.insert(
            conn1,
            "actions",
            incident_id=inc_ids[0],
            type="restart_container",
            target="api",
            risk="low",
            status="EXECUTED",
            approved_by="auto",
            result="restarted api",
            ts=1085.0,
        )
        db.update(conn1, "incidents", inc_ids[0], state="VERIFYING")

        eng_restarted = SentinelEngine(
            conn1,
            api_source_dir=DEMO_API_DIR,
            sample_fn=lambda: [_healthy_sample("api", p95=0.20, cpu=10.0, err=0.0)],
            events_fn=lambda since: [],
            deps_fn=lambda: {"api": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )
        eng_restarted.step(now=1090.0)
        ver = db.query(conn1, "SELECT passed FROM verifications ORDER BY id DESC LIMIT 1")[0]
        assert ver["passed"] == 0
    finally:
        _close_connection(conn1, eng1, eng_restarted)

    # 2. APPROVED action reconciles against Docker state without re-executing, and respects AUTONOMY=off
    conn2 = db.connect(":memory:")
    eng_rec = eng_off = None
    try:
        fake_container = MagicMock()
        fake_container.name = "sentinel-api-1"
        fake_container.status = "running"
        fake_container.labels = {
            "sentinel.managed": "true",
            "com.docker.compose.project": "sentinel",
            "com.docker.compose.service": "api",
        }
        fake_container.attrs = {
            "Config": {"Image": "api:v1", "Labels": fake_container.labels},
            "State": {"Status": "running", "StartedAt": "2026-12-05T10:00:05.000000000Z"},
        }
        fake_docker = MagicMock()
        fake_docker.containers.list.return_value = [fake_container]

        inc_rb = db.insert(
            conn2,
            "incidents",
            state="REMEDIATING",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
            baseline_p95=0.05,
        )
        act_rb = db.insert(
            conn2,
            "actions",
            incident_id=inc_rb,
            type="rollback_deployment",
            target="api",
            risk="high",
            status="APPROVED",
            approved_by="operator",
            ts=1010.0,
        )

        replay_exec = MagicMock(return_value="should not replay")
        eng_rec = SentinelEngine(
            conn2,
            docker_client=fake_docker,
            api_source_dir=DEMO_API_DIR,
            execute_fn=replay_exec,
            sample_fn=lambda: [_healthy_sample("api", p95=0.05, err=0.0)],
            events_fn=lambda since: [],
            deps_fn=lambda: {"api": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )
        eng_rec.step(now=1020.0)
        replay_exec.assert_not_called()
        assert db.query(conn2, "SELECT status FROM actions WHERE id = ?", (act_rb,))[0]["status"] == "VERIFIED"
        assert db.query(conn2, "SELECT state FROM incidents WHERE id = ?", (inc_rb,))[0]["state"] == "RESOLVED"

        # Unexecuted APPROVED action with AUTONOMY=off must not replay on restart
        monkeypatch.setenv("AUTONOMY", "off")
        inc_off = db.insert(
            conn2,
            "incidents",
            state="REMEDIATING",
            severity="critical",
            service="api",
            opened_at=2000.0,
            ai_available=1,
        )
        act_off = db.insert(
            conn2,
            "actions",
            incident_id=inc_off,
            type="restart_container",
            target="api",
            risk="low",
            status="APPROVED",
            approved_by="auto",
            ts=2000000000.0,  # StartedAt is earlier, so not yet restarted
        )
        eng_off = SentinelEngine(
            conn2,
            docker_client=fake_docker,
            api_source_dir=DEMO_API_DIR,
            execute_fn=replay_exec,
            sample_fn=lambda: [_healthy_sample("api")],
            events_fn=lambda since: [],
            deps_fn=lambda: {"api": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )
        eng_off.step(now=2010.0)
        replay_exec.assert_not_called()
        assert db.query(conn2, "SELECT status FROM actions WHERE id = ?", (act_off,))[0]["status"] == "APPROVED"
    finally:
        _close_connection(conn2, eng_rec, eng_off)


def test_dashboard_ai_provider_panel_and_debate_turn_meta(monkeypatch):
    """Dashboard renders AI provider header panel, per-turn metadata, and never renders API key."""
    secret_key = "secret_adaption_key_never_render"
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("ADAPTION_API_KEY", secret_key)
    monkeypatch.setenv("ADAPTION_MODEL", "glm-5.3-flash")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            sample_fn=lambda: [_healthy_sample("api"), _healthy_sample("postgres", p95=None)],
            spawn_workers=False,
        )
        inc_id = db.insert(
            conn,
            "incidents",
            state="RESOLVED",
            severity="critical",
            service="api",
            opened_at=1000.0,
            resolved_at=1030.0,
            mttr_s=30.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "debate",
            incident_id=inc_id,
            turn=1,
            agent="Detective",
            content_json=json.dumps(
                {
                    "root_cause": "CPU saturation",
                    "confidence": 0.9,
                    "claims": [{"text": "High CPU", "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                    "meta": {
                        "provider": "adaption",
                        "model": "glm-5.3-flash",
                        "latency_s": 2.4,
                        "tokens": 812,
                    },
                }
            ),
            ts=1002.0,
        )
        db.insert(
            conn,
            "debate",
            incident_id=inc_id,
            turn=2,
            agent="Critic",
            content_json=json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "restart_container",
                    "meta": {
                        "provider": "adaption",
                        "model": "glm-5.3-flash",
                        "latency_s": 1.6,
                        "tokens": 388,
                    },
                }
            ),
            ts=1004.0,
        )

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            home = client.get("/?page=analytics")
            assert home.status_code == 200
            html = home.text
            assert html.count('id="ai-provider-panel"') == 1
            assert "AI provider" in html
            assert "Adaption" in html
            assert "glm-5.3-flash" in html
            assert "Calls: 2" in html
            assert "Tokens: 1200" in html
            assert 'hx-get="/partials/dashboard?page=analytics"' in html
            assert secret_key not in html

            partial = client.get("/partials/dashboard?page=analytics")
            assert partial.status_code == 200
            phtml = partial.text
            assert 'id="ai-provider-panel"' in phtml
            assert "Calls: 2" in phtml
            assert "Tokens: 1200" in phtml
            assert secret_key not in phtml

            conversation = client.get(f"/partials/dashboard?incident_id={inc_id}").text
            assert "via Adaption · glm-5.3-flash · 812 tokens · 2.4 s" in conversation
            assert "via Adaption · glm-5.3-flash · 388 tokens · 1.6 s" in conversation
            assert secret_key not in conversation
    finally:
        _close_connection(conn, engine)


def test_remember_outcome_called_in_background_on_resolved_and_escalated(monkeypatch):
    """app.py calls rca.remember_outcome in a background thread with a redacted summary on RESOLVED/ESCALATED."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    calls: list[tuple[str, int]] = []
    done_ev = threading.Event()
    main_ident = threading.get_ident()

    def fake_remember(summary: str) -> None:
        calls.append((summary, threading.get_ident()))
        if len(calls) >= 2:
            done_ev.set()

    monkeypatch.setattr("sentinel.app.rca.remember_outcome", fake_remember, raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        now = time.time()
        # 1. Incident that transitions to RESOLVED via decide -> verify
        inc_res = db.insert(
            conn,
            "incidents",
            state="AWAITING_APPROVAL",
            severity="critical",
            service="api",
            opened_at=now - 5.0,
            ai_available=1,
            baseline_p95=0.05,
        )
        db.insert(
            conn,
            "diagnosis",
            incident_id=inc_res,
            root_cause="Bad v2 deploy with token=secret12345",
            confidence=0.95,
            consensus=1,
            claims_json="[]",
            citations_valid=1,
            recommended_action="rollback_deployment",
        )
        act_res = db.insert(
            conn,
            "actions",
            incident_id=inc_res,
            type="rollback_deployment",
            target="api",
            risk="high",
            status="AWAITING_APPROVAL",
            ts=now - 1.0,
            expires_at=now + 300.0,
        )

        # 2. Incident that transitions to ESCALATED via rejection
        inc_esc = db.insert(
            conn,
            "incidents",
            state="AWAITING_APPROVAL",
            severity="critical",
            service="api",
            opened_at=now - 5.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "diagnosis",
            incident_id=inc_esc,
            root_cause="Postgres lock spike",
            confidence=0.7,
            consensus=1,
            claims_json="[]",
            citations_valid=1,
            recommended_action="restart_container",
        )
        act_esc = db.insert(
            conn,
            "actions",
            incident_id=inc_esc,
            type="restart_container",
            target="postgres",
            risk="high",
            status="AWAITING_APPROVAL",
            ts=now - 1.0,
            expires_at=now + 300.0,
        )

        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            execute_fn=lambda a, t: "done",
            sample_fn=lambda: [_healthy_sample("api", p95=0.05, err=0.0)],
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )

        ok1, _ = engine.decide_action(act_res, True, "tok")
        assert ok1 is True
        ok2, _ = engine.decide_action(act_esc, False, "tok")
        assert ok2 is True

        done_ev.wait(timeout=3.0)
        engine.wait_workers(timeout=3.0)

        assert len(calls) == 2
        for summary, tid in calls:
            assert tid != main_ident
            assert "secret12345" not in summary
            assert "MTTR=" in summary
            assert "root_cause=" in summary
            assert "action=" in summary
            assert "verification=" in summary
        joined = "\n".join(s for s, _ in calls)
        assert "RESOLVED" in joined
        assert "ESCALATED" in joined
    finally:
        _close_connection(conn, engine)


def test_dashboard_adaption_platform_kb_citations_and_ai_eval_svgs(monkeypatch, tmp_path):
    """Dashboard renders Adaption platform panel, KB citations, per-provider stats, AI evaluation SVGs, and escapes XSS."""
    secret_key = "adaption_secret_never_show_999"
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("ADAPTION_API_KEY", secret_key)
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    monkeypatch.setattr(
        adaption_client,
        "get_platform_status",
        lambda **kwargs: {
            "available": True,
            "error": None,
            "stack": {
                "available": True,
                "name": "stack/sentinel-sre <script>alert(10)</script>",
                "memory": True,
                "model": "glm-5.3-flash",
                "critic_model": "deepseek-v4-flash",
            },
            "kb": {
                "available": True,
                "dataset_id": "kb-1",
                "status": "succeeded",
                "rows": 24,
                "index_status": "succeeded",
            },
            "eval": {
                "available": True,
                "dataset_id": "eval-1",
                "status": "succeeded",
                "row_count": 300,
                "evaluation": {
                    "status": "succeeded",
                    "grade_before": "C",
                    "grade_after": "A",
                    "score_before": 6.1,
                    "score_after": 9.2,
                    "improvement_percent": 50.8,
                },
            },
        },
    )

    eval_path = tmp_path / "eval_adaption.json"
    eval_path.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-05 11:00:00 UTC",
                "dataset_id": "eval-1",
                "model": "glm-5.3-flash <img src=x onerror=alert(11)>",
                "sample_size": 30,
                "correct": 26,
                "total": 30,
                "overall_accuracy": 0.8667,
                "per_action": {
                    "restart_container": {"correct": 10, "total": 10, "accuracy": 1.0},
                    "rollback_deployment": {"correct": 9, "total": 10, "accuracy": 0.9},
                    "escalate_to_human": {"correct": 7, "total": 10, "accuracy": 0.7},
                },
                "confusion": {
                    "restart_container": {"restart_container": 10, "restart_container (<0.6)": 0, "rollback_deployment": 0, "error": 0},
                    "rollback_deployment": {"restart_container": 1, "restart_container (<0.6)": 0, "rollback_deployment": 9, "error": 0},
                    "escalate_to_human": {"restart_container": 3, "restart_container (<0.6)": 5, "rollback_deployment": 2, "error": 0},
                },
                "latencies_s": [0.7, 1.4, 2.3, 3.8, 6.2, 11.1],
                "latency_summary": {"mean_s": 4.25, "p50_s": 2.3, "p95_s": 11.1, "max_s": 11.1},
            }
        ),
        encoding="utf-8",
    )

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            sample_fn=lambda: [_healthy_sample("api"), _healthy_sample("postgres", p95=None)],
            spawn_workers=False,
            eval_adaption_path=eval_path,
        )
        inc_id = db.insert(
            conn,
            "incidents",
            state="RESOLVED",
            severity="critical",
            service="api",
            opened_at=1000.0,
            resolved_at=1030.0,
            mttr_s=30.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "debate",
            incident_id=inc_id,
            turn=1,
            agent="Detective",
            content_json=json.dumps(
                {
                    "root_cause": "CPU saturation",
                    "confidence": 0.92,
                    "claims": [{"text": "High CPU", "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                    "meta": {
                        "provider": "adaption-stack",
                        "model": "glm-5.3-flash",
                        "latency_s": 1.8,
                        "tokens": 640,
                        "memory": True,
                        "kb_citations": [
                            {
                                "filename": "runbook-cpu.md",
                                "snippet": "Restart api when CPU > 90% <script>alert(12)</script>",
                            }
                        ],
                    },
                }
            ),
            ts=1002.0,
        )
        db.insert(
            conn,
            "debate",
            incident_id=inc_id,
            turn=2,
            agent="Critic",
            content_json=json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "restart_container",
                    "meta": {
                        "provider": "adaption-chat",
                        "model": "deepseek-v4-flash",
                        "latency_s": 1.1,
                        "tokens": 260,
                    },
                }
            ),
            ts=1004.0,
        )

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            resp = client.get("/?page=analytics")
            assert resp.status_code == 200
            html = resp.text

            # Adaption platform panel
            assert "Adaption Platform" in html
            assert "stack/sentinel-sre" in html
            assert "memory on" in html
            assert "rows=24" in html
            assert "index=succeeded" in html
            assert "Adaption Stack" in html
            assert "Adaption Chat" in html
            assert "640" in html
            assert "260" in html

            # Runbook citations on Detective message
            conversation = client.get(f"/?incident_id={inc_id}").text
            assert "Runbook citations:" in conversation
            assert "runbook-cpu.md" in conversation
            assert "Restart api when CPU &gt; 90%" in conversation

            # AI evaluation section with SVGs, confusion table, quality score
            assert "AI Evaluation" in html
            assert "Dataset Quality:" in html
            assert "6.1" in html
            assert "9.2" in html
            assert "86.7% (26/30)" in html
            assert "Accuracy per Expected Action" in html
            assert "Latency Histogram" in html
            assert "Confusion Table" in html
            assert "<svg" in html
            assert "restart_container" in html
            assert "rollback_deployment" in html
            assert "escalate_to_human" in html

            # Escaping & key safety
            assert "<script>alert(10)</script>" not in html
            assert "&lt;script&gt;alert(10)&lt;/script&gt;" in html
            assert "<img src=x onerror=alert(11)>" not in html
            assert "&lt;img src=x onerror=alert(11)&gt;" in html
            assert "<script>alert(12)</script>" not in conversation
            assert "&lt;script&gt;alert(12)&lt;/script&gt;" in conversation
            assert secret_key not in html
            assert secret_key not in conversation
    finally:
        _close_connection(conn, engine)


def test_dashboard_and_report_redact_stored_and_sdk_secrets_and_logs_are_fixed(monkeypatch, caplog):
    """SDK status, stored diagnosis/debate/evidence, reports, and logs never leak secrets."""
    secret = "adaption_leaked_key_55555"
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.setenv("ADAPTION_API_KEY", secret)
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    monkeypatch.setattr(
        adaption_client,
        "get_platform_status",
        lambda **kwargs: {
            "available": True,
            "error": None,
            "stack": {
                "available": True,
                "name": f"stack/{secret}",
                "memory": True,
                "model": f"glm-{secret}",
                "critic_model": "deepseek-v4-flash",
            },
            "kb": {
                "available": True,
                "dataset_id": "kb-1",
                "status": f"succeeded {secret}",
                "rows": 10,
                "index_status": f"ready {secret}",
            },
            "eval": {
                "available": True,
                "dataset_id": "eval-1",
                "status": f"succeeded {secret}",
                "row_count": 300,
                "evaluation": {
                    "status": "succeeded",
                    "grade_before": f"C-{secret}",
                    "grade_after": "A",
                    "score_before": 6.0,
                    "score_after": 9.0,
                    "improvement_percent": 50.0,
                },
            },
        },
    )

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            sample_fn=lambda: [_healthy_sample("api")],
            spawn_workers=False,
        )
        inc_id = db.insert(
            conn,
            "incidents",
            state="RESOLVED",
            severity="critical",
            service="api",
            opened_at=1000.0,
            resolved_at=1010.0,
            mttr_s=10.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "evidence",
            incident_id=inc_id,
            kind="log",
            content=f"ERROR upstream auth {secret} token=inline-tok-999",
            ts=1001.0,
        )
        db.insert(
            conn,
            "diagnosis",
            incident_id=inc_id,
            root_cause=f"Echoed key {secret} token=inline-tok-999",
            confidence=0.9,
            consensus=1,
            claims_json=json.dumps([{"text": f"Saw {secret}", "evidence_ids": ["E1"]}]),
            citations_valid=1,
            recommended_action="restart_container",
        )
        db.insert(
            conn,
            "debate",
            incident_id=inc_id,
            turn=1,
            agent="Detective",
            content_json=json.dumps(
                {
                    "root_cause": f"Turn leak {secret}",
                    "confidence": 0.9,
                    "claims": [{"text": f"Claim leak {secret}", "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                    "meta": {
                        "provider": "adaption-stack",
                        "model": f"glm-{secret}",
                        "kb_citations": [{"filename": f"rb-{secret}", "snippet": f"snip {secret}"}],
                    },
                }
            ),
            ts=1002.0,
        )

        # Trigger remember_outcome failure and ensure logs only contain fixed message + exception type
        done_ev = threading.Event()

        def failing_remember(summary: str) -> None:
            done_ev.set()
            raise RuntimeError(f"SDK 401 with {secret}")

        monkeypatch.setattr("sentinel.app.rca.remember_outcome", failing_remember, raising=False)
        with caplog.at_level("WARNING", logger="sentinel.app"):
            engine._process_remember_incident(inc_id)
        assert done_ev.is_set()
        assert secret not in caplog.text
        assert "RuntimeError" in caplog.text

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            html = client.get(f"/?incident_id={inc_id}").text
            assert secret not in html
            assert "inline-tok-999" not in html
            assert "[REDACTED]" in html

            logs = client.get(f"/?page=logs&incident_id={inc_id}").text
            assert "ERROR upstream auth [REDACTED]" in logs
            assert secret not in logs
            assert "inline-tok-999" not in logs

            rep = client.get(f"/incidents/{inc_id}/report")
            assert rep.status_code == 200
            assert secret not in rep.text
            assert "inline-tok-999" not in rep.text
            assert "[REDACTED]" in rep.text
    finally:
        _close_connection(conn, engine)


def test_approval_path_only_enqueues_id_worker_builds_summary_and_shutdown_offloads(monkeypatch):
    """Approval handler enqueues incident_id only; worker builds summary + calls remember_outcome; shutdown uses to_thread."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    summary_threads: list[tuple[int, int]] = []
    remember_calls: list[tuple[str, int]] = []
    done_ev = threading.Event()
    main_ident = threading.get_ident()

    def fake_remember(summary: str) -> None:
        remember_calls.append((summary, threading.get_ident()))
        done_ev.set()

    monkeypatch.setattr("sentinel.app.rca.remember_outcome", fake_remember, raising=False)

    real_to_thread = asyncio.to_thread
    offloaded_funcs: list[object] = []

    async def spy_to_thread(func, *args, **kwargs):
        offloaded_funcs.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("sentinel.app.asyncio.to_thread", spy_to_thread)

    conn = db.connect(":memory:")
    engine = None
    try:
        now = time.time()
        inc_id = db.insert(
            conn,
            "incidents",
            state="AWAITING_APPROVAL",
            severity="critical",
            service="api",
            opened_at=now - 5.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "diagnosis",
            incident_id=inc_id,
            root_cause="High error rate on api:v2",
            confidence=0.9,
            consensus=1,
            claims_json="[]",
            citations_valid=1,
            recommended_action="rollback_deployment",
        )
        act_id = db.insert(
            conn,
            "actions",
            incident_id=inc_id,
            type="rollback_deployment",
            target="api",
            risk="high",
            status="AWAITING_APPROVAL",
            ts=now - 1.0,
            expires_at=now + 300.0,
        )

        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": []},
            spawn_workers=False,
        )
        orig_build_summary = engine._build_outcome_summary

        def tracked_build_summary(iid: int) -> str | None:
            summary_threads.append((iid, threading.get_ident()))
            return orig_build_summary(iid)

        engine._build_outcome_summary = tracked_build_summary  # type: ignore[method-assign]

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            resp = client.post(
                f"/api/actions/{act_id}/decide",
                json={"approve": False, "token": "tok"},
            )
            assert resp.status_code == 200
            assert done_ev.wait(timeout=3.0)
            engine.wait_workers(timeout=3.0)

        assert engine.stop in offloaded_funcs
        assert len(summary_threads) == 1
        assert summary_threads[0][0] == inc_id
        assert summary_threads[0][1] != main_ident
        assert len(remember_calls) == 1
        assert remember_calls[0][1] != main_ident
        assert "ESCALATED" in remember_calls[0][0]
    finally:
        _close_connection(conn, engine)


def test_stop_joins_in_flight_remember_worker(monkeypatch):
    conn = db.connect(":memory:")
    engine = None
    summary_started = threading.Event()
    release_summary = threading.Event()
    try:
        engine = SentinelEngine(conn, api_source_dir=DEMO_API_DIR, deps_fn=lambda: {})
        build_summary = engine._build_outcome_summary

        def blocked_summary(incident_id):
            summary_started.set()
            release_summary.wait()
            return build_summary(incident_id)

        monkeypatch.setattr(engine, "_build_outcome_summary", blocked_summary)
        engine._enqueue_remember_incidents([1])
        assert summary_started.wait(timeout=3.0)
        worker = engine._remember_thread
        assert worker is not None
        join = worker.join

        def release_and_join(timeout=None):
            assert engine._stop_event.is_set()
            assert timeout is None
            release_summary.set()
            join(timeout)

        with monkeypatch.context() as patch:
            patch.setattr(worker, "join", release_and_join)
            engine.stop()

        assert not worker.is_alive()
    finally:
        release_summary.set()
        _close_connection(conn, engine)


@pytest.mark.parametrize(
    "raw_payload",
    [
        json.dumps({"latencies_s": 42}),
        json.dumps({"latencies_s": ["not-a-number"]}),
        '{"latencies_s": [0.5], "correct": 1e400, "total": 1}',
        '{"latencies_s": [0.5], "per_action": {"restart_container": {"correct": 1, "total": 1, "accuracy": 1e400}}}',
        json.dumps({"latencies_s": [0.5], "confusion": "bad"}),
        b"\xff\xfe\x00invalid",
    ],
)
def test_ai_evaluation_malformed_data_falls_back_to_unavailable(monkeypatch, tmp_path, raw_payload):
    """Malformed eval_adaption.json payloads render an unavailable AI evaluation panel instead of crashing."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.setattr(
        adaption_client,
        "get_platform_status",
        lambda **kwargs: adaption_client._unavailable_platform("no key"),
    )

    eval_path = tmp_path / "eval_adaption.json"
    if isinstance(raw_payload, bytes):
        eval_path.write_bytes(raw_payload)
    else:
        eval_path.write_text(raw_payload, encoding="utf-8")

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": []},
            sample_fn=lambda: [_healthy_sample("api")],
            spawn_workers=False,
            eval_adaption_path=eval_path,
        )
        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            resp = client.get("/partials/dashboard?page=analytics")
            assert resp.status_code == 200
            html = resp.text
            assert "AI Evaluation" in html
            assert "Unavailable" in html
            assert "Accuracy per Expected Action" not in html
    finally:
        _close_connection(conn, engine)


def test_pending_approval_banner_shows_regardless_of_selected_incident(monkeypatch):
    """Approve/Reject must appear at once, even when the dashboard is pinned to a different incident."""
    monkeypatch.setenv("SENTINEL_TOKEN", "super-secret")
    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            execute_fn=MagicMock(),
            sample_fn=lambda: [_healthy_sample("api", p95=0.05, err=0.0)],
            deps_fn=lambda: {"api": [], "postgres": []},
            verify_sleep=lambda _: None,
            spawn_workers=False,
        )
        now = time.time()
        waiting = db.insert(conn, "incidents", state="AWAITING_APPROVAL", severity="critical",
                            service="api", opened_at=now - 60.0, ai_available=1)
        act_id = db.insert(conn, "actions", incident_id=waiting, type="rollback_deployment", target="api",
                           risk="high", status="AWAITING_APPROVAL", ts=now, expires_at=now + 300.0)
        newer = db.insert(conn, "incidents", state="VERIFYING", severity="warning",
                          service="api", opened_at=now - 5.0, ai_available=1)

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            for url in ("/partials/dashboard", f"/partials/dashboard?incident_id={newer}", "/"):
                html = client.get(url).text
                assert "Approval needed (1)" in html, url
                assert f'action="/actions/{act_id}/decide"' in html, url
        # Nothing pending -> no banner.
        db.update(conn, "actions", act_id, status="REJECTED")
        with TestClient(create_app(engine=engine, enable_loop=False)) as client:
            assert "Approval needed" not in client.get("/partials/dashboard").text
    finally:
        _close_connection(conn, engine)


def test_reset_memory_route_requires_token_and_audits(monkeypatch):
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    calls = []
    monkeypatch.setattr(adaption_client, "reset_stack_memory", lambda: calls.append(1) or {"ok": True, "model_id": "stack/sentinel-sre"})
    conn = db.connect(":memory:")
    engine = SentinelEngine(conn)
    try:
        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            bad = client.post("/api/adaption/reset-memory", json={"token": "wrong"})
            assert bad.status_code == 403 and calls == []
            ok = client.post("/api/adaption/reset-memory", json={"token": "tok"})
            assert ok.status_code == 200 and ok.json()["ok"] is True and calls == [1]
            form = client.post("/adaption/reset-memory", data={"token": "tok"}, follow_redirects=False)
            assert form.status_code == 303
            assert "Reset agent memory" in client.get("/partials/dashboard?page=analytics").text
            assert form.headers["location"] == "/?page=analytics"
        outcomes = [r["outcome"] for r in db.query(conn, "SELECT outcome FROM audit WHERE action = 'reset_agentic_memory' ORDER BY id")]
        assert outcomes == ["invalid token", "ok", "ok"]
    finally:
        engine.stop()
        conn.close()


def test_make_engine_wires_k8s_cluster_when_backend_k8s(monkeypatch):
    from sentinel import k8s
    from sentinel.app import _make_engine

    fake_cluster = MagicMock()
    fake_cluster.dependencies.return_value = {"api": ["postgres"], "postgres": []}
    monkeypatch.setenv("SENTINEL_BACKEND", "k8s")
    monkeypatch.setenv("API_SOURCE_DIR", DEMO_API_DIR)
    monkeypatch.setattr(k8s.Cluster, "from_env", classmethod(lambda cls: fake_cluster))

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = _make_engine(conn)
        assert engine._custom_sample == fake_cluster.sample
        assert engine._custom_logs == fake_cluster.logs
        assert engine._custom_events == fake_cluster.events
        assert engine._custom_deps == fake_cluster.dependencies
        assert engine._custom_images == fake_cluster.image_tags
        assert engine._custom_execute == fake_cluster.execute
    finally:
        _close_connection(conn, engine)


def test_k8s_pods_evidence_and_overview_pod_table(monkeypatch):
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            logs_fn=MagicMock(side_effect=OSError("log discovery unavailable")),
            spawn_workers=False,
        )
        engine.latest_samples = {
            "api": {
                "service": "api",
                "p95": 0.45,
                "error_rate": 0.02,
                "rps": 10.0,
                "cpu": 95.2,
                "mem": 128.0,
                "state": "running",
                "health": "starting",
                "replicas": "2/3",
                "backend": "k8s",
                "pods": [
                    {
                        "name": "api-pod-ok",
                        "node": "worker-1",
                        "ready": True,
                        "restarts": 0,
                        "image": "api:v1",
                        "cpu": 12.0,
                        "p95": 0.04,
                        "error_rate": 0.0,
                    },
                    {
                        "name": "api-pod-hot",
                        "node": "<untrusted-node>",
                        "ready": False,
                        "restarts": 2,
                        "image": "api:v2",
                        "cpu": 95.2,
                        "p95": 0.85,
                        "error_rate": 0.1,
                    },
                ],
            },
            "postgres": _healthy_sample("postgres", p95=None),
        }

        inc_id = db.insert(
            conn,
            "incidents",
            state="OPEN",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
        )
        ev_pack = engine._build_evidence_pack(inc_id, "api", 1001.0)
        pod_evs = [e for e in ev_pack if e["kind"] == "pods"]
        assert len(pod_evs) == 1
        assert "api-pod-ok" in pod_evs[0]["content"]
        assert "api-pod-hot" in pod_evs[0]["content"]
        assert "ready 2/3" in pod_evs[0]["content"]
        db.update(conn, "incidents", inc_id, state="RESOLVED")

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            html = client.get("/partials/dashboard").text
            assert "2/3" in html
            assert "api-pod-ok" in html
            assert "api-pod-hot" in html
            assert "DEGRADED" in html
            assert "&lt;untrusted-node&gt;" in html and "<untrusted-node>" not in html
            assert "worker-1" in html
            assert "95.2%" in html
            assert "rgba(239, 68, 68, 0.18)" in html
    finally:
        _close_connection(conn, engine)


def test_engine_init_and_step_tolerate_monitor_exceptions(caplog):
    """Init tolerates a raising deps_fn and step() tolerates raising monitor callbacks."""
    conn = db.connect(":memory:")
    engine = None
    try:
        def bad_deps():
            raise RuntimeError("403 forbidden: system:anonymous")

        def bad_events(since: float):
            raise RuntimeError("events API unavailable")

        with caplog.at_level("WARNING", logger="sentinel.app"):
            engine = SentinelEngine(
                conn,
                api_source_dir=DEMO_API_DIR,
                deps_fn=bad_deps,
                sample_fn=lambda: [_healthy_sample("api")],
                events_fn=bad_events,
                spawn_workers=False,
            )
        assert engine.deps == {}
        assert "RuntimeError" in caplog.text
        assert "system:anonymous" not in caplog.text

        assert engine.step(now=1000.0) == []
        assert "api" in engine.latest_samples
    finally:
        _close_connection(conn, engine)


def test_cluster_tree_summary_docker_fallback_and_pod_states(monkeypatch):
    """Cluster tree computes working/total pods (incl. Docker fallback) and per-pod ok/warning/error states."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            spawn_workers=False,
        )

        # 1. Docker backend fallback (no pods list -> pseudo-pods named after services)
        engine.latest_samples = {
            "api": _healthy_sample("api", p95=0.05, cpu=10.0, err=0.0),
            "postgres": _healthy_sample("postgres", p95=None, cpu=5.0, err=0.0),
        }
        ctx_docker = engine.build_dashboard_context()
        assert ctx_docker["working_pods"] == 2
        assert ctx_docker["total_pods"] == 2
        assert ctx_docker["cluster_health"] == "HEALTHY"
        assert [p["name"] for p in ctx_docker["cluster_pods"]] == ["api", "postgres"]
        assert all(p["is_pseudo"] and p["state"] == "ok" for p in ctx_docker["cluster_pods"])

        # 2. K8s pods: ok, warning (restarts > 0), and error (hot / not ready)
        engine.latest_samples = {
            "api": {
                "service": "api",
                "p95": 0.45,
                "error_rate": 0.02,
                "rps": 10.0,
                "cpu": 95.0,
                "mem": 128.0,
                "state": "running",
                "health": "healthy",
                "replicas": "2/3",
                "pods": [
                    {
                        "name": "api-ok",
                        "node": "w1",
                        "ready": True,
                        "restarts": 0,
                        "image": "api:v1",
                        "cpu": 10.0,
                        "p95": 0.04,
                        "error_rate": 0.0,
                    },
                    {
                        "name": "api-warn",
                        "node": "w2",
                        "ready": True,
                        "restarts": 1,
                        "image": "api:v1",
                        "cpu": 25.0,
                        "p95": 0.08,
                        "error_rate": 0.0,
                    },
                    {
                        "name": "api-err",
                        "node": "w3",
                        "ready": False,
                        "restarts": 3,
                        "image": "api:v2",
                        "cpu": 96.0,
                        "p95": 0.90,
                        "error_rate": 0.12,
                    },
                ],
            },
            "postgres": _healthy_sample("postgres", p95=None),
        }
        ctx_k8s = engine.build_dashboard_context()
        assert ctx_k8s["working_pods"] == 3
        assert ctx_k8s["total_pods"] == 4
        assert ctx_k8s["cluster_health"] == "CRITICAL"
        states = {p["name"]: p["state"] for p in ctx_k8s["cluster_pods"]}
        assert states == {"api-ok": "ok", "api-warn": "warning", "api-err": "error", "postgres": "ok"}
    finally:
        _close_connection(conn, engine)


def test_pod_ast_fault_mapping_and_overview_tree_order_and_static_fonts(monkeypatch):
    """Faulty pods map to active AST fault nodes, healthy pods do not; tree renders above #service-health; fonts serve 200."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            spawn_workers=False,
        )
        engine.latest_samples = {
            "api": {
                "service": "api",
                "p95": 0.50,
                "error_rate": 0.01,
                "rps": 10.0,
                "cpu": 94.0,
                "mem": 128.0,
                "state": "running",
                "health": "healthy",
                "replicas": "1/1",
                "pods": [
                    {
                        "name": "api-hot",
                        "node": "w1",
                        "ready": True,
                        "restarts": 0,
                        "image": "api:v1",
                        "cpu": 94.0,
                        "p95": 0.50,
                        "error_rate": 0.01,
                    },
                ],
            },
            "postgres": _healthy_sample("postgres", p95=None),
        }

        inc_id = db.insert(
            conn,
            "incidents",
            state="INVESTIGATING",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "evidence",
            incident_id=inc_id,
            kind="log",
            content="WARNING demo_api node=process_report_batch acc=7",
            ts=1001.0,
        )

        ctx = engine.build_dashboard_context()
        pods_by_name = {p["name"]: p for p in ctx["cluster_pods"]}
        assert "func:process_report_batch" in pods_by_name["api-hot"]["fault_nodes"]
        assert pods_by_name["postgres"]["fault_nodes"] == []
        assert any(n["failed"] for n in ctx["svg"]["nodes"])
        assert not any(n["failed"] for n in ctx["svg_clean"]["nodes"])

        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            html = client.get("/partials/dashboard").text
            tree_pos = html.find('id="cluster-tree-section"')
            health_pos = html.find('id="service-health"')
            assert tree_pos != -1 and health_pos != -1 and tree_pos < health_pos
            assert "1 / 2 Pods Working" in html or "2 / 2 Pods Working" in html

            font_resp = client.get("/static/fonts/barlow-semi-condensed-latin-500-normal.woff2")
            assert font_resp.status_code == 200
    finally:
        _close_connection(conn, engine)


def test_pod_state_isolation_per_service_own_signal_and_service_wide_fallback(monkeypatch):
    """Per-service pod state isolates own-signal pods from healthy siblings and falls back to warning on service-wide faults."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    def _pod(name: str, *, ready: bool = True, restarts: int = 0, cpu: float = 10.0):
        return {
            "name": name,
            "node": "w1",
            "ready": ready,
            "restarts": restarts,
            "image": "api:v1",
            "cpu": cpu,
            "p95": 0.04,
            "error_rate": 0.0,
        }

    # (a) One hot pod among three in a CRITICAL service -> only that pod error with fault_nodes, siblings ok with []
    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            spawn_workers=False,
        )
        engine.latest_samples = {
            "api": {
                "service": "api",
                "p95": 0.50,
                "error_rate": 0.0,
                "rps": 10.0,
                "cpu": 99.9,
                "mem": 128.0,
                "state": "running",
                "health": "healthy",
                "replicas": "3/3",
                "pods": [
                    _pod("api-hot-8zfnf", cpu=99.9),
                    _pod("api-ok-1", cpu=10.0),
                    _pod("api-ok-2", cpu=12.0),
                ],
            },
            "postgres": _healthy_sample("postgres", p95=None),
        }
        inc_a = db.insert(
            conn,
            "incidents",
            state="INVESTIGATING",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "evidence",
            incident_id=inc_a,
            kind="log",
            content="WARNING demo_api node=process_report_batch acc=7",
            ts=1001.0,
        )
        ctx_a = engine.build_dashboard_context()
        pods_a = {p["name"]: p for p in ctx_a["cluster_pods"]}
        assert pods_a["api-hot-8zfnf"]["state"] == "error"
        assert pods_a["api-hot-8zfnf"]["status_label"] == "ERROR"
        assert "func:process_report_batch" in pods_a["api-hot-8zfnf"]["fault_nodes"]
        for healthy_name in ("api-ok-1", "api-ok-2"):
            assert pods_a[healthy_name]["state"] == "ok"
            assert pods_a[healthy_name]["status_label"] == "HEALTHY"
            assert pods_a[healthy_name]["fault_nodes"] == []
    finally:
        _close_connection(conn, engine)

    # (b) No pod-level signal + CRITICAL service -> all pods warning with fault_nodes
    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            spawn_workers=False,
        )
        engine.latest_samples = {
            "api": {
                "service": "api",
                "p95": 0.45,
                "error_rate": 0.02,
                "rps": 10.0,
                "cpu": 15.0,
                "mem": 128.0,
                "state": "running",
                "health": "healthy",
                "replicas": "3/3",
                "pods": [
                    _pod("api-1", cpu=15.0),
                    _pod("api-2", cpu=14.0),
                    _pod("api-3", cpu=16.0),
                ],
            },
            "postgres": _healthy_sample("postgres", p95=None),
        }
        inc_b = db.insert(
            conn,
            "incidents",
            state="AWAITING_APPROVAL",
            severity="critical",
            service="api",
            opened_at=2000.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "evidence",
            incident_id=inc_b,
            kind="log",
            content="ERROR demo_api node=run_work_query failed",
            ts=2001.0,
        )
        ctx_b = engine.build_dashboard_context()
        pods_b = {p["name"]: p for p in ctx_b["cluster_pods"]}
        for name in ("api-1", "api-2", "api-3"):
            assert pods_b[name]["state"] == "warning"
            assert pods_b[name]["status_label"] == "WARNING"
            assert "func:run_work_query" in pods_b[name]["fault_nodes"]
    finally:
        _close_connection(conn, engine)

    # (c) restarts > 0 pod only -> that pod warning, others ok
    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            spawn_workers=False,
        )
        engine.latest_samples = {
            "api": {
                "service": "api",
                "p95": 0.05,
                "error_rate": 0.0,
                "rps": 10.0,
                "cpu": 12.0,
                "mem": 128.0,
                "state": "running",
                "health": "healthy",
                "replicas": "3/3",
                "pods": [
                    _pod("api-restarted", restarts=2, cpu=15.0),
                    _pod("api-clean-1", restarts=0, cpu=10.0),
                    _pod("api-clean-2", restarts=0, cpu=11.0),
                ],
            },
            "postgres": _healthy_sample("postgres", p95=None),
        }
        ctx_c = engine.build_dashboard_context()
        pods_c = {p["name"]: p for p in ctx_c["cluster_pods"]}
        assert pods_c["api-restarted"]["state"] == "warning"
        assert pods_c["api-restarted"]["status_label"] == "WARNING"
        assert pods_c["api-clean-1"]["state"] == "ok"
        assert pods_c["api-clean-1"]["status_label"] == "HEALTHY"
        assert pods_c["api-clean-2"]["state"] == "ok"
        assert pods_c["api-clean-2"]["status_label"] == "HEALTHY"

        # (d) old restarts only (e.g. after a Docker restart) -> healthy, cluster not degraded
        old = _pod("api-old-restarts", restarts=3)
        old["recently_restarted"] = False
        engine.latest_samples["api"]["pods"] = [old, _pod("api-clean-1"), _pod("api-clean-2")]
        ctx_d = engine.build_dashboard_context()
        assert {p["name"]: p["state"] for p in ctx_d["cluster_pods"]}["api-old-restarts"] == "ok"
        assert ctx_d["cluster_health"] == "HEALTHY"
    finally:
        _close_connection(conn, engine)


def test_ast_zoom_controls_rendered_with_aria_labels(monkeypatch):
    """Overview/AST HTML includes Zoom out, Zoom in, and Reset zoom buttons with aria-labels."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            sample_fn=lambda: [_healthy_sample("api"), _healthy_sample("postgres", p95=None)],
            spawn_workers=False,
        )
        app = create_app(engine=engine, enable_loop=False)
        with TestClient(app) as client:
            html = client.get("/").text
            for action, label in (
                ("out", "Zoom out"),
                ("in", "Zoom in"),
                ("reset", "Reset zoom"),
            ):
                assert f'data-ast-zoom="{action}"' in html
                assert f'aria-label="{label}"' in html
            assert 'aria-live="polite"' in html
    finally:
        _close_connection(conn, engine)


def test_pods_evidence_and_services_view_show_not_ready_nodes(monkeypatch):
    """Pods evidence line and services_view annotate NotReady nodes."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            logs_fn=lambda *_: [],
            deps_fn=lambda: {"api": ["postgres"], "postgres": []},
            spawn_workers=False,
        )
        engine.latest_samples["api"] = {
            "service": "api",
            "state": "running",
            "health": "starting",
            "replicas": "1/2",
            "nodes_not_ready": ["worker-2"],
            "pods": [
                {"name": "api-1", "node": "worker-1", "node_ready": True, "ready": True, "restarts": 0, "cpu": 5.0},
                {"name": "api-2", "node": "worker-2", "node_ready": False, "ready": False, "restarts": 0, "cpu": 0.0},
            ],
        }
        iid = db.insert(conn, "incidents", state="OPEN", severity="critical", service="api", opened_at=10.0)
        pack = engine._build_evidence_pack(iid, "api", 11.0)
        pods_ev = next(e["content"] for e in pack if e["kind"] == "pods")
        assert "node=worker-2 (NotReady)" in pods_ev
        assert "node=worker-1," in pods_ev
        assert "NotReady nodes: worker-2" in pods_ev

        ctx = engine.build_dashboard_context()
        api_svc = next(s for s in ctx["services"] if s["service"] == "api")
        nodes_by_pod = {p["name"]: p["node"] for p in api_svc["pods"]}
        assert nodes_by_pod == {"api-1": "worker-1", "api-2": "worker-2 (NotReady)"}
    finally:
        _close_connection(conn, engine)


def test_runbooks_jsonl_has_15_valid_entries_with_rb15():
    """runbooks.jsonl has 15 valid JSON lines with unique IDs and RB-15 action restart_container."""
    path = Path(__file__).resolve().parents[1] / "knowledge" / "runbooks.jsonl"
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = [json.loads(line) for line in lines]
    assert len(rows) == 15
    ids = [r["runbook_id"] for r in rows]
    assert len(set(ids)) == 15
    rb15 = next(r for r in rows if r["runbook_id"] == "RB-15")
    assert rb15["action"] == "restart_container"
    assert rb15["risk"] == "low"


def test_verify_window_env_passed_to_verifier_and_invalid_falls_back(monkeypatch):
    """SENTINEL_VERIFY_READY_S and SENTINEL_VERIFY_SETTLE_S reach verifier.verify; invalid/negative fall back."""
    captured: list[dict[str, object]] = []

    def fake_verify(conn, action_id, get_sample, baseline, sleep=None, **kwargs):
        captured.append(kwargs)
        return True

    monkeypatch.setattr("sentinel.app.verifier.verify", fake_verify)

    conn = db.connect(":memory:")
    engine = None
    try:
        engine = SentinelEngine(
            conn,
            api_source_dir=DEMO_API_DIR,
            deps_fn=lambda: {"api": []},
            sample_fn=lambda: [_healthy_sample("api")],
            spawn_workers=False,
        )
        inc_id = db.insert(
            conn,
            "incidents",
            state="VERIFYING",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
        )
        act_id = db.insert(
            conn,
            "actions",
            incident_id=inc_id,
            type="restart_container",
            target="api",
            risk="low",
            status="EXECUTED",
            ts=1005.0,
        )

        monkeypatch.setenv("SENTINEL_VERIFY_READY_S", "90")
        monkeypatch.setenv("SENTINEL_VERIFY_SETTLE_S", "60")
        engine._verify_and_fallback_loop(inc_id, act_id)
        assert captured[-1] == {"readiness_timeout_s": 90.0, "settle_s": 60.0}

        monkeypatch.setenv("SENTINEL_VERIFY_READY_S", "-5")
        monkeypatch.setenv("SENTINEL_VERIFY_SETTLE_S", "not-a-float")
        engine._verify_and_fallback_loop(inc_id, act_id)
        assert captured[-1] == {"readiness_timeout_s": 30.0, "settle_s": 15.0}

        monkeypatch.delenv("SENTINEL_VERIFY_READY_S", raising=False)
        monkeypatch.delenv("SENTINEL_VERIFY_SETTLE_S", raising=False)
        engine._verify_and_fallback_loop(inc_id, act_id)
        assert captured[-1] == {"readiness_timeout_s": 30.0, "settle_s": 15.0}
    finally:
        _close_connection(conn, engine)
