"""Policy evaluation, human approval workflow, and audit logging for Sentinel."""

from __future__ import annotations

import hmac
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml

from sentinel import db

POLICY_PATH = Path(__file__).with_name("policy.yaml")
_ATTEMPT_STATUSES = ("APPROVED", "EXECUTED", "FAILED", "VERIFIED")
_RESERVED_STATUSES = ("AWAITING_APPROVAL", "APPROVED", "EXECUTED", "FAILED", "VERIFIED")
_TERMINAL_INCIDENT_STATES = frozenset({"RESOLVED", "ESCALATED"})
_INFLIGHT_INCIDENT_STATES = frozenset({"REMEDIATING", "VERIFYING"})
_DB_LOCK = db._DB_LOCK
_transaction = db.transaction
_tx_insert = db.tx_insert
_tx_update = db.tx_update


def load_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load governance policy configuration from YAML."""
    path = Path(policy_path) if policy_path is not None else POLICY_PATH
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("policy.yaml must contain a mapping")
    return data


def _is_autonomy_on(policy: Mapping[str, Any]) -> bool:
    """Return True when the autonomy kill switch is enabled."""
    env_val = os.environ.get("AUTONOMY")
    raw = env_val if env_val is not None and env_val.strip() != "" else policy.get("autonomy", "on")
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"on", "true", "1", "yes"}


def _label_is_true(labels: Any) -> bool:
    """Check whether Docker Compose service labels include sentinel.managed=true."""
    if isinstance(labels, Mapping):
        val = labels.get("sentinel.managed")
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() == "true" if val is not None else False
    if isinstance(labels, list):
        for item in labels:
            text = str(item).strip()
            if "=" in text:
                key, val = text.split("=", 1)
                if key.strip() == "sentinel.managed" and val.strip().lower() == "true":
                    return True
    return False


def _managed_targets(
    policy: Mapping[str, Any],
    override: Iterable[str] | None = None,
) -> set[str]:
    """Return service names authorized via sentinel.managed=true."""
    if override is not None:
        return set(override)
    compose_env = os.environ.get("COMPOSE_FILE")
    if compose_env:
        compose_path = Path(compose_env)
        if compose_path.is_file():
            with compose_path.open("r", encoding="utf-8") as fh:
                compose_data = yaml.safe_load(fh) or {}
            services = compose_data.get("services", {})
            if isinstance(services, Mapping):
                return {
                    str(name)
                    for name, cfg in services.items()
                    if isinstance(cfg, Mapping) and _label_is_true(cfg.get("labels"))
                }
    return {str(t) for t in policy.get("managed_targets", [])}


def _record_audit(
    conn: sqlite3.Connection,
    *,
    actor: str,
    action: str,
    target: str,
    reason: str,
    outcome: str,
    ts: float,
    in_tx: bool = False,
) -> int:
    """Append an immutable entry to the audit table."""
    fn = _tx_insert if in_tx else db.insert
    return fn(
        conn,
        "audit",
        actor=actor,
        action=action,
        target=target,
        reason=reason,
        outcome=outcome,
        ts=ts,
    )


def _record_timeline(
    conn: sqlite3.Connection,
    incident_id: int,
    event: str,
    ts: float,
    *,
    in_tx: bool = False,
) -> None:
    """Append an event to the incident timeline if the incident exists."""
    if db.query(conn, "SELECT id FROM incidents WHERE id = ?", (incident_id,)):
        fn = _tx_insert if in_tx else db.insert
        fn(conn, "timeline", incident_id=incident_id, event=event, ts=ts)


def _escalate_incident(
    conn: sqlite3.Connection,
    incident_id: int,
    ts: float,
    *,
    in_tx: bool = False,
) -> None:
    """Transition an active incident to ESCALATED and record MTTR."""
    rows = db.query(conn, "SELECT state, opened_at FROM incidents WHERE id = ?", (incident_id,))
    if not rows:
        return
    inc = rows[0]
    if inc["state"] in _TERMINAL_INCIDENT_STATES:
        return
    mttr_s = max(0.0, ts - float(inc["opened_at"]))
    fn = _tx_update if in_tx else db.update
    fn(conn, "incidents", incident_id, state="ESCALATED", resolved_at=ts, mttr_s=mttr_s)


def _count_actions(conn: sqlite3.Connection, incident_id: int, statuses: tuple[str, ...]) -> int:
    """Count actions for an incident matching any of the given statuses."""
    placeholders = ", ".join("?" for _ in statuses)
    rows = db.query(
        conn,
        f"SELECT COUNT(*) AS cnt FROM actions WHERE incident_id = ? AND status IN ({placeholders})",
        (incident_id, *statuses),
    )
    return int(rows[0]["cnt"]) if rows else 0


def _extract_diagnosis_flags(diagnosis: Mapping[str, Any] | sqlite3.Row | None) -> tuple[float, bool, bool]:
    """Extract (confidence, consensus, citations_valid) defensively from a diagnosis dict or row."""
    if diagnosis is None:
        return 0.0, False, False
    keys = diagnosis.keys()
    raw_conf = diagnosis["confidence"] if "confidence" in keys else 0.0
    raw_cons = diagnosis["consensus"] if "consensus" in keys else False
    raw_cites = diagnosis["citations_valid"] if "citations_valid" in keys else False
    try:
        confidence = float(raw_conf) if raw_conf is not None else 0.0
    except (TypeError, ValueError):
        confidence = 0.0
    return confidence, bool(raw_cons), bool(raw_cites)


def _execute_action(
    conn: sqlite3.Connection,
    *,
    action_id: int,
    incident_id: int,
    action_type: str,
    target: str,
    execute: Callable[[str, str], str],
    actor: str,
    reason: str,
    ts: float,
    policy: Mapping[str, Any] | None = None,
) -> None:
    """Invoke executor callable and persist execution result, fallback/escalation, and audit record."""
    try:
        result = str(execute(action_type, target))
    except Exception as exc:
        with _transaction(conn):
            _tx_update(conn, "actions", action_id, status="FAILED", result=str(exc))
            _record_timeline(
                conn,
                incident_id,
                f"Execution failed for {action_type} on {target}: {exc}",
                ts,
                in_tx=True,
            )
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason=f"{reason}; execution failed: {exc}",
                outcome="failed",
                ts=ts,
                in_tx=True,
            )
        from sentinel import verifier

        verifier.handle_failure(conn, incident_id, policy=policy, now=ts)
        return

    with _transaction(conn):
        _tx_update(conn, "actions", action_id, status="EXECUTED", result=result)
        inc_rows = db.query(conn, "SELECT state FROM incidents WHERE id = ?", (incident_id,))
        if inc_rows and inc_rows[0]["state"] not in _TERMINAL_INCIDENT_STATES:
            _tx_update(conn, "incidents", incident_id, state="VERIFYING")
        _record_timeline(conn, incident_id, f"Executed {action_type} on {target}: {result}", ts, in_tx=True)
        _record_audit(
            conn,
            actor=actor,
            action=action_type,
            target=target,
            reason=reason,
            outcome="executed",
            ts=ts,
            in_tx=True,
        )


def propose(
    conn: sqlite3.Connection,
    incident_id: int,
    action_type: str,
    target: str,
    diagnosis: Mapping[str, Any] | sqlite3.Row | None,
    execute: Callable[[str, str], str],
    *,
    policy: Mapping[str, Any] | None = None,
    now: float | None = None,
    managed_targets: Iterable[str] | None = None,
) -> int | None:
    """Evaluate a proposed remediation action against policy and either execute or queue for approval."""
    ts = time.time() if now is None else float(now)
    pol = policy if policy is not None else load_policy()
    actions_cfg = pol.get("actions", {})

    if not isinstance(actions_cfg, Mapping) or action_type not in actions_cfg:
        _record_audit(
            conn,
            actor="governance",
            action=str(action_type),
            target=str(target),
            reason="action not in allowlist",
            outcome="rejected",
            ts=ts,
        )
        _record_timeline(conn, incident_id, f"Action {action_type} on {target} rejected: unknown action", ts)
        return None

    allowed_targets = _managed_targets(pol, managed_targets)
    if target not in allowed_targets:
        _record_audit(
            conn,
            actor="governance",
            action=action_type,
            target=str(target),
            reason="target not labelled sentinel.managed=true",
            outcome="rejected",
            ts=ts,
        )
        _record_timeline(conn, incident_id, f"Action {action_type} on {target} rejected: unlabelled target", ts)
        return None

    if not _is_autonomy_on(pol):
        _record_audit(
            conn,
            actor="governance",
            action=action_type,
            target=target,
            reason="autonomy kill switch is off",
            outcome="blocked",
            ts=ts,
        )
        _record_timeline(conn, incident_id, f"Action {action_type} on {target} blocked: autonomy=off", ts)
        return None

    high_risk_targets = {str(t) for t in pol.get("high_risk_targets", ["postgres"])}
    base_risk = str(actions_cfg[action_type].get("risk", "high"))
    risk = "high" if target in high_risk_targets else base_risk

    confidence, consensus, citations_valid = _extract_diagnosis_flags(diagnosis)
    min_confidence = float(pol.get("min_confidence", 0.6))
    max_attempts = int(pol.get("max_attempts_per_incident", 2))

    action_id: int | None = None
    auto_execute = False
    auto_reason = "auto low-risk"

    with _transaction(conn):
        inc_rows = db.query(
            conn,
            "SELECT state, opened_at, ai_available FROM incidents WHERE id = ?",
            (incident_id,),
        )
        if inc_rows:
            inc_state = inc_rows[0]["state"]
            if inc_state in (_TERMINAL_INCIDENT_STATES | _INFLIGHT_INCIDENT_STATES):
                _record_audit(
                    conn,
                    actor="governance",
                    action=action_type,
                    target=target,
                    reason=f"incident state is {inc_state}",
                    outcome="rejected",
                    ts=ts,
                    in_tx=True,
                )
                _record_timeline(
                    conn,
                    incident_id,
                    f"Action {action_type} on {target} rejected: incident state is {inc_state}",
                    ts,
                    in_tx=True,
                )
                return None

        if diagnosis is not None and "ai_available" in diagnosis.keys():
            ai_available = bool(diagnosis["ai_available"])
        elif inc_rows:
            ai_available = bool(inc_rows[0]["ai_available"])
        else:
            ai_available = True

        root_cause = (
            str(diagnosis["root_cause"]).lower()
            if (diagnosis is not None and "root_cause" in diagnosis.keys() and diagnosis["root_cause"] is not None)
            else ""
        )
        # Rule fallback (Ollama down) auto-executes low-risk restarts for CPU saturation or crash.
        is_fallback_restart = (
            (not ai_available)
            and (risk == "low")
            and (action_type == "restart_container")
            and citations_valid
            and any(kw in root_cause for kw in ("cpu", "crash", "unhealthy", "oom", "die"))
        )
        needs_approval = (risk == "high") or (
            not is_fallback_restart
            and ((confidence < min_confidence) or (not consensus) or (not citations_valid))
        )
        if is_fallback_restart:
            auto_reason = "auto low-risk (rule fallback)"

        attempts = _count_actions(conn, incident_id, _ATTEMPT_STATUSES)
        if attempts >= max_attempts:
            _escalate_incident(conn, incident_id, ts, in_tx=True)
            _record_audit(
                conn,
                actor="governance",
                action=action_type,
                target=target,
                reason=f"max_attempts_per_incident ({max_attempts}) reached",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            _record_timeline(
                conn,
                incident_id,
                f"Action {action_type} on {target} rejected: max attempts ({max_attempts}) reached",
                ts,
                in_tx=True,
            )
            return None

        reserved = _count_actions(conn, incident_id, _RESERVED_STATUSES)
        if reserved >= max_attempts:
            _record_audit(
                conn,
                actor="governance",
                action=action_type,
                target=target,
                reason=f"max_attempts_per_incident ({max_attempts}) reached (including pending)",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            _record_timeline(
                conn,
                incident_id,
                f"Action {action_type} on {target} rejected: attempt limit ({max_attempts}) reserved",
                ts,
                in_tx=True,
            )
            return None

        if needs_approval:
            timeout_s = float(pol.get("approval_timeout_s", 300))
            expires_at = ts + timeout_s
            action_id = _tx_insert(
                conn,
                "actions",
                incident_id=incident_id,
                type=action_type,
                target=target,
                risk=risk,
                status="AWAITING_APPROVAL",
                approved_by=None,
                result=None,
                ts=ts,
                expires_at=expires_at,
            )
            if inc_rows:
                _tx_update(conn, "incidents", incident_id, state="AWAITING_APPROVAL")
            reason = (
                f"requires approval (risk={risk}, confidence={confidence:.2f}, "
                f"consensus={consensus}, citations_valid={citations_valid})"
            )
            _record_timeline(
                conn,
                incident_id,
                f"Action {action_type} on {target} awaiting approval: {reason}",
                ts,
                in_tx=True,
            )
            _record_audit(
                conn,
                actor="governance",
                action=action_type,
                target=target,
                reason=reason,
                outcome="awaiting_approval",
                ts=ts,
                in_tx=True,
            )
            return action_id

        action_id = _tx_insert(
            conn,
            "actions",
            incident_id=incident_id,
            type=action_type,
            target=target,
            risk=risk,
            status="APPROVED",
            approved_by="auto",
            result=None,
            ts=ts,
            expires_at=None,
        )
        if inc_rows:
            _tx_update(conn, "incidents", incident_id, state="REMEDIATING")
        _record_timeline(conn, incident_id, f"Auto-approved {action_type} on {target}", ts, in_tx=True)
        auto_execute = True

    if auto_execute and action_id is not None:
        _execute_action(
            conn,
            action_id=action_id,
            incident_id=incident_id,
            action_type=action_type,
            target=target,
            execute=execute,
            actor="sentinel",
            reason=auto_reason,
            ts=ts,
            policy=pol,
        )
    return action_id


def decide(
    conn: sqlite3.Connection,
    action_id: int,
    approve: bool,
    token: str,
    execute: Callable[[str, str], str],
    *,
    policy: Mapping[str, Any] | None = None,
    now: float | None = None,
    actor: str = "operator",
    managed_targets: Iterable[str] | None = None,
) -> bool:
    """Apply an authenticated approve/reject decision to a pending action."""
    ts = time.time() if now is None else float(now)
    expected_token = os.environ.get("SENTINEL_TOKEN", "")
    pol = policy if policy is not None else load_policy()
    actions_cfg = pol.get("actions", {})
    allowed_targets = _managed_targets(pol, managed_targets)
    max_attempts = int(pol.get("max_attempts_per_incident", 2))

    claimed_type = ""
    claimed_target = ""
    claimed_incident_id = 0
    should_execute = False

    with _transaction(conn):
        rows = db.query(conn, "SELECT * FROM actions WHERE id = ?", (action_id,))
        if not rows:
            _record_audit(
                conn,
                actor=actor,
                action="decide",
                target=f"action:{action_id}",
                reason="action not found",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            return False

        action = rows[0]
        action_type = str(action["type"])
        target = str(action["target"])
        incident_id = int(action["incident_id"])

        if not expected_token or not token or not hmac.compare_digest(str(token), expected_token):
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason="invalid SENTINEL_TOKEN",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            return False

        if action["status"] != "AWAITING_APPROVAL":
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason=f"action status is {action['status']}, expected AWAITING_APPROVAL",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            return False

        inc_rows = db.query(conn, "SELECT state, opened_at FROM incidents WHERE id = ?", (incident_id,))
        if inc_rows:
            inc_state = inc_rows[0]["state"]
            if inc_state in _TERMINAL_INCIDENT_STATES:
                conn.execute(
                    "UPDATE actions SET status = 'REJECTED', result = ? WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                    (f"incident already {inc_state}", action_id),
                )
                _record_audit(
                    conn,
                    actor=actor,
                    action=action_type,
                    target=target,
                    reason=f"incident state is {inc_state}",
                    outcome="rejected",
                    ts=ts,
                    in_tx=True,
                )
                return False
            if inc_state in _INFLIGHT_INCIDENT_STATES:
                _record_audit(
                    conn,
                    actor=actor,
                    action=action_type,
                    target=target,
                    reason=f"incident state is {inc_state}",
                    outcome="rejected",
                    ts=ts,
                    in_tx=True,
                )
                return False

        if action["expires_at"] is not None and ts >= float(action["expires_at"]):
            cur = conn.execute(
                "UPDATE actions SET status = 'EXPIRED', result = 'approval timed out' "
                "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                (action_id,),
            )
            if cur.rowcount == 1:
                _escalate_incident(conn, incident_id, ts, in_tx=True)
                _record_timeline(
                    conn,
                    incident_id,
                    f"Action {action_type} on {target} expired; incident escalated",
                    ts,
                    in_tx=True,
                )
                _record_audit(
                    conn,
                    actor=actor,
                    action=action_type,
                    target=target,
                    reason="approval expired before decision",
                    outcome="expired",
                    ts=ts,
                    in_tx=True,
                )
            return False

        if not isinstance(actions_cfg, Mapping) or action_type not in actions_cfg or target not in allowed_targets:
            conn.execute(
                "UPDATE actions SET status = 'REJECTED', result = 'failed policy re-check' "
                "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                (action_id,),
            )
            _escalate_incident(conn, incident_id, ts, in_tx=True)
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason="failed policy re-check",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            return False

        if not approve:
            cur = conn.execute(
                "UPDATE actions SET status = 'REJECTED', approved_by = ?, result = 'rejected by operator' "
                "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                (actor, action_id),
            )
            if cur.rowcount != 1:
                return False
            _escalate_incident(conn, incident_id, ts, in_tx=True)
            _record_timeline(conn, incident_id, f"Action {action_type} on {target} rejected by {actor}", ts, in_tx=True)
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason="rejected by operator",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            return True

        if not _is_autonomy_on(pol):
            _record_timeline(
                conn,
                incident_id,
                f"Approval for {action_type} on {target} blocked: autonomy=off",
                ts,
                in_tx=True,
            )
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason="autonomy kill switch is off",
                outcome="blocked",
                ts=ts,
                in_tx=True,
            )
            return False

        attempts = _count_actions(conn, incident_id, _ATTEMPT_STATUSES)
        if attempts >= max_attempts:
            conn.execute(
                "UPDATE actions SET status = 'REJECTED', result = ? "
                "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                (f"max_attempts_per_incident ({max_attempts}) reached", action_id),
            )
            _escalate_incident(conn, incident_id, ts, in_tx=True)
            _record_timeline(
                conn,
                incident_id,
                f"Action {action_type} on {target} rejected: max attempts ({max_attempts}) reached",
                ts,
                in_tx=True,
            )
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason=f"max_attempts_per_incident ({max_attempts}) reached",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            return False

        cur = conn.execute(
            "UPDATE actions SET status = 'APPROVED', approved_by = ? "
            "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
            (actor, action_id),
        )
        if cur.rowcount != 1:
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason="action already claimed",
                outcome="rejected",
                ts=ts,
                in_tx=True,
            )
            return False

        if inc_rows:
            _tx_update(conn, "incidents", incident_id, state="REMEDIATING")
        _record_timeline(conn, incident_id, f"Action {action_type} on {target} approved by {actor}", ts, in_tx=True)
        claimed_type = action_type
        claimed_target = target
        claimed_incident_id = incident_id
        should_execute = True

    if should_execute:
        _execute_action(
            conn,
            action_id=action_id,
            incident_id=claimed_incident_id,
            action_type=claimed_type,
            target=claimed_target,
            execute=execute,
            actor=actor,
            reason="approved by operator",
            ts=ts,
            policy=pol,
        )
    return True


def expire(conn: sqlite3.Connection, now: float, *, actor: str = "governance") -> list[int]:
    """Expire overdue AWAITING_APPROVAL actions and escalate their incidents."""
    ts = float(now)
    expired_ids: list[int] = []
    with _transaction(conn):
        rows = db.query(
            conn,
            "SELECT * FROM actions WHERE status = 'AWAITING_APPROVAL' AND expires_at IS NOT NULL AND expires_at <= ?",
            (ts,),
        )
        for row in rows:
            action_id = int(row["id"])
            incident_id = int(row["incident_id"])
            action_type = str(row["type"])
            target = str(row["target"])
            cur = conn.execute(
                "UPDATE actions SET status = 'EXPIRED', result = 'approval timed out' "
                "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                (action_id,),
            )
            if cur.rowcount != 1:
                continue
            _escalate_incident(conn, incident_id, ts, in_tx=True)
            _record_timeline(
                conn,
                incident_id,
                f"Action {action_type} on {target} expired without decision; incident escalated",
                ts,
                in_tx=True,
            )
            _record_audit(
                conn,
                actor=actor,
                action=action_type,
                target=target,
                reason="approval timeout exceeded",
                outcome="expired",
                ts=ts,
                in_tx=True,
            )
            expired_ids.append(action_id)
    return expired_ids
