"""Unit tests for sentinel.db."""

import sqlite3
import time

import pytest

from sentinel import db


def test_connect_creates_schema_wal_and_row_factory(tmp_path):
    """connect() initializes all tables with integer id PKs, Row factory, and WAL."""
    db_path = tmp_path / "nested" / "sentinel.db"
    conn = db.connect(str(db_path))
    try:
        assert conn.row_factory is sqlite3.Row
        mode = db.query(conn, "PRAGMA journal_mode")[0][0]
        assert mode.lower() == "wal"

        tables = {
            row["name"]
            for row in db.query(
                conn,
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'",
            )
        }
        assert tables == db.TABLES

        for table in db.TABLES:
            cols = db.query(conn, f"PRAGMA table_info({table})")
            pk_cols = [c for c in cols if c["pk"] == 1]
            assert len(pk_cols) == 1
            assert pk_cols[0]["name"] == "id"
            assert pk_cols[0]["type"].upper() == "INTEGER"
    finally:
        conn.close()


def test_insert_update_query_and_commit(tmp_path):
    """insert() and update() persist immediately across connections."""
    db_path = tmp_path / "sentinel.db"
    conn = db.connect(str(db_path))
    reader = db.connect(str(db_path))
    try:
        now = time.time()
        inc_id = db.insert(
            conn,
            "incidents",
            state="OPEN",
            severity="critical",
            service="api",
            opened_at=now,
            ai_available=1,
        )
        assert isinstance(inc_id, int)

        ev_id = db.insert(
            conn,
            "evidence",
            incident_id=inc_id,
            kind="metric",
            content="p95=1.2s",
            ts=now,
        )
        assert f"E{ev_id}" == "E1"

        act_id = db.insert(
            conn,
            "actions",
            incident_id=inc_id,
            type="restart_container",
            target="api",
            risk="low",
            status="PROPOSED",
            ts=now,
            expires_at=now + 300.0,
        )

        db.update(conn, "incidents", inc_id, state="RESOLVED", resolved_at=now + 10.0, mttr_s=10.0)
        db.update(conn, "actions", act_id, status="VERIFIED", result="ok")

        rows = db.query(reader, "SELECT * FROM incidents WHERE id = ?", (inc_id,))
        assert len(rows) == 1
        assert rows[0]["state"] == "RESOLVED"
        assert rows[0]["mttr_s"] == 10.0

        act_rows = db.query(reader, "SELECT * FROM actions WHERE id = ?", (act_id,))
        assert act_rows[0]["status"] == "VERIFIED"
        assert act_rows[0]["expires_at"] == pytest.approx(now + 300.0)
    finally:
        reader.close()
        conn.close()


def test_all_remaining_tables_and_guards():
    """All remaining schema tables accept rows, and audit/table guards reject misuse."""
    conn = db.connect(":memory:")
    try:
        now = 1700000000.0
        db.insert(
            conn,
            "alerts",
            incident_id=1,
            service="api",
            metric="p95",
            value=2.5,
            baseline=0.2,
            z=4.2,
            ts=now,
        )
        db.insert(
            conn,
            "diagnosis",
            incident_id=1,
            root_cause="CPU saturation",
            confidence=0.9,
            consensus=1,
            claims_json="[]",
            citations_valid=1,
            recommended_action="restart_container",
        )
        db.insert(
            conn,
            "debate",
            incident_id=1,
            turn=1,
            agent="Detective",
            content_json='{"root_cause":"CPU saturation"}',
            ts=now,
        )
        db.insert(
            conn,
            "verifications",
            action_id=1,
            passed=1,
            before_json='{"p95":2.5}',
            after_json='{"p95":0.2}',
        )
        db.insert(conn, "timeline", incident_id=1, event="opened", ts=now)
        audit_id = db.insert(
            conn,
            "audit",
            actor="sentinel",
            action="restart_container",
            target="api",
            reason="auto low-risk",
            outcome="success",
            ts=now,
        )

        with pytest.raises(ValueError, match="append-only"):
            db.update(conn, "audit", audit_id, outcome="tampered")

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit SET outcome = 'tampered' WHERE id = ?", (audit_id,))

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit WHERE id = ?", (audit_id,))

        with pytest.raises(ValueError, match="read-only"):
            db.query(conn, "DELETE FROM audit WHERE id = ?", (audit_id,))

        with pytest.raises(ValueError, match="read-only"):
            db.query(conn, "UPDATE audit SET outcome = 'tampered' WHERE id = ?", (audit_id,))

        with pytest.raises(ValueError, match="Unknown table"):
            db.insert(conn, "nonexistent", foo="bar")
    finally:
        conn.close()
