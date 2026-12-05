"""Unit tests for sentinel.detector."""

import pytest

from sentinel import db
from sentinel.detector import Detector


def _sample(
    service: str = "api",
    *,
    p95: float = 0.1,
    error_rate: float = 0.0,
    rps: float = 10.0,
    cpu: float = 10.0,
    mem: float = 50.0,
    state: str = "running",
    health: str = "healthy",
) -> dict:
    return {
        "service": service,
        "p95": p95,
        "error_rate": error_rate,
        "rps": rps,
        "cpu": cpu,
        "mem": mem,
        "state": state,
        "health": health,
    }


def _warmup(det: Detector, start: float = 1000.0, services: tuple[str, ...] = ("api",)) -> float:
    t = start
    for i in range(13):
        t = start + i * 5.0
        assert det.observe([_sample(s) for s in services], [], now=t) == []
    return t


def test_warmup_suppresses_metric_alerts():
    """Metric spikes during the 1-minute warm-up do not raise alerts."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {"api": ["postgres"]})
        for i in range(11):
            t = 1000.0 + i * 5.0
            val = 5.0 if i >= 8 else 0.1
            assert det.observe([_sample("api", p95=val, cpu=60.0 if i >= 8 else 10.0)], [], now=t) == []
        assert db.query(conn, "SELECT * FROM incidents") == []
        assert db.query(conn, "SELECT * FROM alerts") == []
    finally:
        conn.close()


def test_jitter_within_20_percent_not_detected():
    """+/- 20% jitter around baseline does not trigger an incident."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {"api": ["postgres"]})
        t = _warmup(det, start=1000.0)
        for i in range(1, 11):
            factor = 1.2 if i % 2 else 0.8
            ids = det.observe(
                [
                    _sample(
                        "api",
                        p95=0.1 * factor,
                        cpu=10.0 * factor,
                        mem=50.0 * factor,
                    )
                ],
                [],
                now=t + i * 5.0,
            )
            assert ids == []
        assert db.query(conn, "SELECT * FROM incidents") == []
        assert db.query(conn, "SELECT * FROM alerts") == []
    finally:
        conn.close()


def test_spike_3_of_4_opens_incident_and_writes_tables():
    """Z > 3 on 3 of the last 4 samples opens an incident with alerts, evidence, and timeline."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {"api": ["postgres"]})
        t = _warmup(det, start=1000.0)

        assert det.observe([_sample("api", p95=2.5)], [], now=t + 5.0) == []
        assert det.observe([_sample("api", p95=2.5)], [], now=t + 10.0) == []
        assert det.observe([_sample("api", p95=0.1)], [], now=t + 15.0) == []

        new_ids = det.observe([_sample("api", p95=2.5)], [], now=t + 20.0)
        assert len(new_ids) == 1

        incidents = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (new_ids[0],))
        assert len(incidents) == 1
        assert incidents[0]["state"] == "OPEN"
        assert incidents[0]["severity"] == "critical"
        assert incidents[0]["service"] == "api"

        alerts = db.query(conn, "SELECT * FROM alerts WHERE incident_id = ?", (new_ids[0],))
        assert len(alerts) == 1
        assert alerts[0]["metric"] == "p95"
        assert alerts[0]["z"] > 3.0

        evidence = db.query(conn, "SELECT * FROM evidence WHERE incident_id = ?", (new_ids[0],))
        assert len(evidence) == 1
        assert evidence[0]["kind"] == "metric"

        timeline = db.query(conn, "SELECT * FROM timeline WHERE incident_id = ?", (new_ids[0],))
        assert len(timeline) == 1
    finally:
        conn.close()


def test_warning_then_critical_by_z_size():
    """Moderate Z (3 < z < 5) opens a warning incident; larger Z upgrades it to critical."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {})
        t = _warmup(det, start=1000.0)

        # Baseline p95=0.1 -> floor std=0.01; p95=0.135 -> z=3.5 (warning).
        assert det.observe([_sample("api", p95=0.135)], [], now=t + 5.0) == []
        assert det.observe([_sample("api", p95=0.135)], [], now=t + 10.0) == []
        ids = det.observe([_sample("api", p95=0.135)], [], now=t + 15.0)
        assert len(ids) == 1
        inc = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (ids[0],))[0]
        assert inc["severity"] == "warning"

        # Larger spike p95=0.5 -> z=40 (critical) correlates and upgrades severity.
        assert det.observe([_sample("api", p95=0.5)], [], now=t + 20.0) == []
        inc = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (ids[0],))[0]
        assert inc["severity"] == "critical"
    finally:
        conn.close()


def test_error_rate_spike_from_zero_baseline():
    """An error_rate jump from constant 0.0 baseline to 0.5 triggers a critical alert."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {})
        t = _warmup(det, start=1000.0)

        assert det.observe([_sample("api", error_rate=0.5)], [], now=t + 5.0) == []
        assert det.observe([_sample("api", error_rate=0.5)], [], now=t + 10.0) == []
        ids = det.observe([_sample("api", error_rate=0.5)], [], now=t + 15.0)
        assert len(ids) == 1
        inc = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (ids[0],))[0]
        assert inc["severity"] == "critical"
    finally:
        conn.close()


@pytest.mark.parametrize("event_type", ["die", "oom", "unhealthy"])
def test_critical_events_open_immediately(event_type):
    """die, oom, and unhealthy events immediately open a critical incident."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {"api": ["postgres"]})
        ids = det.observe(
            [],
            [{"service": "api", "type": event_type, "ts": 1000.0}],
            now=1000.0,
        )
        assert len(ids) == 1
        inc = db.query(conn, "SELECT * FROM incidents WHERE id = ?", (ids[0],))[0]
        assert inc["severity"] == "critical"
        assert inc["state"] == "OPEN"
        ev = db.query(conn, "SELECT * FROM evidence WHERE incident_id = ?", (ids[0],))
        assert len(ev) == 1
        assert ev[0]["kind"] == "event"
    finally:
        conn.close()


def test_related_alerts_correlate_within_60s_and_separate_after_60s():
    """Alerts on a service or its dependency within 60 s share one incident; ongoing faults stay in one incident."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {"api": ["postgres"], "worker": ["postgres"]})
        ids1 = det.observe(
            [],
            [{"service": "postgres", "type": "die", "ts": 1000.0}],
            now=1000.0,
        )
        assert len(ids1) == 1

        # Dependent service 'api' alerts 20 s later -> joins incident 1.
        ids2 = det.observe(
            [],
            [{"service": "api", "type": "unhealthy", "ts": 1020.0}],
            now=1020.0,
        )
        assert ids2 == []

        # Same ongoing fault on 'postgres' > 60 s later still joins incident 1.
        ids_same = det.observe(
            [],
            [{"service": "postgres", "type": "oom", "ts": 1070.0}],
            now=1070.0,
        )
        assert ids_same == []

        alerts = db.query(conn, "SELECT * FROM alerts ORDER BY id")
        assert len(alerts) == 3
        assert all(a["incident_id"] == ids1[0] for a in alerts)

        # Uncorrelated dependent service 'worker' beyond 60 s window -> opens a new incident.
        ids3 = det.observe(
            [],
            [{"service": "worker", "type": "unhealthy", "ts": 1070.0}],
            now=1070.0,
        )
        assert len(ids3) == 1
        assert ids3[0] != ids1[0]
    finally:
        conn.close()


def test_baseline_frozen_while_incident_open():
    """Sustained outage creates one incident and keeps the baseline frozen while active."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {})
        t = _warmup(det, start=1000.0)
        assert det.baseline_p95("api") == pytest.approx(0.1)

        inc_ids = det.observe(
            [],
            [{"service": "api", "type": "unhealthy", "ts": t + 5.0}],
            now=t + 5.0,
        )
        assert len(inc_ids) == 1

        # Feed high p95 values for > 2 minutes while the incident remains OPEN.
        for i in range(1, 30):
            assert det.observe([_sample("api", p95=5.0)], [], now=t + 5.0 + i * 5.0) == []

        incidents = db.query(conn, "SELECT * FROM incidents")
        assert len(incidents) == 1
        assert det.baseline_p95("api") == pytest.approx(0.1)
    finally:
        conn.close()


def test_detector_tolerates_none_and_baseline_p95():
    """Missing Prometheus metrics (None) are skipped without polluting baselines."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {})
        assert det.baseline_p95("api") is None
        for i in range(15):
            t = 1000.0 + i * 5.0
            assert det.observe(
                [_sample("api", p95=None, error_rate=None, rps=None, cpu=10.0, mem=50.0)],
                [],
                now=t,
            ) == []
        assert det.baseline_p95("api") is None
    finally:
        conn.close()


def test_two_minute_eviction_and_opening_poll_freeze():
    """Strict 2-min eviction runs outside freeze; opening poll freezes all metrics and correlated services."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {"api": ["postgres"]})
        # Feed 3 samples (<= 12) at t=1000..1010 with p95=0.1, then jump 130s later (> 2 min).
        for i in range(3):
            det.observe([_sample("api", p95=0.1)], [], now=1000.0 + i * 5.0)
        # All 3 samples at 1000..1010 are > 120s old at 1135.0 -> evicted; new sample 0.4 becomes baseline.
        det.observe([_sample("api", p95=0.4)], [], now=1135.0)
        assert det.baseline_p95("api") == pytest.approx(0.4)

        # Fresh detector: warm up api and postgres, open incident via cpu spike on api,
        # and verify earlier metric (p95) is NOT updated on the opening poll.
        conn2 = db.connect(":memory:")
        try:
            det2 = Detector(conn2, {"api": ["postgres"]})
            t = _warmup(det2, start=2000.0, services=("api", "postgres"))
            assert det2.observe([_sample("api", cpu=90.0), _sample("postgres")], [], now=t + 5.0) == []
            assert det2.observe([_sample("api", cpu=90.0), _sample("postgres")], [], now=t + 10.0) == []
            # Opening poll: p95=0.12 is non-breaching (z=2.0 <= 3.0) while cpu=90 opens incident;
            # the opening-poll freeze prevents p95=0.12 from updating api's baseline.
            ids = det2.observe(
                [_sample("api", p95=0.12, cpu=90.0), _sample("postgres", p95=0.1)],
                [],
                now=t + 15.0,
            )
            assert len(ids) == 1
            assert det2.baseline_p95("api") == pytest.approx(0.1)

            # Correlate postgres into api's incident; postgres's baseline freezes from that correlating poll too.
            assert det2.observe([_sample("postgres", p95=0.1, cpu=90.0)], [], now=t + 20.0) == []
            assert det2.observe([_sample("postgres", p95=0.1, cpu=90.0)], [], now=t + 25.0) == []
            assert det2.observe([_sample("postgres", p95=0.12, cpu=90.0)], [], now=t + 30.0) == []
            assert det2.observe([_sample("postgres", p95=0.12, cpu=10.0)], [], now=t + 35.0) == []
            assert det2.baseline_p95("postgres") == pytest.approx(0.1)
            assert len(db.query(conn2, "SELECT * FROM incidents")) == 1
        finally:
            conn2.close()
    finally:
        conn.close()


@pytest.mark.parametrize("state", ["VERIFYING", "AWAITING_APPROVAL"])
def test_new_kind_of_alert_is_not_swallowed_by_diagnosed_incident(state):
    """A new anomaly type on a service whose incident is verifying/awaiting approval opens its own incident."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {})
        first = det.observe([], [{"service": "api", "type": "die", "ts": 1000.0}], now=1000.0)
        assert len(first) == 1
        db.update(conn, "incidents", first[0], state=state)

        # The same signal again belongs to the incident being handled.
        assert det.observe([], [{"service": "api", "type": "die", "ts": 1010.0}], now=1010.0) == []

        # A different signal (e.g. a CPU burn while a rollback waits for approval) gets a fresh incident.
        second = det.observe([], [{"service": "api", "type": "oom", "ts": 1020.0}], now=1020.0)
        assert len(second) == 1 and second[0] != first[0]

        # Follow-up alerts join the newest open incident instead of opening more.
        assert det.observe([], [{"service": "api", "type": "unhealthy", "ts": 1025.0}], now=1025.0) == []
        rows = db.query(conn, "SELECT incident_id, metric FROM alerts ORDER BY id")
        assert [r["incident_id"] for r in rows] == [first[0], first[0], second[0], second[0]]
    finally:
        conn.close()


def test_hard_limit_breach_alerts_during_warmup_and_is_not_learned():
    """A fault injected right after start (error_rate 50 %) is detected even before the baseline is warm."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {})
        assert det.observe([_sample("api", error_rate=0.5)], [], now=1000.0) == []
        assert det.observe([_sample("api", error_rate=0.5)], [], now=1005.0) == []
        ids = det.observe([_sample("api", error_rate=0.5)], [], now=1010.0)
        assert len(ids) == 1
        assert db.query(conn, "SELECT metric FROM alerts")[0]["metric"] == "error_rate"
        assert db.query(conn, "SELECT severity FROM incidents WHERE id = ?", (ids[0],))[0]["severity"] == "critical"
        assert all(v < 0.1 for _, v in det._windows.get(("api", "error_rate"), []))
    finally:
        conn.close()


def test_cpu_z_breach_respects_min_abs_floor_and_hard_limit():
    """CPU z-breach at 7.5% (2% baseline) does not alert, while >= 50% z-breach and 95% hard limit do."""
    conn = db.connect(":memory:")
    try:
        det = Detector(conn, {})
        t = 1000.0
        for i in range(13):
            t = 1000.0 + i * 5.0
            assert det.observe([_sample("api", cpu=2.0)], [], now=t) == []

        # z = (7.5 - 2.0) / 1.0 = 5.5 > 3.0, but 7.5 < 50.0 -> suppressed.
        for i in range(1, 5):
            assert det.observe([_sample("api", cpu=7.5)], [], now=t + i * 5.0) == []
        assert db.query(conn, "SELECT * FROM incidents") == []

        # z-breach >= 50.0 opens an incident.
        t_hi = t + 25.0
        assert det.observe([_sample("api", cpu=55.0)], [], now=t_hi) == []
        assert det.observe([_sample("api", cpu=55.0)], [], now=t_hi + 5.0) == []
        ids = det.observe([_sample("api", cpu=55.0)], [], now=t_hi + 10.0)
        assert len(ids) == 1
        assert db.query(conn, "SELECT metric FROM alerts WHERE incident_id = ?", (ids[0],))[0]["metric"] == "cpu"
    finally:
        conn.close()

    # Hard limit at 95% alerts even without warm-up.
    conn2 = db.connect(":memory:")
    try:
        det2 = Detector(conn2, {})
        assert det2.observe([_sample("api", cpu=95.0)], [], now=1000.0) == []
        assert det2.observe([_sample("api", cpu=95.0)], [], now=1005.0) == []
        ids2 = det2.observe([_sample("api", cpu=95.0)], [], now=1010.0)
        assert len(ids2) == 1
        assert db.query(conn2, "SELECT severity FROM incidents WHERE id = ?", (ids2[0],))[0]["severity"] == "critical"
    finally:
        conn2.close()
