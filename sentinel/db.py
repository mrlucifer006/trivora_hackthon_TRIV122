"""SQLite persistence layer for Project Sentinel."""

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any

_DB_LOCK = threading.RLock()

INCIDENT_STATES = (
    "OPEN",
    "INVESTIGATING",
    "AWAITING_APPROVAL",
    "REMEDIATING",
    "VERIFYING",
    "RESOLVED",
    "ESCALATED",
)

ACTION_STATUSES = (
    "PROPOSED",
    "AWAITING_APPROVAL",
    "APPROVED",
    "REJECTED",
    "EXECUTED",
    "FAILED",
    "VERIFIED",
    "EXPIRED",
)

TABLES = frozenset(
    {
        "incidents",
        "alerts",
        "evidence",
        "diagnosis",
        "debate",
        "actions",
        "verifications",
        "timeline",
        "audit",
    }
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    state TEXT NOT NULL,
    severity TEXT NOT NULL,
    service TEXT NOT NULL,
    opened_at REAL NOT NULL,
    resolved_at REAL,
    mttr_s REAL,
    ai_available INTEGER NOT NULL DEFAULT 1,
    baseline_p95 REAL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER,
    service TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    baseline REAL,
    z REAL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS diagnosis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    root_cause TEXT NOT NULL,
    confidence REAL NOT NULL,
    consensus INTEGER NOT NULL,
    claims_json TEXT NOT NULL,
    citations_valid INTEGER NOT NULL,
    recommended_action TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS debate (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    turn INTEGER NOT NULL,
    agent TEXT NOT NULL,
    content_json TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    target TEXT NOT NULL,
    risk TEXT NOT NULL,
    status TEXT NOT NULL,
    approved_by TEXT,
    result TEXT,
    ts REAL NOT NULL,
    expires_at REAL
);

CREATE TABLE IF NOT EXISTS verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    event TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    reason TEXT,
    outcome TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TRIGGER IF NOT EXISTS audit_no_update
BEFORE UPDATE ON audit
BEGIN
    SELECT RAISE(ABORT, 'audit table is append-only');
END;

CREATE TRIGGER IF NOT EXISTS audit_no_delete
BEFORE DELETE ON audit
BEGIN
    SELECT RAISE(ABORT, 'audit table is append-only');
END;
"""


def _validate_identifier(table: str, cols: dict[str, Any]) -> None:
    """Validate table name against allowlist and column names as identifiers."""
    if table not in TABLES:
        raise ValueError(f"Unknown table: {table}")
    if not cols:
        raise ValueError("At least one column must be provided")
    for col in cols:
        if not col.isidentifier():
            raise ValueError(f"Invalid column name: {col}")


def connect(path: str) -> sqlite3.Connection:
    """Open SQLite connection with WAL mode, Row factory, and initialized schema."""
    if path != ":memory:":
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    inc_cols = {row["name"] for row in conn.execute("PRAGMA table_info(incidents)").fetchall()}
    if "baseline_p95" not in inc_cols:
        conn.execute("ALTER TABLE incidents ADD COLUMN baseline_p95 REAL")
    conn.commit()
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """Run an immediate SQLite write transaction serialized across threads."""
    with _DB_LOCK:
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        else:
            if conn.in_transaction:
                conn.commit()


def tx_insert(conn: sqlite3.Connection, table: str, **cols: Any) -> int:
    """Insert a row inside an active serialized transaction without committing."""
    _validate_identifier(table, cols)
    col_names = ", ".join(cols.keys())
    placeholders = ", ".join("?" for _ in cols)
    with _DB_LOCK:
        cur = conn.execute(
            f"INSERT INTO {table} ({col_names}) VALUES ({placeholders})",
            tuple(cols.values()),
        )
        return int(cur.lastrowid)


def tx_update(conn: sqlite3.Connection, table: str, id: int, **cols: Any) -> None:
    """Update columns inside an active serialized transaction without committing."""
    if table == "audit":
        raise ValueError("audit table is append-only")
    _validate_identifier(table, cols)
    assignments = ", ".join(f"{col} = ?" for col in cols)
    with _DB_LOCK:
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE id = ?",
            (*cols.values(), id),
        )


def insert(conn: sqlite3.Connection, table: str, **cols: Any) -> int:
    """Insert a row into table, commit, and return the new integer row id."""
    _validate_identifier(table, cols)
    col_names = ", ".join(cols.keys())
    placeholders = ", ".join("?" for _ in cols)
    with _DB_LOCK:
        cur = conn.execute(
            f"INSERT INTO {table} ({col_names}) VALUES ({placeholders})",
            tuple(cols.values()),
        )
        conn.commit()
        return int(cur.lastrowid)


def update(conn: sqlite3.Connection, table: str, id: int, **cols: Any) -> None:
    """Update columns for a row by id and commit; audit rows cannot be updated."""
    if table == "audit":
        raise ValueError("audit table is append-only")
    _validate_identifier(table, cols)
    assignments = ", ".join(f"{col} = ?" for col in cols)
    with _DB_LOCK:
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE id = ?",
            (*cols.values(), id),
        )
        conn.commit()


def _is_read_only_sql(sql: str) -> bool:
    """Return True only for read-only SQLite statements."""
    stripped = sql.lstrip()
    while stripped.startswith("--") or stripped.startswith("/*"):
        if stripped.startswith("--"):
            nl = stripped.find("\n")
            stripped = "" if nl == -1 else stripped[nl + 1 :].lstrip()
        else:
            end = stripped.find("*/")
            if end == -1:
                return False
            stripped = stripped[end + 2 :].lstrip()
    if not stripped:
        return False
    keyword = stripped.split(None, 1)[0].upper()
    if keyword in {"SELECT", "EXPLAIN"}:
        return True
    if keyword == "PRAGMA":
        return "=" not in stripped
    if keyword == "WITH":
        upper = stripped.upper()
        return not any(
            f" {op} " in upper or f"\n{op} " in upper or f"\t{op} " in upper or f"){op} " in upper
            for op in ("INSERT", "UPDATE", "DELETE", "REPLACE")
        )
    return False


def query(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    """Execute a read-only SQL query with optional parameters and return all matching rows."""
    if not _is_read_only_sql(sql):
        raise ValueError("query() only allows read-only SQL statements")
    with _DB_LOCK:
        return conn.execute(sql, params).fetchall()
