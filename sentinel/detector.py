"""Rolling Z-score anomaly detector and incident correlation."""

from collections import deque
import math
import sqlite3
import time
from typing import Any

from sentinel import db

BASELINE_WINDOW_S = 120.0
WARMUP_S = 60.0
CORRELATION_WINDOW_S = 60.0
Z_THRESHOLD = 3.0
CRITICAL_Z_THRESHOLD = 5.0
MONITORED_METRICS = ("p95", "error_rate", "cpu", "mem")
CRITICAL_EVENT_TYPES = frozenset({"die", "oom", "unhealthy"})
# Absolute limits: values this bad are breaches even during warm-up and are never learned as baseline.
HARD_LIMITS = {"error_rate": 0.10, "cpu": 90.0}
# Ignore z-score spikes below this absolute floor so trivial idle noise (e.g. cpu 2%->7.5%) does not page.
MIN_ABS_BY_METRIC = {"cpu": 50.0}
MIN_STD_BY_METRIC = {
    "p95": 0.01,
    "error_rate": 0.005,
    "cpu": 1.0,
    "mem": 1.0,
}


class Detector:
    """Tracks per-service rolling baselines, detects breaches, and correlates incidents."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        deps: dict[str, list[str]] | None = None,
    ) -> None:
        self.conn = conn
        self.deps = deps or {}
        self._first_ts: dict[tuple[str, str], float] = {}
        self._windows: dict[tuple[str, str], deque[tuple[float, float]]] = {}
        self._breaches: dict[tuple[str, str], deque[bool]] = {}
        self._was_open: set[str] = set()

    def _has_open_incident(self, service: str) -> bool:
        rows = db.query(
            self.conn,
            "SELECT 1 FROM incidents i "
            "WHERE i.state NOT IN ('RESOLVED', 'ESCALATED') "
            "AND (i.service = ? OR EXISTS ("
            "  SELECT 1 FROM alerts a WHERE a.incident_id = i.id AND a.service = ?"
            ")) LIMIT 1",
            (service, service),
        )
        return bool(rows)

    def baseline_p95(self, service: str) -> float | None:
        """Return the current or frozen p95 baseline mean for `service`, or None."""
        window = self._windows.get((service, "p95"))
        if not window:
            return None
        return sum(v for _, v in window) / len(window)

    def _are_related(self, svc_a: str, svc_b: str) -> bool:
        if svc_a == svc_b:
            return True
        adj: dict[str, set[str]] = {}
        for src, targets in self.deps.items():
            adj.setdefault(src, set()).update(targets)
            for dst in targets:
                adj.setdefault(dst, set()).add(src)
        visited = {svc_a}
        queue = deque([svc_a])
        while queue:
            cur = queue.popleft()
            for nxt in adj.get(cur, ()):
                if nxt == svc_b:
                    return True
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return False

    def _find_correlatable_incident(self, service: str, ts: float) -> sqlite3.Row | None:
        rows = db.query(
            self.conn,
            "SELECT id, state, severity, service, opened_at FROM incidents "
            "WHERE state NOT IN ('RESOLVED', 'ESCALATED') ORDER BY id DESC",
        )
        for row in rows:
            if row["service"] == service:
                return row
            linked = db.query(
                self.conn,
                "SELECT 1 FROM alerts WHERE incident_id = ? AND service = ? LIMIT 1",
                (row["id"], service),
            )
            if linked:
                return row
            if self._are_related(service, row["service"]) and abs(ts - float(row["opened_at"])) <= CORRELATION_WINDOW_S:
                return row
        return None

    def _record_alert(
        self,
        *,
        service: str,
        metric: str,
        value: float,
        baseline: float | None,
        z: float | None,
        severity: str,
        kind: str,
        summary: str,
        ts: float,
        new_incidents: list[int],
    ) -> None:
        existing = self._find_correlatable_incident(service, ts)
        if (
            existing is not None
            and existing["state"] in ("VERIFYING", "AWAITING_APPROVAL")
            and not db.query(
                self.conn,
                "SELECT 1 FROM alerts WHERE incident_id = ? AND metric = ? LIMIT 1",
                (existing["id"], metric),
            )
        ):
            # A new kind of anomaly must not be swallowed by an incident that has already been
            # diagnosed and is only verifying or waiting for a human: give it its own incident.
            existing = None
        if existing is not None:
            inc_id = int(existing["id"])
            if severity == "critical" and existing["severity"] != "critical":
                db.update(self.conn, "incidents", inc_id, severity="critical")
            timeline_event = f"Correlated alert on {service}: {summary}"
        else:
            inc_id = db.insert(
                self.conn,
                "incidents",
                state="OPEN",
                severity=severity,
                service=service,
                opened_at=ts,
                ai_available=1,
            )
            new_incidents.append(inc_id)
            timeline_event = f"Incident opened ({severity}) on {service}: {summary}"

        db.insert(
            self.conn,
            "alerts",
            incident_id=inc_id,
            service=service,
            metric=metric,
            value=value,
            baseline=baseline,
            z=z,
            ts=ts,
        )
        db.insert(
            self.conn,
            "evidence",
            incident_id=inc_id,
            kind=kind,
            content=f"{service} {summary}",
            ts=ts,
        )
        db.insert(
            self.conn,
            "timeline",
            incident_id=inc_id,
            event=timeline_event,
            ts=ts,
        )

    def observe(
        self,
        samples: list[dict[str, Any]],
        events: list[dict[str, Any]],
        now: float | None = None,
    ) -> list[int]:
        """Process samples and container events; return IDs of newly opened incidents."""
        if now is None:
            now = time.time()
        new_incidents: list[int] = []

        for ev in events:
            raw_type = str(ev.get("type") or "").strip().lower()
            if raw_type.startswith("health_status:"):
                raw_type = raw_type.split(":", 1)[1].strip()
            if raw_type not in CRITICAL_EVENT_TYPES:
                continue
            svc = str(ev.get("service") or "").strip()
            if not svc:
                continue
            ev_ts = float(ev.get("ts") if ev.get("ts") is not None else now)
            self._record_alert(
                service=svc,
                metric=f"event:{raw_type}",
                value=1.0,
                baseline=0.0,
                z=None,
                severity="critical",
                kind="event",
                summary=f"event={raw_type} at ts={ev_ts:.2f}",
                ts=ev_ts,
                new_incidents=new_incidents,
            )

        for sample in samples:
            svc = str(sample.get("service") or "").strip()
            if not svc:
                continue
            inc_open = self._has_open_incident(svc)
            if inc_open:
                self._was_open.add(svc)
            elif svc in self._was_open:
                self._was_open.remove(svc)
                for m in MONITORED_METRICS:
                    self._breaches.pop((svc, m), None)

            staged_windows: dict[tuple[str, str], tuple[deque[tuple[float, float]], float]] = {}
            for metric in MONITORED_METRICS:
                raw_val = sample.get(metric)
                if raw_val is None:
                    continue
                val = float(raw_val)
                if math.isnan(val) or math.isinf(val):
                    continue
                key = (svc, metric)

                first_ts = self._first_ts.get(key, now)
                window = self._windows.setdefault(key, deque())
                if not inc_open:
                    candidate = deque(
                        (ts, v) for ts, v in window if (now - ts) <= BASELINE_WINDOW_S
                    )
                    if not candidate:
                        first_ts = now
                else:
                    candidate = window

                breaches = self._breaches.setdefault(key, deque(maxlen=4))
                warmed_up = (now - first_ts) >= WARMUP_S and len(candidate) >= 3

                is_breach = False
                mean: float | None = None
                z: float | None = None
                if warmed_up:
                    vals = [v for _, v in candidate]
                    mean = sum(vals) / len(vals)
                    var = sum((v - mean) ** 2 for v in vals) / len(vals)
                    std = math.sqrt(var)
                    floor = max(MIN_STD_BY_METRIC.get(metric, 0.01), 0.1 * abs(mean))
                    eff_std = max(std, floor)
                    z = (val - mean) / eff_std
                    is_breach = z > Z_THRESHOLD and val >= MIN_ABS_BY_METRIC.get(metric, -math.inf)
                hard = val >= HARD_LIMITS.get(metric, math.inf)
                is_breach = is_breach or hard
                if warmed_up or hard:
                    breaches.append(is_breach)

                    if sum(breaches) >= 3:
                        severity = "critical" if hard or (z is not None and z >= CRITICAL_Z_THRESHOLD) else "warning"
                        if z is not None and mean is not None:
                            summary = f"{metric}={val:.4g} (baseline={mean:.4g}, z={z:.2f})"
                        else:
                            summary = f"{metric}={val:.4g} (hard limit {HARD_LIMITS[metric]:g})"
                        self._record_alert(
                            service=svc,
                            metric=metric,
                            value=val,
                            baseline=mean,
                            z=z,
                            severity=severity,
                            kind="metric",
                            summary=summary,
                            ts=now,
                            new_incidents=new_incidents,
                        )

                # Stage baseline updates; only commit if no incident is open after this poll.
                if not inc_open:
                    if not is_breach:
                        candidate.append((now, val))
                    staged_windows[key] = (candidate, first_ts)

            if self._has_open_incident(svc):
                self._was_open.add(svc)
            else:
                for key, (candidate, first_ts) in staged_windows.items():
                    self._windows[key] = candidate
                    self._first_ts[key] = first_ts

        return new_incidents
