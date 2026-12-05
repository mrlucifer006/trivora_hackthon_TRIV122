"""Unit tests for Stage S3: policy, governance, executor, and verifier."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from sentinel import db, executor, governance, verifier


def _add_image_change(conn, inc_id: int) -> None:
    """Evidence that a deploy changed the image, so a rollback has something to roll back to."""
    db.insert(conn, "evidence", incident_id=inc_id, kind="image_history",
              content="api image tag history: api:v1 -> api:v2 (image tag changed)", ts=999.0)


def _open_incident(conn, service: str = "api", opened_at: float = 1000.0) -> int:
    return db.insert(
        conn,
        "incidents",
        state="OPEN",
        severity="critical",
        service=service,
        opened_at=opened_at,
        ai_available=1,
    )


def test_governance_rejects_delete_database_never_calls_execute(monkeypatch):
    """Governance must reject unknown action delete_database and never call execute."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="postgres")
        mock_execute = MagicMock(return_value="should not run")
        diag = {"confidence": 0.99, "consensus": True}

        action_id = governance.propose(
            conn,
            inc_id,
            "delete_database",
            "postgres",
            diag,
            mock_execute,
            now=1010.0,
        )

        assert action_id is None
        mock_execute.assert_not_called()

        audit_rows = db.query(conn, "SELECT * FROM audit WHERE action = ?", ("delete_database",))
        assert len(audit_rows) == 1
        assert audit_rows[0]["outcome"] == "rejected"
        assert db.query(conn, "SELECT * FROM actions") == []
    finally:
        conn.close()


def test_unlabelled_target_is_rejected(monkeypatch, tmp_path):
    """Governance rejects targets not labelled sentinel.managed=true."""
    monkeypatch.setenv("AUTONOMY", "on")
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n"
        "  api:\n"
        "    labels:\n"
        "      sentinel.managed: 'true'\n"
        "  prometheus:\n"
        "    image: prom/prometheus\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("COMPOSE_FILE", str(compose))

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="prometheus")
        mock_execute = MagicMock()

        action_id = governance.propose(
            conn,
            inc_id,
            "restart_container",
            "prometheus",
            {"confidence": 0.95, "consensus": True},
            mock_execute,
            now=1010.0,
        )

        assert action_id is None
        mock_execute.assert_not_called()
        audit_rows = db.query(conn, "SELECT * FROM audit WHERE target = ?", ("prometheus",))
        assert len(audit_rows) == 1
        assert audit_rows[0]["outcome"] == "rejected"
    finally:
        conn.close()


def test_autonomy_off_blocks_actions(monkeypatch):
    """Setting AUTONOMY=off blocks actions and prevents execution."""
    monkeypatch.setenv("AUTONOMY", "off")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api")
        mock_execute = MagicMock()

        action_id = governance.propose(
            conn,
            inc_id,
            "restart_container",
            "api",
            {"confidence": 0.95, "consensus": True},
            mock_execute,
            now=1010.0,
        )

        assert action_id is None
        mock_execute.assert_not_called()
        audit_rows = db.query(conn, "SELECT * FROM audit")
        assert len(audit_rows) == 1
        assert audit_rows[0]["outcome"] == "blocked"
    finally:
        conn.close()


def test_low_risk_auto_executes_with_high_confidence_and_consensus(monkeypatch):
    """Low-risk restart_container on api executes automatically when confidence >= 0.6 and consensus=True."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api")
        mock_execute = MagicMock(return_value="restarted api")

        action_id = governance.propose(
            conn,
            inc_id,
            "restart_container",
            "api",
            {"confidence": 0.85, "consensus": True, "citations_valid": True},
            mock_execute,
            now=1010.0,
        )

        assert isinstance(action_id, int)
        mock_execute.assert_called_once_with("restart_container", "api")

        action = db.query(conn, "SELECT * FROM actions WHERE id = ?", (action_id,))[0]
        assert action["status"] == "EXECUTED"
        assert action["risk"] == "low"
        assert action["approved_by"] == "auto"

        incident = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (inc_id,))[0]
        assert incident["state"] == "VERIFYING"
    finally:
        conn.close()


@pytest.mark.parametrize(
    "action_type,target,diag,expected_risk",
    [
        ("restart_container", "api", {"confidence": 0.59, "consensus": True, "citations_valid": True}, "low"),
        ("restart_container", "api", {"confidence": 0.95, "consensus": False, "citations_valid": True}, "low"),
        ("restart_container", "api", {"confidence": 0.95, "consensus": True, "citations_valid": False}, "low"),
        ("restart_container", "api", {"confidence": 0.95, "consensus": True}, "low"),
        ("rollback_deployment", "api", {"confidence": 0.95, "consensus": True, "citations_valid": True}, "high"),
        ("restart_container", "postgres", {"confidence": 0.95, "consensus": True, "citations_valid": True}, "high"),
    ],
)
def test_actions_requiring_approval(monkeypatch, action_type, target, diag, expected_risk):
    """Low confidence, lack of consensus, invalid citations, rollback, or postgres target must require approval."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service=target)
        mock_execute = MagicMock()

        action_id = governance.propose(
            conn,
            inc_id,
            action_type,
            target,
            diag,
            mock_execute,
            now=1010.0,
        )

        assert isinstance(action_id, int)
        mock_execute.assert_not_called()

        action = db.query(conn, "SELECT * FROM actions WHERE id = ?", (action_id,))[0]
        assert action["status"] == "AWAITING_APPROVAL"
        assert action["risk"] == expected_risk
        assert action["expires_at"] == pytest.approx(1310.0)
    finally:
        conn.close()


def test_decide_token_approval_rejection_and_expiry(monkeypatch):
    """Approve/reject enforces SENTINEL_TOKEN, single-use, and 5-minute expiry escalation."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "top-secret")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc1 = _open_incident(conn, service="api", opened_at=1000.0)
        mock_execute = MagicMock(return_value="rolled back api to v1")

        act1 = governance.propose(
            conn,
            inc1,
            "rollback_deployment",
            "api",
            {"confidence": 0.9, "consensus": True},
            mock_execute,
            now=1010.0,
        )
        assert act1 is not None

        assert governance.decide(conn, act1, True, "wrong-token", mock_execute, now=1020.0) is False
        mock_execute.assert_not_called()

        assert governance.decide(conn, act1, True, "top-secret", mock_execute, now=1030.0) is True
        mock_execute.assert_called_once_with("rollback_deployment", "api")
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act1,))[0]["status"] == "EXECUTED"

        # Replay of an already-decided action is rejected.
        assert governance.decide(conn, act1, True, "top-secret", mock_execute, now=1040.0) is False
        assert mock_execute.call_count == 1

        # Reject path
        inc2 = _open_incident(conn, service="api", opened_at=2000.0)
        act2 = governance.propose(
            conn,
            inc2,
            "rollback_deployment",
            "api",
            {"confidence": 0.9, "consensus": True},
            mock_execute,
            now=2010.0,
        )
        assert governance.decide(conn, act2, False, "top-secret", mock_execute, now=2020.0) is True
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act2,))[0]["status"] == "REJECTED"
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc2,))[0]["state"] == "ESCALATED"

        # Expiry path (after 5 min / 300s)
        inc3 = _open_incident(conn, service="api", opened_at=3000.0)
        act3 = governance.propose(
            conn,
            inc3,
            "rollback_deployment",
            "api",
            {"confidence": 0.9, "consensus": True},
            mock_execute,
            now=3010.0,
        )
        expired = governance.expire(conn, now=3310.0)
        assert expired == [act3]
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act3,))[0]["status"] == "EXPIRED"
        inc3_row = db.query(conn, "SELECT state, mttr_s FROM incidents WHERE id = ?", (inc3,))[0]
        assert inc3_row["state"] == "ESCALATED"
        assert inc3_row["mttr_s"] == pytest.approx(310.0)

        assert governance.decide(conn, act3, True, "top-secret", mock_execute, now=3320.0) is False
        assert mock_execute.call_count == 1
    finally:
        conn.close()


def test_executor_enforces_managed_label():
    """Executor refuses containers without sentinel.managed=true and executes on managed ones."""
    unlabelled = MagicMock()
    unlabelled.name = "sentinel-api-1"
    unlabelled.labels = {"com.docker.compose.service": "api"}

    bad_client = MagicMock()
    bad_client.containers.list.return_value = [unlabelled]

    with pytest.raises(PermissionError):
        executor.execute("restart_container", "api", docker_client=bad_client)
    unlabelled.restart.assert_not_called()

    bad_run = MagicMock()
    with pytest.raises(PermissionError):
        executor.execute("rollback_deployment", "api", docker_client=bad_client, run_cmd=bad_run)
    bad_run.assert_not_called()

    managed = MagicMock()
    managed.name = "sentinel-api-1"
    managed.labels = {"com.docker.compose.service": "api", "sentinel.managed": "true"}
    good_client = MagicMock()
    good_client.containers.list.return_value = [managed]

    res_restart = executor.execute("restart_container", "api", docker_client=good_client)
    assert res_restart == "restarted api"
    managed.restart.assert_called_once_with(timeout=10)

    good_run = MagicMock()
    res_rollback = executor.execute(
        "rollback_deployment",
        "api",
        docker_client=good_client,
        run_cmd=good_run,
        compose_file="/workspace/docker-compose.yml",
    )
    assert res_rollback == "rolled back api to v1"
    good_run.assert_called_once()
    cmd_arg = good_run.call_args[0][0]
    env_arg = good_run.call_args[1]["env"]
    assert cmd_arg == [
        "docker",
        "compose",
        "-p",
        "sentinel",
        "-f",
        "/workspace/docker-compose.yml",
        "up",
        "-d",
        "--no-deps",
        "api",
    ]
    assert env_arg["API_TAG"] == "v1"


def test_executor_scopes_lookup_to_sentinel_project():
    """Executor ignores containers from other Compose projects and rejects unmanaged sentinel containers."""
    other_project_api = MagicMock()
    other_project_api.name = "other-api-1"
    other_project_api.labels = {
        "com.docker.compose.project": "other",
        "com.docker.compose.service": "api",
        "sentinel.managed": "true",
    }

    unmanaged_sentinel_api = MagicMock()
    unmanaged_sentinel_api.name = "sentinel-api-1"
    unmanaged_sentinel_api.labels = {
        "com.docker.compose.project": "sentinel",
        "com.docker.compose.service": "api",
    }

    client = MagicMock()
    client.containers.list.return_value = [other_project_api, unmanaged_sentinel_api]
    run_cmd = MagicMock()

    with pytest.raises(PermissionError):
        executor.execute("rollback_deployment", "api", docker_client=client, run_cmd=run_cmd)
    run_cmd.assert_not_called()

    other_only_client = MagicMock()
    other_only_client.containers.list.return_value = [other_project_api]
    with pytest.raises(LookupError):
        executor.execute("restart_container", "api", docker_client=other_only_client)
    other_project_api.restart.assert_not_called()


def test_verifier_passes_and_resolves_incident(monkeypatch):
    """Successful 30s post-action verification marks action VERIFIED and incident RESOLVED with MTTR."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api", opened_at=1000.0)
        act_id = governance.propose(
            conn,
            inc_id,
            "restart_container",
            "api",
            {"confidence": 0.9, "consensus": True, "citations_valid": True},
            lambda a, t: "restarted api",
            now=1005.0,
        )
        assert act_id is not None

        sleep_calls = []

        def fake_sample():
            return {"service": "api", "p95": 0.25, "error_rate": 0.005, "state": "running", "health": "healthy"}

        ok = verifier.verify(
            conn,
            act_id,
            fake_sample,
            {"p95": 0.2},
            sleep=sleep_calls.append,
            now_fn=lambda: 1035.0,
        )

        assert ok is True
        assert sum(sleep_calls) == pytest.approx(30.0)
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_id,))[0]["status"] == "VERIFIED"
        inc = db.query(conn, "SELECT state, resolved_at, mttr_s FROM incidents WHERE id = ?", (inc_id,))[0]
        assert inc["state"] == "RESOLVED"
        assert inc["resolved_at"] == pytest.approx(1035.0)
        assert inc["mttr_s"] == pytest.approx(35.0)
        ver = db.query(conn, "SELECT * FROM verifications WHERE action_id = ?", (act_id,))[0]
        assert ver["passed"] == 1
    finally:
        conn.close()


def test_verifier_failure_recommends_next_action_then_escalates(monkeypatch):
    """Failed verification recommends untried allowlisted action, then escalates at attempt limit."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api", opened_at=1000.0)
        _add_image_change(conn, inc_id)
        act1 = governance.propose(
            conn,
            inc_id,
            "restart_container",
            "api",
            {"confidence": 0.9, "consensus": True, "citations_valid": True},
            lambda a, t: "restarted api",
            now=1005.0,
        )
        assert act1 is not None

        ok1 = verifier.verify(
            conn,
            act1,
            lambda: {"service": "api", "p95": 0.5, "error_rate": 0.0, "state": "running", "health": "healthy"},
            {"p95": 0.2},
            sleep=lambda _: None,
            now_fn=lambda: 1035.0,
        )
        assert ok1 is False
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act1,))[0]["status"] == "FAILED"
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] != "ESCALATED"

        nxt = verifier.next_action(conn, inc_id, now=1036.0)
        assert nxt == "rollback_deployment"

        # Second attempt (high risk -> approve)
        act2 = governance.propose(
            conn,
            inc_id,
            nxt,
            "api",
            {"confidence": 0.9, "consensus": True, "citations_valid": True},
            lambda a, t: "rolled back api to v1",
            now=1040.0,
        )
        assert act2 is not None
        assert governance.decide(conn, act2, True, "tok", lambda a, t: "rolled back api to v1", now=1045.0) is True

        ok2 = verifier.verify(
            conn,
            act2,
            lambda: {"service": "api", "p95": 0.2, "error_rate": 0.25, "state": "running", "health": "healthy"},
            {"p95": 0.2},
            sleep=lambda _: None,
            now_fn=lambda: 1075.0,
        )
        assert ok2 is False
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act2,))[0]["status"] == "FAILED"

        inc = db.query(conn, "SELECT state, mttr_s FROM incidents WHERE id = ?", (inc_id,))[0]
        assert inc["state"] == "ESCALATED"
        assert inc["mttr_s"] == pytest.approx(75.0)
        assert verifier.next_action(conn, inc_id, now=1080.0) is None
    finally:
        conn.close()


def test_decide_rechecks_autonomy_before_execution(monkeypatch):
    """Pending approvals must not execute if autonomy kill switch is turned off before approval."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api", opened_at=1000.0)
        mock_execute = MagicMock(return_value="rolled back api to v1")
        act_id = governance.propose(
            conn,
            inc_id,
            "rollback_deployment",
            "api",
            {"confidence": 0.9, "consensus": True, "citations_valid": True},
            mock_execute,
            now=1010.0,
        )
        assert act_id is not None

        monkeypatch.setenv("AUTONOMY", "off")
        assert governance.decide(conn, act_id, True, "tok", mock_execute, now=1020.0) is False
        mock_execute.assert_not_called()
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_id,))[0]["status"] == "AWAITING_APPROVAL"
        audits = db.query(conn, "SELECT outcome FROM audit WHERE action = ? ORDER BY id DESC LIMIT 1", ("rollback_deployment",))
        assert audits[0]["outcome"] == "blocked"

        monkeypatch.setenv("AUTONOMY", "on")
        assert governance.decide(conn, act_id, True, "tok", mock_execute, now=1030.0) is True
        mock_execute.assert_called_once_with("rollback_deployment", "api")
    finally:
        conn.close()


def test_propose_counts_pending_actions_and_decide_is_atomic(monkeypatch):
    """Pending approvals count against max_attempts_per_incident and concurrent decide() executes once."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api", opened_at=1000.0)
        diag = {"confidence": 0.9, "consensus": True, "citations_valid": True}
        act1 = governance.propose(conn, inc_id, "rollback_deployment", "api", diag, MagicMock(), now=1010.0)
        act2 = governance.propose(conn, inc_id, "rollback_deployment", "api", diag, MagicMock(), now=1011.0)
        act3 = governance.propose(conn, inc_id, "rollback_deployment", "api", diag, MagicMock(), now=1012.0)

        assert act1 is not None
        assert act2 is not None
        assert act3 is None

        # Concurrent decide() on act1 must claim and execute exactly once.
        barrier = threading.Barrier(2)
        mock_exec = MagicMock(return_value="rolled back api to v1")
        results: list[bool] = []
        results_lock = threading.Lock()

        def worker():
            barrier.wait(timeout=5)
            ok = governance.decide(conn, act1, True, "tok", mock_exec, now=1020.0)
            with results_lock:
                results.append(ok)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        assert sorted(results) == [False, True]
        mock_exec.assert_called_once_with("rollback_deployment", "api")
    finally:
        conn.close()


def test_execution_failure_triggers_fallback_or_escalation(monkeypatch):
    """Execution failure routes through fallback recommendation and escalates when exhausted."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.setenv("SENTINEL_TOKEN", "tok")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api", opened_at=1000.0)
        _add_image_change(conn, inc_id)
        diag = {"confidence": 0.9, "consensus": True, "citations_valid": True}

        def failing_exec(action_type, target):
            raise RuntimeError("docker error")

        act1 = governance.propose(conn, inc_id, "restart_container", "api", diag, failing_exec, now=1010.0)
        assert act1 is not None
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act1,))[0]["status"] == "FAILED"
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] == "INVESTIGATING"
        assert verifier.next_action(conn, inc_id, now=1011.0) == "rollback_deployment"

        act2 = governance.propose(conn, inc_id, "rollback_deployment", "api", diag, failing_exec, now=1012.0)
        assert act2 is not None
        assert governance.decide(conn, act2, True, "tok", failing_exec, now=1015.0) is True
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act2,))[0]["status"] == "FAILED"

        inc = db.query(conn, "SELECT state, mttr_s FROM incidents WHERE id = ?", (inc_id,))[0]
        assert inc["state"] == "ESCALATED"
        assert inc["mttr_s"] == pytest.approx(15.0)
    finally:
        conn.close()


def test_verifier_settle_none_metrics_and_target_enforcement(monkeypatch):
    """Verifier requires EXECUTED, samples action target, waits 15s settle, and handles None p95 baseline."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        # 1. AWAITING_APPROVAL cannot be verified
        inc1 = _open_incident(conn, service="api", opened_at=1000.0)
        pending_id = governance.propose(
            conn,
            inc1,
            "rollback_deployment",
            "api",
            {"confidence": 0.9, "consensus": True, "citations_valid": True},
            MagicMock(),
            now=1005.0,
        )
        assert pending_id is not None
        with pytest.raises(ValueError):
            verifier.verify(
                conn,
                pending_id,
                lambda: {"service": "api", "p95": 0.1, "error_rate": 0.0, "state": "running", "health": "healthy"},
                {"p95": 0.2},
                sleep=lambda _: None,
            )
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (pending_id,))[0]["status"] == "AWAITING_APPROVAL"

        # 2. Settle window waits for stale/None samples to clear before 30s window
        inc2 = _open_incident(conn, service="api", opened_at=2000.0)
        act2 = db.insert(
            conn,
            "actions",
            incident_id=inc2,
            type="rollback_deployment",
            target="api",
            risk="high",
            status="EXECUTED",
            approved_by="operator",
            result="rolled back api to v1",
            ts=2010.0,
            expires_at=None,
        )
        db.update(conn, "incidents", inc2, state="VERIFYING")

        seq = iter(
            [
                {"service": "api", "p95": None, "error_rate": None, "state": "running", "health": "healthy"},
                {"service": "api", "p95": 0.1, "error_rate": 0.5, "state": "running", "health": "healthy"},
            ]
        )
        fresh = {"service": "api", "p95": 0.12, "error_rate": 0.0, "state": "running", "health": "healthy"}
        sleep_calls = []

        ok_settle = verifier.verify(
            conn,
            act2,
            lambda: next(seq, fresh),
            {"p95": 0.2},
            sleep=sleep_calls.append,
            now_fn=lambda: 2050.0,
        )
        assert ok_settle is True
        assert sum(sleep_calls) == pytest.approx(40.0)

        # 3. None samples throughout settle must fail (not treated as 0.0)
        inc3 = _open_incident(conn, service="api", opened_at=3000.0)
        act3 = db.insert(
            conn,
            "actions",
            incident_id=inc3,
            type="restart_container",
            target="api",
            risk="low",
            status="EXECUTED",
            approved_by="auto",
            result="restarted api",
            ts=3005.0,
            expires_at=None,
        )
        db.update(conn, "incidents", inc3, state="VERIFYING")
        ok_none = verifier.verify(
            conn,
            act3,
            lambda: {"service": "api", "p95": None, "error_rate": None, "state": "running", "health": "healthy"},
            {"p95": None},
            sleep=lambda _: None,
            now_fn=lambda: 3025.0,
        )
        assert ok_none is False

        # 4. When p95 baseline is None, require only error_rate and health, and sample action target
        inc4 = _open_incident(conn, service="api", opened_at=4000.0)
        act4 = db.insert(
            conn,
            "actions",
            incident_id=inc4,
            type="restart_container",
            target="postgres",
            risk="high",
            status="EXECUTED",
            approved_by="operator",
            result="restarted postgres",
            ts=4005.0,
            expires_at=None,
        )
        db.update(conn, "incidents", inc4, state="VERIFYING")
        sampled_services = []

        def sample_for_target(svc):
            sampled_services.append(svc)
            return {"service": svc, "p95": None, "error_rate": 0.0, "state": "running", "health": "healthy"}

        ok_target = verifier.verify(
            conn,
            act4,
            sample_for_target,
            {"p95": None},
            sleep=lambda _: None,
            now_fn=lambda: 4040.0,
        )
        assert ok_target is True
        assert sampled_services and all(s == "postgres" for s in sampled_services)
    finally:
        conn.close()


def test_rule_fallback_auto_executes_cpu_and_crash_restart_only(monkeypatch):
    """Rule fallback (Ollama down) auto-executes CPU/crash restarts on api; rollback and model results keep gates."""
    monkeypatch.setenv("AUTONOMY", "on")
    monkeypatch.delenv("COMPOSE_FILE", raising=False)

    conn = db.connect(":memory:")
    try:
        mock_exec = MagicMock(return_value="restarted api")

        # 1. Rule fallback CPU saturation restart -> auto-executes
        inc_cpu = _open_incident(conn, service="api", opened_at=1000.0)
        db.update(conn, "incidents", inc_cpu, ai_available=0)
        act_cpu = governance.propose(
            conn,
            inc_cpu,
            "restart_container",
            "api",
            {
                "root_cause": "Rule fallback: high CPU saturation on api",
                "confidence": 0.5,
                "consensus": False,
                "citations_valid": True,
                "ai_available": False,
            },
            mock_exec,
            now=1005.0,
        )
        assert act_cpu is not None
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_cpu,))[0]["status"] == "EXECUTED"

        # 2. Rule fallback crash restart (loaded from DB diagnosis row without ai_available key) -> auto-executes
        inc_crash = _open_incident(conn, service="api", opened_at=2000.0)
        db.update(conn, "incidents", inc_crash, ai_available=0)
        diag_id = db.insert(
            conn,
            "diagnosis",
            incident_id=inc_crash,
            root_cause="Rule fallback: container crash or unhealthy event",
            confidence=0.5,
            consensus=0,
            claims_json="[]",
            citations_valid=1,
            recommended_action="restart_container",
        )
        diag_row = db.query(conn, "SELECT * FROM diagnosis WHERE id = ?", (diag_id,))[0]
        act_crash = governance.propose(conn, inc_crash, "restart_container", "api", diag_row, mock_exec, now=2005.0)
        assert act_crash is not None
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_crash,))[0]["status"] == "EXECUTED"
        assert mock_exec.call_count == 2

        # 3. Rule fallback rollback -> still requires approval
        inc_rb = _open_incident(conn, service="api", opened_at=3000.0)
        db.update(conn, "incidents", inc_rb, ai_available=0)
        act_rb = governance.propose(
            conn,
            inc_rb,
            "rollback_deployment",
            "api",
            {
                "root_cause": "Rule fallback: error rate spike after image change",
                "confidence": 0.5,
                "consensus": False,
                "citations_valid": True,
                "ai_available": False,
            },
            mock_exec,
            now=3005.0,
        )
        assert act_rb is not None
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_rb,))[0]["status"] == "AWAITING_APPROVAL"

        # 4. Model-based low-confidence / no-consensus -> still requires approval
        inc_model = _open_incident(conn, service="api", opened_at=4000.0)
        act_model = governance.propose(
            conn,
            inc_model,
            "restart_container",
            "api",
            {
                "root_cause": "CPU saturation on api",
                "confidence": 0.5,
                "consensus": False,
                "citations_valid": True,
                "ai_available": True,
            },
            mock_exec,
            now=4005.0,
        )
        assert act_model is not None
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_model,))[0]["status"] == "AWAITING_APPROVAL"
        assert mock_exec.call_count == 2
    finally:
        conn.close()


def test_verifier_p95_has_absolute_slack_for_tiny_baselines():
    healthy = {"service": "api", "p95": 0.024, "error_rate": 0.0, "state": "running", "health": "healthy"}
    # Baseline learned under near-zero traffic (9.7 ms): a healthy 24 ms p95 must pass.
    assert verifier._sample_passes(healthy, 0.0097) is True
    # A real degradation still fails.
    assert verifier._sample_passes({**healthy, "p95": 0.80}, 0.0097) is False
    assert verifier._sample_passes({**healthy, "p95": 0.08}, 0.05) is False  # limit = 0.05 + 0.025
    # CPU still burning (the p95 barely moves under a GIL-bound burn) is not a recovery.
    assert verifier._sample_passes({**healthy, "p95": 0.03, "cpu": 101.0}, 0.0235) is False


def test_next_action_skips_rollback_without_image_change():
    """A CPU incident on api:v1 has nothing to roll back to: escalate instead of asking for a no-op approval."""
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn, service="api", opened_at=1000.0)
        db.insert(conn, "actions", incident_id=inc_id, type="restart_container", target="api",
                  status="FAILED", risk="low", ts=1005.0)
        assert verifier.next_action(conn, inc_id, now=1100.0) is None
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] == "ESCALATED"
    finally:
        conn.close()


def test_verifier_passes_non_http_service_without_error_rate():
    """postgres has no HTTP metrics: healthy + low CPU passes; an api with missing metrics still fails."""
    pg = {"service": "postgres", "p95": None, "error_rate": None, "rps": None, "http": False,
          "cpu": 0.4, "mem": 28.0, "state": "running", "health": "healthy"}
    assert verifier._sample_passes(pg, None) is True
    assert verifier._sample_passes({**pg, "cpu": 200.0}, None) is False
    assert verifier._sample_passes({**pg, "http": None}, None) is False  # Prometheus down: unknown, fail safe
    assert verifier._sample_passes({**pg, "service": "api", "http": True}, None) is False
