"""Unit tests for sentinel.verifier settle-loop handling of transient 'starting' health."""

from __future__ import annotations

from sentinel import db, verifier


def _setup_executed_action(conn) -> tuple[int, int]:
    """Insert an open incident and an EXECUTED restart_container action on api."""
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
        approved_by="auto",
        result="restarted api",
        ts=1005.0,
    )
    return inc_id, act_id


def test_verify_tolerates_transient_starting_during_settle():
    """Healthy first sample, then 'starting' twice, then healthy samples -> verification passes."""
    conn = db.connect(":memory:")
    try:
        inc_id, act_id = _setup_executed_action(conn)
        healthy_high_p95 = {"service": "api", "p95": 0.5, "error_rate": 0.0, "cpu": 20.0, "state": "running", "health": "healthy"}
        starting_1 = {"service": "api", "p95": 0.5, "error_rate": 0.0, "cpu": 20.0, "state": "running", "health": "starting"}
        starting_2 = {"service": "api", "p95": 0.5, "error_rate": 0.0, "cpu": 20.0, "state": "running", "health": "Starting"}
        healthy_ok = {"service": "api", "p95": 0.1, "error_rate": 0.0, "cpu": 20.0, "state": "running", "health": "healthy"}

        samples = iter([healthy_high_p95, starting_1, starting_2])
        ok = verifier.verify(
            conn,
            act_id,
            lambda: next(samples, healthy_ok),
            {"p95": 0.1},
            sleep=lambda _: None,
            now_fn=lambda: 1050.0,
        )

        assert ok is True
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_id,))[0]["status"] == "VERIFIED"
        assert db.query(conn, "SELECT state FROM incidents WHERE id = ?", (inc_id,))[0]["state"] == "RESOLVED"
    finally:
        conn.close()


def test_verify_fails_when_starting_exceeds_settle_s():
    """A service remaining in 'starting' past settle_s still fails verification."""
    conn = db.connect(":memory:")
    try:
        _, act_id = _setup_executed_action(conn)
        healthy_first = {"service": "api", "p95": 0.5, "error_rate": 0.0, "cpu": 20.0, "state": "running", "health": "healthy"}
        still_starting = {"service": "api", "p95": 0.1, "error_rate": 0.0, "cpu": 20.0, "state": "running", "health": "starting"}

        samples = iter([healthy_first])
        ok = verifier.verify(
            conn,
            act_id,
            lambda: next(samples, still_starting),
            {"p95": 0.1},
            sleep=lambda _: None,
            settle_s=15.0,
            poll_interval_s=5.0,
            now_fn=lambda: 1050.0,
        )

        assert ok is False
        assert db.query(conn, "SELECT status FROM actions WHERE id = ?", (act_id,))[0]["status"] == "FAILED"
    finally:
        conn.close()


def test_only_a_running_sample_can_be_transient_startup():
    for state in (None, "exited", "unknown"):
        assert not verifier._is_starting({"state": state, "health": "starting"})
    assert verifier._is_starting({"state": "Running", "health": "Starting"})
