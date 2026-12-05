"""Unit tests for scripts/eval.py scoring and timing guarantees."""

from __future__ import annotations

import importlib.util
from pathlib import Path

EVAL_PATH = Path(__file__).resolve().parents[2] / "scripts" / "eval.py"


def _load_eval_module():
    spec = importlib.util.spec_from_file_location("sentinel_eval_script", EVAL_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_eval_f1_stays_autonomous_and_requires_verified_expected_action(monkeypatch):
    """F1 must not auto-approve AWAITING_APPROVAL and must require a passing verification for restart_container."""
    mod = _load_eval_module()

    monkeypatch.setattr(mod, "ensure_clean_api_v1", lambda _url: None)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    decide_calls = []
    monkeypatch.setattr(mod, "decide_action", lambda *args: decide_calls.append(args))

    # Case 1: F1 incident stuck at AWAITING_APPROVAL -> evaluator does NOT auto-approve; times out / fails
    seq = iter(
        [
            [],  # settle check
            [],  # prev_max_id
            [{"id": 1, "state": "AWAITING_APPROVAL", "mttr_s": None}],
            [{"id": 1, "state": "RESOLVED", "mttr_s": 12.0}],
        ]
    )
    monkeypatch.setattr(mod, "get_incidents", lambda _url: next(seq))
    monkeypatch.setattr(mod, "http_json", lambda *args, **kwargs: {"status": "cpu_fault_started"})
    monkeypatch.setattr(
        mod,
        "fetch_incident_details",
        lambda _url, _id: {
            "incident": {"id": 1, "state": "RESOLVED", "opened_at": 100.0, "mttr_s": 12.0, "ai_available": 1},
            "diagnosis": {"root_cause": "CPU burn", "citations_valid": 1},
            "debate": [],
            "actions": [{"id": 10, "type": "restart_container", "status": "VERIFIED"}],
            "verifications": [],  # missing verification row!
        },
    )

    res = mod.run_single(
        run_idx=1,
        fault="F1",
        sentinel_url="http://sentinel:8080",
        api_url="http://api:8000",
        token="tok",
        baseline_wait_s=0.0,
        timeout_s=10.0,
    )
    assert decide_calls == []
    assert res["auto_approved"] is False
    assert res["recovery_verified"] is False


def test_eval_f2_timestamps_before_deploy_and_verifies_rollback(monkeypatch):
    """F2 records fault_ts before deploy_api_tag, auto-approves, and requires VERIFIED rollback_deployment."""
    mod = _load_eval_module()

    events = []
    clock = [100.0]

    def fake_time():
        return clock[0]

    def fake_deploy(_url, tag):
        events.append(("deploy", tag, clock[0]))
        clock[0] += 15.0

    monkeypatch.setattr(mod.time, "time", fake_time)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mod, "ensure_clean_api_v1", lambda _url: None)
    monkeypatch.setattr(mod, "deploy_api_tag", fake_deploy)

    decide_calls = []
    monkeypatch.setattr(mod, "decide_action", lambda *args: decide_calls.append(args))

    seq = iter(
        [
            [],  # settle check
            [],  # prev_max_id
            [{"id": 2, "state": "AWAITING_APPROVAL", "pending_action_id": 20}],
            [{"id": 2, "state": "RESOLVED", "mttr_s": 45.0}],
        ]
    )
    monkeypatch.setattr(mod, "get_incidents", lambda _url: next(seq))
    monkeypatch.setattr(
        mod,
        "fetch_incident_details",
        lambda _url, _id: {
            "incident": {"id": 2, "state": "RESOLVED", "opened_at": 105.0, "mttr_s": 45.0, "ai_available": 1},
            "diagnosis": {"root_cause": "Bad deploy v2", "citations_valid": 1},
            "debate": [{"turn": 1, "agent": "Detective", "ts": 120.0}],
            "actions": [{"id": 20, "type": "rollback_deployment", "status": "VERIFIED"}],
            "verifications": [{"action_id": 20, "passed": True}],
        },
    )

    res = mod.run_single(
        run_idx=1,
        fault="F2",
        sentinel_url="http://sentinel:8080",
        api_url="http://api:8000",
        token="tok",
        baseline_wait_s=0.0,
        timeout_s=10.0,
    )
    assert events == [("deploy", "v2", 100.0)]
    assert res["time_to_detect_s"] == 5.0  # 105.0 - 100.0 (fault_ts captured before 15s deploy wait)
    assert len(decide_calls) == 1
    assert decide_calls[0][1:] == (20, True, "tok")
    assert res["auto_approved"] is True
    assert res["recovery_verified"] is True
