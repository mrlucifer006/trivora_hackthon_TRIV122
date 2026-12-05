"""Post-action recovery verification and fallback/escalation logic for Sentinel."""

from __future__ import annotations

import inspect
import json
import math
import sqlite3
import time
from collections.abc import Callable, Mapping
from typing import Any

from sentinel import db, governance

_ATTEMPT_STATUSES = ("APPROVED", "EXECUTED", "FAILED", "VERIFIED")
_BAD_HEALTH = frozenset({"unhealthy", "starting", "dead", "exited", "down", "error", "failed", "false"})
_GOOD_HEALTH = frozenset({"healthy", "ok", "true", "none", "running"})
P95_ABS_SLACK_S = 0.025
CPU_LIMIT = 90.0  # same hard limit as detector.HARD_LIMITS: a still-burning CPU is not recovered


def _finite_float(val: Any) -> float | None:
    """Convert value to a finite float, returning None for missing, bool, or non-finite values."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _fetch_sample(get_sample: Callable[..., Any], service: str) -> dict[str, Any] | None:
    """Call get_sample (0-arg or 1-arg) and extract the dict for target service."""
    sig = inspect.signature(get_sample)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and p.default is inspect.Parameter.empty
    ]
    raw = get_sample(service) if positional else get_sample()

    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, Mapping) and item.get("service") == service:
                return dict(item)
        return None
    if isinstance(raw, Mapping):
        if raw.get("service") is not None and raw.get("service") != service:
            return None
        return dict(raw)
    return None


def _baseline_p95(baseline: Any, service: str) -> float | None:
    """Extract numeric baseline p95 latency from a float or mapping, or None when unavailable."""
    if baseline is None:
        return None
    if isinstance(baseline, (int, float)) and not isinstance(baseline, bool):
        return _finite_float(baseline)
    if isinstance(baseline, Mapping):
        if "p95" in baseline:
            return _finite_float(baseline["p95"])
        nested = baseline.get(service)
        if isinstance(nested, Mapping) and "p95" in nested:
            return _finite_float(nested["p95"])
    return None


def _is_health_ok(sample: Mapping[str, Any] | None) -> bool:
    """Return True when container state and health check indicate healthy operation."""
    if not sample:
        return False
    if "state" in sample and sample["state"] is not None:
        if str(sample["state"]).strip().lower() != "running":
            return False
    if "health" in sample and sample["health"] is not None:
        health = sample["health"]
        if isinstance(health, bool):
            return health
        health_str = str(health).strip().lower()
        if health_str in _BAD_HEALTH:
            return False
        if health_str not in _GOOD_HEALTH:
            return False
    return True


def _is_starting(sample: Mapping[str, Any] | None) -> bool:
    """Return True when sample is running and unhealthy only because health == 'starting'."""
    if not sample:
        return False
    return str(sample.get("state")).strip().lower() == "running" and str(sample.get("health")).strip().lower() == "starting"


def _sample_passes(sample: Mapping[str, Any] | None, baseline_p95: float | None) -> bool:
    """Check health, error_rate < 2% (skipped for non-HTTP services), cpu < 90 %, and (when baseline_p95 is known) p95 <= max(1.3x baseline, baseline + 25 ms)."""
    if not _is_health_ok(sample):
        return False
    assert sample is not None

    error_rate = _finite_float(sample.get("error_rate"))
    if error_rate is None:
        if sample.get("http") is not False:  # missing HTTP metrics fail, unless the service has none by design
            return False
    elif error_rate >= 0.02:
        return False

    cpu = _finite_float(sample.get("cpu"))
    if sample.get("backend") == "k8s" and sample.get("http") and (
        cpu is None or not sample.get("pods") or any(_finite_float(p.get("cpu")) is None for p in sample["pods"])
    ):
        return False
    if cpu is not None and cpu >= CPU_LIMIT:
        return False

    if baseline_p95 is not None:
        p95 = _finite_float(sample.get("p95"))
        if p95 is None:
            return False
        # Absolute slack: a baseline learned under near-zero traffic (~10 ms) must not fail a healthy service.
        if p95 > max(1.3 * baseline_p95, baseline_p95 + P95_ABS_SLACK_S):
            return False

    return True


def next_action(
    conn: sqlite3.Connection,
    incident_id: int,
    *,
    policy: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> str | None:
    """Recommend the next untried allowlisted action, or escalate the incident and return None."""
    ts = time.time() if now is None else float(now)
    pol = policy if policy is not None else governance.load_policy()
    max_attempts = int(pol.get("max_attempts_per_incident", 2))
    actions_cfg = pol.get("actions", {})

    with db.transaction(conn):
        inc_rows = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (incident_id,))
        if not inc_rows:
            return None
        incident = inc_rows[0]
        if incident["state"] in ("RESOLVED", "ESCALATED"):
            return None
        service = str(incident["service"])

        action_rows = db.query(conn, "SELECT type, status FROM actions WHERE incident_id = ?", (incident_id,))
        attempts = sum(1 for row in action_rows if row["status"] in _ATTEMPT_STATUSES)
        tried_types = {str(row["type"]) for row in action_rows}

        candidate: str | None = None
        if attempts < max_attempts and isinstance(actions_cfg, Mapping):
            for action_name in actions_cfg:
                if action_name in tried_types:
                    continue
                if action_name == "rollback_deployment" and (
                    service != "api"
                    or not db.query(
                        conn,
                        "SELECT 1 FROM evidence WHERE incident_id = ? AND content LIKE '%image tag changed%' LIMIT 1",
                        (incident_id,),
                    )
                ):
                    continue  # nothing to roll back without a recorded image change
                candidate = str(action_name)
                break

        if candidate is None:
            mttr_s = max(0.0, ts - float(incident["opened_at"]))
            db.tx_update(conn, "incidents", incident_id, state="ESCALATED", resolved_at=ts, mttr_s=mttr_s)
            db.tx_insert(
                conn,
                "timeline",
                incident_id=incident_id,
                event="Incident escalated: no remaining actions or attempt limit reached",
                ts=ts,
            )
            return None

    return candidate


def handle_failure(
    conn: sqlite3.Connection,
    incident_id: int,
    *,
    policy: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> str | None:
    """Route a failed execution or verification through next-action fallback or escalation."""
    ts = time.time() if now is None else float(now)
    nxt = next_action(conn, incident_id, policy=policy, now=ts)
    if nxt is not None:
        with db.transaction(conn):
            inc_rows = db.query(conn, "SELECT state FROM incidents WHERE id = ?", (incident_id,))
            if inc_rows and inc_rows[0]["state"] in ("VERIFYING", "REMEDIATING"):
                db.tx_update(conn, "incidents", incident_id, state="INVESTIGATING")
            db.tx_insert(
                conn,
                "timeline",
                incident_id=incident_id,
                event=f"Recommended next allowlisted action: {nxt}",
                ts=ts,
            )
    return nxt


def verify(
    conn: sqlite3.Connection,
    action_id: int,
    get_sample: Callable[..., Any],
    baseline: Any,
    sleep: Callable[[float], Any] = time.sleep,
    *,
    window_s: float = 30.0,
    poll_interval_s: float = 5.0,
    readiness_timeout_s: float = 30.0,
    settle_s: float = 15.0,
    now_fn: Callable[[], float] = time.time,
) -> bool:
    """Verify post-action service recovery over a 30 s healthy window and update incident state."""
    action_rows = db.query(conn, "SELECT * FROM actions WHERE id = ?", (action_id,))
    if not action_rows:
        raise ValueError(f"Unknown action_id: {action_id}")
    action = action_rows[0]
    if action["status"] != "EXECUTED":
        raise ValueError(f"Action {action_id} has status {action['status']}, expected EXECUTED")
    incident_id = int(action["incident_id"])

    inc_rows = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (incident_id,))
    if not inc_rows:
        raise ValueError(f"Unknown incident_id: {incident_id}")
    incident = inc_rows[0]

    service = str(action["target"] or incident["service"])
    base_p95 = _baseline_p95(baseline, service)

    first_sample = _fetch_sample(get_sample, service)
    waited = 0.0
    while not _is_health_ok(first_sample) and waited < readiness_timeout_s and poll_interval_s > 0:
        sleep(poll_interval_s)
        waited += poll_interval_s
        first_sample = _fetch_sample(get_sample, service)

    before_data = {"baseline": baseline, "initial": first_sample}
    last_sample = first_sample

    if not _is_health_ok(first_sample):
        passed = False
    else:
        settled = 0.0
        while not _sample_passes(last_sample, base_p95) and settled < settle_s and poll_interval_s > 0:
            sleep(poll_interval_s)
            settled += poll_interval_s
            last_sample = _fetch_sample(get_sample, service)
            if not _is_health_ok(last_sample) and not _is_starting(last_sample):
                break

        passed = _sample_passes(last_sample, base_p95)
        steps = max(1, int(round(window_s / poll_interval_s))) if poll_interval_s > 0 else 1
        for _ in range(steps):
            if not passed:
                break
            sleep(poll_interval_s)
            sample = _fetch_sample(get_sample, service)
            last_sample = sample
            if not _sample_passes(sample, base_p95):
                passed = False
                break

    ts = float(now_fn())
    mttr_s = max(0.0, ts - float(incident["opened_at"]))

    with db.transaction(conn):
        db.tx_insert(
            conn,
            "verifications",
            action_id=action_id,
            passed=1 if passed else 0,
            before_json=json.dumps(before_data),
            after_json=json.dumps(last_sample),
        )

        if passed:
            db.tx_update(conn, "actions", action_id, status="VERIFIED")
            db.tx_update(conn, "incidents", incident_id, state="RESOLVED", resolved_at=ts, mttr_s=mttr_s)
            db.tx_insert(
                conn,
                "timeline",
                incident_id=incident_id,
                event=f"Verification passed for {action['type']} on {action['target']}; incident RESOLVED (MTTR={mttr_s:.2f}s)",
                ts=ts,
            )
            db.tx_insert(
                conn,
                "audit",
                actor="verifier",
                action=str(action["type"]),
                target=str(action["target"]),
                reason="post-action verification passed",
                outcome="verified",
                ts=ts,
            )
            return True

        db.tx_update(conn, "actions", action_id, status="FAILED")
        db.tx_insert(
            conn,
            "timeline",
            incident_id=incident_id,
            event=f"Verification failed for {action['type']} on {action['target']}",
            ts=ts,
        )
        db.tx_insert(
            conn,
            "audit",
            actor="verifier",
            action=str(action["type"]),
            target=str(action["target"]),
            reason="post-action verification failed",
            outcome="failed",
            ts=ts,
        )

    handle_failure(conn, incident_id, now=ts)
    return False
