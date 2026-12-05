"""Unit tests for sentinel.rca."""

import json
import logging
import time

import pytest

from sentinel import db, rca


def _open_incident(conn, service="api"):
    return db.insert(
        conn,
        "incidents",
        state="OPEN",
        severity="critical",
        service=service,
        opened_at=time.time(),
        ai_available=1,
    )


def test_redact_removes_secrets_and_preserves_metrics():
    raw = (
        "user=alice@example.com "
        "db=postgresql://postgres:superpass@postgres:5432/sentinel "
        "jwt=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig123 "
        "Authorization: Bearer tok_abc123 "
        "SENTINEL_TOKEN=mysecretvalue "
        "password=hunter2 "
        "api_key=sk-1234567890abcdef1234 "
        "url=http://api:8000/work cpu=98.2% p95=2.4s"
    )
    cleaned = rca.redact(raw)

    assert "alice@example.com" not in cleaned
    assert "superpass" not in cleaned
    assert "postgresql://" not in cleaned
    assert "eyJhbGciOi" not in cleaned
    assert "tok_abc123" not in cleaned
    assert "mysecretvalue" not in cleaned
    assert "hunter2" not in cleaned
    assert "sk-1234567890abcdef1234" not in cleaned
    assert "http://api:8000/work" in cleaned
    assert "cpu=98.2%" in cleaned
    assert "p95=2.4s" in cleaned


def test_diagnose_f1_agreement_gives_consensus():
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [
            {"id": "E1", "kind": "metric", "content": "service=api cpu=98.2% p95=2.45s z=5.4"},
            {"id": "E2", "kind": "log", "content": "burn_worker node=work_cpu high load"},
        ]
        calls = []

        def mock_llm(system, prompt, schema, num_predict, timeout):
            calls.append((system, prompt, num_predict))
            if len(calls) == 1:
                return json.dumps(
                    {
                        "root_cause": "CPU saturation in api raising request latency",
                        "confidence": 0.92,
                        "claims": [
                            {
                                "text": 'CPU and latency spiked: "cpu=98.2% p95=2.45s"',
                                "evidence_ids": ["E1"],
                            }
                        ],
                        "recommended_action": "restart_container",
                    }
                )
            return json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "restart_container",
                }
            )

        result = rca.diagnose(conn, inc_id, evidence, llm=mock_llm)

        assert len(calls) == 2
        assert calls[0][2] == 400
        assert calls[1][2] == 600
        assert "2 short sentences" in calls[1][0]
        assert "CPU saturation" in result["root_cause"]
        assert result["consensus"] is True
        assert result["citations_valid"] is True
        assert result["ai_available"] is True
        assert result["recommended_action"] == "restart_container"

        debate_rows = db.query(conn, "SELECT * FROM debate WHERE incident_id = ? ORDER BY turn", (inc_id,))
        assert [(r["turn"], r["agent"]) for r in debate_rows] == [(1, "Detective"), (2, "Critic")]

        diag_rows = db.query(conn, "SELECT * FROM diagnosis WHERE incident_id = ?", (inc_id,))
        assert len(diag_rows) == 1
        assert diag_rows[0]["consensus"] == 1
        assert diag_rows[0]["citations_valid"] == 1
    finally:
        conn.close()


def test_diagnose_object_then_revise_consensus_and_unresolved():
    conn = db.connect(":memory:")
    try:
        inc1 = _open_incident(conn)
        evidence = [
            {"id": "E1", "kind": "metric", "content": "service=api error_rate=0.50"},
            {"id": "E2", "kind": "image", "content": "api image changed api:v1 -> api:v2"},
        ]

        # Case 1: Detective revises to match Critic's suggested_action -> consensus=True
        turns_agree = [
            json.dumps(
                {
                    "root_cause": "Transient api errors",
                    "confidence": 0.7,
                    "claims": [{"text": 'Error rate jumped: "error_rate=0.50"', "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "verdict": "object",
                    "objections": [
                        {"text": 'Errors followed image change "api:v1 -> api:v2"', "evidence_ids": ["E2"]}
                    ],
                    "suggested_action": "rollback_deployment",
                }
            ),
            json.dumps(
                {
                    "root_cause": "Bad deployment api:v2 causing 50% errors",
                    "confidence": 0.9,
                    "claims": [
                        {"text": 'Errors followed "api:v1 -> api:v2"', "evidence_ids": ["E2"]},
                        {"text": 'Error rate "error_rate=0.50"', "evidence_ids": ["E1"]},
                    ],
                    "recommended_action": "rollback_deployment",
                }
            ),
        ]
        res1 = rca.diagnose(conn, inc1, evidence, llm=lambda *_: turns_agree.pop(0))
        assert res1["consensus"] is True
        assert res1["recommended_action"] == "rollback_deployment"
        assert len(db.query(conn, "SELECT * FROM debate WHERE incident_id = ?", (inc1,))) == 3

        # Case 2: Detective refuses Critic's suggested_action -> consensus=False
        inc2 = _open_incident(conn)
        turns_disagree = [
            json.dumps(
                {
                    "root_cause": "Transient api errors",
                    "confidence": 0.7,
                    "claims": [{"text": "High error rate", "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "verdict": "object",
                    "objections": [{"text": "Image changed to v2", "evidence_ids": ["E2"]}],
                    "suggested_action": "rollback_deployment",
                }
            ),
            json.dumps(
                {
                    "root_cause": "Still think restart works",
                    "confidence": 0.65,
                    "claims": [{"text": "High error rate", "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
        ]
        res2 = rca.diagnose(conn, inc2, evidence, llm=lambda *_: turns_disagree.pop(0))
        assert res2["consensus"] is False
        assert res2["recommended_action"] == "restart_container"
        assert len(db.query(conn, "SELECT * FROM debate WHERE incident_id = ?", (inc2,))) == 3
    finally:
        conn.close()


def test_diagnose_critic_timeout_keeps_detective_no_consensus():
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [{"id": "E1", "kind": "metric", "content": "cpu=97%"}]
        calls = 0

        def mock_llm(*_):
            nonlocal calls
            calls += 1
            if calls == 1:
                return json.dumps(
                    {
                        "root_cause": "CPU saturation",
                        "confidence": 0.85,
                        "claims": [{"text": 'CPU high "cpu=97%"', "evidence_ids": ["E1"]}],
                        "recommended_action": "restart_container",
                    }
                )
            raise TimeoutError("Critic timed out")

        res = rca.diagnose(conn, inc_id, evidence, llm=mock_llm)
        assert res["recommended_action"] == "restart_container"
        assert res["consensus"] is False
        assert res["ai_available"] is True
        assert len(db.query(conn, "SELECT * FROM debate WHERE incident_id = ?", (inc_id,))) == 1
    finally:
        conn.close()


def test_citation_validation_drops_invalid_id_and_bad_quote():
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [{"id": "E1", "kind": "metric", "content": "service=api cpu=98.2% p95=2.45s"}]

        def mock_llm(*args):
            if args[3] == 400:
                return json.dumps(
                    {
                        "root_cause": "CPU spike",
                        "confidence": 0.8,
                        "claims": [
                            {"text": 'Valid claim "cpu=98.2%"', "evidence_ids": ["E1"]},
                            {"text": "Nonexistent ID", "evidence_ids": ["E99"]},
                            {"text": 'Misquoted "disk array totally full"', "evidence_ids": ["E1"]},
                        ],
                        "recommended_action": "restart_container",
                    }
                )
            return json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "restart_container",
                }
            )

        res = rca.diagnose(conn, inc_id, evidence, llm=mock_llm)
        assert len(res["claims"]) == 1
        assert res["claims"][0]["evidence_ids"] == ["E1"]
        assert res["citations_valid"] is False
        assert res["consensus"] is False
        diag_row = db.query(conn, "SELECT consensus FROM diagnosis WHERE incident_id = ?", (inc_id,))[0]
        assert diag_row["consensus"] == 0
    finally:
        conn.close()


def test_invalid_citations_on_revision_prevents_consensus():
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [
            {"id": "E1", "kind": "metric", "content": "service=api error_rate=0.50"},
            {"id": "E2", "kind": "image", "content": "api image changed api:v1 -> api:v2"},
        ]
        turns = [
            json.dumps(
                {
                    "root_cause": "Transient errors",
                    "confidence": 0.7,
                    "claims": [{"text": 'Error rate "error_rate=0.50"', "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "verdict": "object",
                    "objections": [{"text": 'Image changed "api:v1 -> api:v2"', "evidence_ids": ["E2"]}],
                    "suggested_action": "rollback_deployment",
                }
            ),
            json.dumps(
                {
                    "root_cause": "Bad deployment",
                    "confidence": 0.9,
                    "claims": [
                        {"text": 'Image changed "api:v1 -> api:v2"', "evidence_ids": ["E2"]},
                        {"text": "Bogus citation", "evidence_ids": ["E99"]},
                    ],
                    "recommended_action": "rollback_deployment",
                }
            ),
        ]

        res = rca.diagnose(conn, inc_id, evidence, llm=lambda *_: turns.pop(0))
        assert res["recommended_action"] == "rollback_deployment"
        assert res["citations_valid"] is False
        assert res["consensus"] is False
    finally:
        conn.close()


def test_debate_deadline_enforced_when_critic_returns_late(monkeypatch):
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [{"id": "E1", "kind": "metric", "content": "service=api cpu=97%"}]
        clock = [100.0]
        monkeypatch.setattr(rca.time, "monotonic", lambda: clock[0])

        calls = 0

        def slow_critic_llm(*_):
            nonlocal calls
            calls += 1
            if calls == 1:
                clock[0] += 5.0
                return json.dumps(
                    {
                        "root_cause": "CPU saturation",
                        "confidence": 0.85,
                        "claims": [{"text": 'CPU high "cpu=97%"', "evidence_ids": ["E1"]}],
                        "recommended_action": "restart_container",
                    }
                )
            # Exceed the 60s debate deadline before returning Critic agreement
            clock[0] += 60.0
            return json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "restart_container",
                }
            )

        res = rca.diagnose(conn, inc_id, evidence, llm=slow_critic_llm)
        assert res["recommended_action"] == "restart_container"
        assert res["consensus"] is False
        assert res["ai_available"] is True
        debate_rows = db.query(conn, "SELECT * FROM debate WHERE incident_id = ?", (inc_id,))
        assert len(debate_rows) == 1
        assert debate_rows[0]["agent"] == "Detective"
    finally:
        conn.close()


def test_default_llm_enforces_deadline(monkeypatch):
    monkeypatch.delenv("ADAPTION_API_KEY", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    try:
        rca._default_llm("sys", "prompt", rca.DETECTIVE_SCHEMA, 10, 0.0)
        assert False, "Expected TimeoutError for non-positive timeout"
    except TimeoutError:
        pass

    clock = [10.0]
    monkeypatch.setattr(rca.time, "monotonic", lambda: clock[0])

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"message": {"content": "{}"}}

    def slow_post(*args, **kwargs):
        clock[0] += 2.0
        return FakeResp()

    monkeypatch.setattr(rca.httpx, "post", slow_post)
    try:
        rca._default_llm("sys", "prompt", rca.DETECTIVE_SCHEMA, 10, 1.0)
        assert False, "Expected TimeoutError when response finishes past deadline"
    except TimeoutError:
        pass


def test_default_llm_uses_host_ollama_defaults_and_disables_thinking(monkeypatch):
    monkeypatch.delenv("ADAPTION_API_KEY", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("OLLAMA_URL", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"message": {"content": '{"ok": true}'}}

    def fake_post(url, *, json, timeout):
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        return FakeResp()

    monkeypatch.setattr(rca.httpx, "post", fake_post)
    out = rca._default_llm("sys", "prompt", rca.DETECTIVE_SCHEMA, 123, 5.0)

    assert out == '{"ok": true}'
    assert captured["url"] == "http://host.docker.internal:11434/api/chat"
    assert captured["json"]["model"] == "qwen3.5:4b"
    assert captured["json"]["think"] is False
    assert captured["json"]["stream"] is False
    assert captured["json"]["format"] == rca.DETECTIVE_SCHEMA
    assert captured["json"]["options"]["num_predict"] == 123
    assert captured["timeout"] == pytest.approx(5.0, abs=0.5)


def test_rule_fallback_when_ollama_unavailable():
    conn = db.connect(":memory:")
    try:
        def down_llm(*_):
            raise ConnectionError("Ollama unreachable")

        # F1: high CPU -> restart_container
        inc_cpu = _open_incident(conn)
        res_cpu = rca.diagnose(
            conn,
            inc_cpu,
            [{"id": "E1", "kind": "metric", "content": "service=api cpu=99.1%"}],
            llm=down_llm,
        )
        assert res_cpu["ai_available"] is False
        assert res_cpu["consensus"] is False
        assert res_cpu["recommended_action"] == "restart_container"
        assert db.query(conn, "SELECT ai_available FROM incidents WHERE id = ?", (inc_cpu,))[0]["ai_available"] == 0

        # F2: error spike after image change -> rollback_deployment
        inc_img = _open_incident(conn)
        res_img = rca.diagnose(
            conn,
            inc_img,
            [
                {"id": "E1", "kind": "metric", "content": "error_rate=0.50 status=500"},
                {"id": "E2", "kind": "image", "content": "deployed api:v2"},
            ],
            llm=down_llm,
        )
        assert res_img["ai_available"] is False
        assert res_img["recommended_action"] == "rollback_deployment"

        # Crash event -> restart_container
        inc_crash = _open_incident(conn)
        res_crash = rca.diagnose(
            conn,
            inc_crash,
            [{"id": "E1", "kind": "event", "content": "container api die oom"}],
            llm=down_llm,
        )
        assert res_crash["ai_available"] is False
        assert res_crash["recommended_action"] == "restart_container"

        # Crash event accompanied by normal CPU/error snapshot -> crash diagnosis, not high CPU or rollback
        inc_oom_normal_cpu = _open_incident(conn)
        res_oom = rca.diagnose(
            conn,
            inc_oom_normal_cpu,
            [
                {"id": "E1", "kind": "metric", "content": "service=api cpu=14.2% mem=128mb error_rate=0.0"},
                {"id": "E2", "kind": "image", "content": "image=api:v1"},
                {"id": "E3", "kind": "event", "content": "api event=oom"},
            ],
            llm=down_llm,
        )
        assert res_oom["ai_available"] is False
        assert res_oom["recommended_action"] == "restart_container"
        assert "crash" in res_oom["root_cause"].lower()
        assert res_oom["claims"] == [{"text": res_oom["root_cause"], "evidence_ids": ["E3"]}]
    finally:
        conn.close()


def test_evidence_capped_at_15_and_turns_persisted_immediately():
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [{"id": f"E{i}", "kind": "log", "content": f"line {i}"} for i in range(1, 21)]
        seen_prompts = []

        def mock_llm(system, prompt, schema, num_predict, timeout):
            seen_prompts.append(prompt)
            if len(seen_prompts) == 1:
                return json.dumps(
                    {
                        "root_cause": "CPU spike",
                        "confidence": 0.9,
                        "claims": [{"text": "Saw line 1", "evidence_ids": ["E1"]}],
                        "recommended_action": "restart_container",
                    }
                )
            # Turn 1 must already be committed in debate table before Turn 2 finishes
            rows = db.query(conn, "SELECT turn, agent FROM debate WHERE incident_id = ?", (inc_id,))
            assert len(rows) == 1
            assert rows[0]["turn"] == 1
            assert rows[0]["agent"] == "Detective"
            return json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "restart_container",
                }
            )

        rca.diagnose(conn, inc_id, evidence, llm=mock_llm)
        assert "[E15]" in seen_prompts[0]
        assert "[E16]" not in seen_prompts[0]
    finally:
        conn.close()


def test_unusable_replies_and_exceptions_log_warning(caplog):
    conn = db.connect(":memory:")
    try:
        evidence = [{"id": "E1", "kind": "metric", "content": "cpu=97%"}]
        detective_ok = json.dumps(
            {
                "root_cause": "CPU saturation",
                "confidence": 0.9,
                "claims": [{"text": 'CPU high "cpu=97%"', "evidence_ids": ["E1"]}],
                "recommended_action": "restart_container",
            }
        )
        critic_object = json.dumps(
            {
                "verdict": "object",
                "objections": [{"text": "Refine CPU cause", "evidence_ids": ["E1"]}],
                "suggested_action": "restart_container",
            }
        )

        with caplog.at_level(logging.WARNING):
            # 1) Detective exception
            inc1 = _open_incident(conn)
            rca.diagnose(conn, inc1, evidence, llm=lambda *_: (_ for _ in ()).throw(RuntimeError("detective_boom")))
            assert any("Detective" in r.getMessage() and "detective_boom" in r.getMessage() for r in caplog.records)

            # 2) Critic truncated JSON
            caplog.clear()
            inc2 = _open_incident(conn)
            turns2 = [detective_ok, '{"verdict": "object", "objections": [{"text": "critic_truncated_tail']
            res2 = rca.diagnose(conn, inc2, evidence, llm=lambda *_: turns2.pop(0))
            assert res2["consensus"] is False
            assert any("Critic" in r.getMessage() and "critic_truncated_tail" in r.getMessage() for r in caplog.records)

            # 3) Revision unusable JSON
            caplog.clear()
            inc3 = _open_incident(conn)
            turns3 = [detective_ok, critic_object, "revision_unusable_tail"]
            res3 = rca.diagnose(conn, inc3, evidence, llm=lambda *_: turns3.pop(0))
            assert res3["consensus"] is False
            assert any(
                "Detective revision" in r.getMessage() and "revision_unusable_tail" in r.getMessage()
                for r in caplog.records
            )
    finally:
        conn.close()


def test_prompts_define_actions_and_treat_incidents_as_real():
    for sys_prompt in (rca.DETECTIVE_SYSTEM, rca.CRITIC_SYSTEM):
        low = sys_prompt.lower()
        assert "treat every incident as real" in low
        assert "restart_container = cpu/memory saturation, hang or crash" in low
        assert "rollback_deployment = only when evidence shows an image/version change followed by errors" in low


def test_rollback_invalid_without_image_change_and_valid_with_app_image_history():
    conn = db.connect(":memory:")
    try:
        no_change_evidence = [
            {"id": "E1", "kind": "metric_window", "content": "api window(n=5): cpu=98.0%, error_rate=0.000"},
            {"id": "E2", "kind": "image_history", "content": "api image tag history: api:v1 (10:00:00 UTC)"},
            {
                "id": "E3",
                "kind": "log",
                "content": "WARNING report batch still processing node=process_report_batch acc=42",
            },
        ]

        # 1) Detective recommending rollback_deployment without image change is invalid -> fallback restart
        inc1 = _open_incident(conn)
        res1 = rca.diagnose(
            conn,
            inc1,
            no_change_evidence,
            llm=lambda *_: json.dumps(
                {
                    "root_cause": "Bad deploy",
                    "confidence": 0.95,
                    "claims": [{"text": 'CPU high "cpu=98.0%"', "evidence_ids": ["E1"]}],
                    "recommended_action": "rollback_deployment",
                }
            ),
        )
        assert res1["recommended_action"] == "restart_container"
        assert res1["consensus"] is False
        assert res1["ai_available"] is False

        # 2) Critic returning suggested_action=rollback_deployment (even with agree) -> invalid, consensus=False
        inc2 = _open_incident(conn)
        turns2 = [
            json.dumps(
                {
                    "root_cause": "CPU saturation in process_report_batch",
                    "confidence": 0.9,
                    "claims": [{"text": 'CPU high "cpu=98.0%"', "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "rollback_deployment",
                }
            ),
        ]
        res2 = rca.diagnose(conn, inc2, no_change_evidence, llm=lambda *_: turns2.pop(0))
        assert res2["recommended_action"] == "restart_container"
        assert res2["consensus"] is False
        assert res2["ai_available"] is True

        # 3) Critic objecting with suggested_action=rollback_deployment when image_history is unavailable -> invalid, consensus=False
        inc3 = _open_incident(conn)
        unavail_evidence = [
            {"id": "E1", "kind": "metric_window", "content": "api window(n=5): cpu=98.0%, error_rate=0.000"},
            {"id": "E2", "kind": "image_history", "content": "api image tag history: unavailable"},
        ]
        turns3 = [
            json.dumps(
                {
                    "root_cause": "CPU saturation",
                    "confidence": 0.9,
                    "claims": [{"text": 'CPU high "cpu=98.0%"', "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "verdict": "object",
                    "objections": [{"text": "Maybe rollback", "evidence_ids": ["E2"]}],
                    "suggested_action": "rollback_deployment",
                }
            ),
        ]
        res3 = rca.diagnose(conn, inc3, unavail_evidence, llm=lambda *_: turns3.pop(0))
        assert res3["recommended_action"] == "restart_container"
        assert res3["consensus"] is False

        # 4) Turn 3 Detective revision switching to rollback_deployment without image change -> invalid, consensus=False
        inc4 = _open_incident(conn)
        turns4 = [
            json.dumps(
                {
                    "root_cause": "CPU saturation",
                    "confidence": 0.9,
                    "claims": [{"text": 'CPU high "cpu=98.0%"', "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "verdict": "object",
                    "objections": [{"text": "Clarify worker", "evidence_ids": ["E3"]}],
                    "suggested_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "root_cause": "Roll back anyway",
                    "confidence": 0.9,
                    "claims": [{"text": 'CPU high "cpu=98.0%"', "evidence_ids": ["E1"]}],
                    "recommended_action": "rollback_deployment",
                }
            ),
        ]
        res4 = rca.diagnose(conn, inc4, no_change_evidence, llm=lambda *_: turns4.pop(0))
        assert res4["recommended_action"] == "restart_container"
        assert res4["consensus"] is False

        # 5) Rule fallback with error_rate>0 and single-tag image_history must NOT choose rollback_deployment
        inc5 = _open_incident(conn)
        res5 = rca.diagnose(
            conn,
            inc5,
            [
                {"id": "E1", "kind": "metric_window", "content": "api window(n=5): cpu=98.0%, error_rate=0.100"},
                {"id": "E2", "kind": "image_history", "content": "api image tag history: api:v1 (10:00:00 UTC)"},
            ],
            llm=lambda *_: (_ for _ in ()).throw(ConnectionError("Ollama down")),
        )
        assert res5["recommended_action"] == "restart_container"
        assert res5["consensus"] is False

        # 6) With app.py image_history showing tag change, rollback_deployment is valid and reaches consensus
        inc6 = _open_incident(conn)
        f2_evidence = [
            {"id": "E1", "kind": "metric_window", "content": "api window(n=5): error_rate=0.500"},
            {
                "id": "E2",
                "kind": "image_history",
                "content": "api image tag history: api:v1 (10:00:00 UTC) -> api:v2 (10:05:00 UTC) (image tag changed)",
            },
        ]
        turns6 = [
            json.dumps(
                {
                    "root_cause": "Bad api:v2 deployment causing 50% errors",
                    "confidence": 0.95,
                    "claims": [{"text": 'Tag changed "api:v1 (10:00:00 UTC) -> api:v2"', "evidence_ids": ["E2"]}],
                    "recommended_action": "rollback_deployment",
                }
            ),
            json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "rollback_deployment",
                }
            ),
        ]
        res6 = rca.diagnose(conn, inc6, f2_evidence, llm=lambda *_: turns6.pop(0))
        assert res6["recommended_action"] == "rollback_deployment"
        assert res6["consensus"] is True
    finally:
        conn.close()


def test_adaption_provider_request_response_and_debate_meta(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_secret_test_key")
    monkeypatch.delenv("ADOPTION_KEY", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_MODEL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    monkeypatch.delenv("ADAPTION_CRITIC_MODEL", raising=False)
    monkeypatch.delenv("ADAPTION_KB_DATASET_ID", raising=False)
    monkeypatch.delenv("ADAPTION_REASONING_EFFORT", raising=False)

    assert rca.active_provider_info() == {"provider": "adaption", "model": "glm-5.3-flash"}

    captured = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        captured.append(
            {
                "url": url,
                "headers": headers,
                "json": json,
                "timeout": timeout,
                "follow_redirects": kwargs.get("follow_redirects"),
            }
        )
        if len(captured) == 1:
            content_text = (
                "Consulting the CPU runbook:\n```json\n"
                '{"root_cause": "CPU saturation in api", "confidence": 0.91, '
                '"claims": [{"text": "High CPU \\"cpu=98.2%\\"", "evidence_ids": ["E1"]}], '
                '"recommended_action": "restart_container"}\n```'
            )
            return FakeResp(
                {
                    "output": [
                        {
                            "type": "file_search_call",
                            "queries": ["api high cpu saturation"],
                            "results": [
                                {"file_id": "rb-cpu-1", "filename": "cpu-runbook.md", "text": "Restart api on CPU burn"}
                            ],
                        },
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": content_text,
                                    "annotations": [
                                        {
                                            "type": "file_citation",
                                            "file_id": "rb-cpu-1",
                                            "filename": "cpu-runbook.md",
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                    "usage": {"input_tokens": 500, "output_tokens": 112},
                }
            )
        content = '{"verdict": "agree", "objections": [], "suggested_action": "restart_container"}'
        return FakeResp({"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 320}})

    monkeypatch.setattr(rca.httpx, "post", fake_post)

    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [{"id": "E1", "kind": "metric", "content": "service=api cpu=98.2%"}]
        res = rca.diagnose(conn, inc_id, evidence)

        assert res["consensus"] is True
        assert res["ai_available"] is True
        assert res["recommended_action"] == "restart_container"
        assert len(captured) == 2

        det_req = captured[0]
        assert det_req["url"] == "https://api.prod.adaptionlabs.ai/api/v1/responses"
        assert det_req["headers"] == {"Authorization": "Bearer adp_secret_test_key"}
        assert det_req["follow_redirects"] is False
        det_body = det_req["json"]
        assert det_body["model"] == "stack/sentinel-sre"
        assert det_body["instructions"] == rca.DETECTIVE_SYSTEM
        assert "<evidence>" in det_body["input"]
        assert det_body["tools"] == [
            {
                "type": "file_search",
                "dataset_ids": ["a21e754b-a02a-4285-9f93-39f06da1e41c"],
                "search_mode": "hybrid",
            }
        ]
        assert det_body["max_tool_calls"] == 2
        assert det_body["max_output_tokens"] == 1200
        assert det_body["reasoning"] == {"effort": "low"}
        assert det_body["temperature"] == 0.1
        assert det_body["agentic_memory"] is True

        crit_req = captured[1]
        assert crit_req["url"] == "https://api.prod.adaptionlabs.ai/api/v1/chat/completions"
        assert crit_req["headers"] == {"Authorization": "Bearer adp_secret_test_key"}
        assert crit_req["follow_redirects"] is False
        crit_body = crit_req["json"]
        assert crit_body["model"] == "deepseek-v4-flash"
        assert crit_body["temperature"] == 0.1
        assert crit_body["reasoning_effort"] == "low"
        assert crit_body["max_tokens"] == 1500
        rf = crit_body["response_format"]
        assert rf["type"] == "json_schema"
        assert rf["json_schema"]["strict"] is True
        assert rf["json_schema"]["name"] == "critic_review"
        assert rf["json_schema"]["schema"] == rca.CRITIC_SCHEMA

        rows = db.query(conn, "SELECT turn, agent, content_json FROM debate WHERE incident_id = ? ORDER BY turn", (inc_id,))
        assert len(rows) == 2
        meta1 = json.loads(rows[0]["content_json"])["meta"]
        meta2 = json.loads(rows[1]["content_json"])["meta"]
        assert meta1["provider"] == "adaption-stack"
        assert meta1["model"] == "stack/sentinel-sre"
        assert meta1["tokens"] == 612
        assert meta1["memory"] is True
        assert any("cpu-runbook.md" in c for c in meta1["kb_citations"])
        assert isinstance(meta1["latency_s"], float)

        assert meta2["provider"] == "adaption-chat"
        assert meta2["model"] == "deepseek-v4-flash"
        assert meta2["tokens"] == 320
        assert meta2["memory"] is False
        assert meta2["kb_citations"] == []
    finally:
        conn.close()


def test_adaption_custom_env_and_fallback_chain_to_ollama_and_rules(monkeypatch):
    monkeypatch.delenv("ADAPTION_API_KEY", raising=False)
    monkeypatch.setenv("ADOPTION_KEY", "adp_key_custom")
    monkeypatch.setenv("ADAPTION_BASE_URL", "https://adaption.example.test/")
    monkeypatch.setenv("ADAPTION_STACK", "stack/custom-sre")
    monkeypatch.setenv("ADAPTION_MODEL", "custom-glm")
    monkeypatch.setenv("ADAPTION_CRITIC_MODEL", "custom-critic")
    monkeypatch.setenv("ADAPTION_KB_DATASET_ID", "kb-custom-123")
    monkeypatch.setenv("ADAPTION_REASONING_EFFORT", "medium")
    monkeypatch.setenv("OLLAMA_URL", "http://ollama.local:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3.5:4b")

    # 1) LLM_PROVIDER=ollama bypasses Adaption even when key is set
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    assert rca.active_provider_info() == {"provider": "ollama", "model": "qwen3.5:4b"}

    seen_urls = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    def ollama_only_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        seen_urls.append(url)
        return FakeResp({"message": {"content": '{"ok": true}'}})

    monkeypatch.setattr(rca.httpx, "post", ollama_only_post)
    assert rca._default_llm("sys", "prompt", rca.DETECTIVE_SCHEMA, 100, 5.0) == '{"ok": true}'
    assert seen_urls == ["http://ollama.local:11434/api/chat"]

    # 2) LLM_PROVIDER=adaption: Detective stack fails -> chat (ADAPTION_MODEL), Critic uses ADAPTION_CRITIC_MODEL -> Ollama
    monkeypatch.setenv("LLM_PROVIDER", "adaption")
    assert rca.active_provider_info() == {"provider": "adaption", "model": "custom-glm"}

    calls = []

    def stack_fail_then_chat_and_critic_to_ollama(url, *, headers=None, json=None, timeout=None, **kwargs):
        calls.append((url, json))
        if url.endswith("/api/v1/responses"):
            assert json["model"] == "stack/custom-sre"
            assert json["tools"][0]["dataset_ids"] == ["kb-custom-123"]
            raise rca.httpx.ReadTimeout("Stack timed out")
        if url.endswith("/api/v1/chat/completions"):
            assert json["reasoning_effort"] == "medium"
            if json["model"] == "custom-glm":
                return FakeResp(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": '{"root_cause": "CPU saturation", "confidence": 0.9, "claims": [{"text": "High cpu", "evidence_ids": ["E1"]}], "recommended_action": "restart_container"}'
                                }
                            }
                        ],
                        "usage": {"total_tokens": 210},
                    }
                )
            assert json["model"] == "custom-critic"
            raise rca.httpx.ReadTimeout("Critic model timed out")
        return FakeResp(
            {
                "message": {
                    "content": '{"verdict": "agree", "objections": [], "suggested_action": "restart_container"}'
                },
                "prompt_eval_count": 80,
                "eval_count": 20,
            }
        )

    monkeypatch.setattr(rca.httpx, "post", stack_fail_then_chat_and_critic_to_ollama)
    conn = db.connect(":memory:")
    try:
        inc1 = _open_incident(conn)
        res1 = rca.diagnose(conn, inc1, [{"id": "E1", "kind": "metric", "content": "cpu=97%"}])
        assert res1["ai_available"] is True
        assert res1["consensus"] is True
        assert [c[0] for c in calls] == [
            "https://adaption.example.test/api/v1/responses",
            "https://adaption.example.test/api/v1/chat/completions",
            "https://adaption.example.test/api/v1/chat/completions",
            "http://ollama.local:11434/api/chat",
        ]
        rows = db.query(conn, "SELECT content_json FROM debate WHERE incident_id = ? ORDER BY turn", (inc1,))
        meta1 = json.loads(rows[0]["content_json"])["meta"]
        meta2 = json.loads(rows[1]["content_json"])["meta"]
        assert meta1["provider"] == "adaption-chat"
        assert meta1["model"] == "custom-glm"
        assert meta1["tokens"] == 210
        assert meta1["memory"] is False
        assert meta2["provider"] == "ollama"
        assert meta2["tokens"] == 100

        # 3) All Adaption tiers + Ollama fail -> rule fallback
        def all_fail(*args, **kwargs):
            raise rca.httpx.ConnectError("unreachable")

        monkeypatch.setattr(rca.httpx, "post", all_fail)
        inc2 = _open_incident(conn)
        res2 = rca.diagnose(conn, inc2, [{"id": "E1", "kind": "metric", "content": "cpu=99%"}])
        assert res2["ai_available"] is False
        assert res2["recommended_action"] == "restart_container"
    finally:
        conn.close()


def test_responses_api_runbook_citations_are_extra_not_evidence_ids(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_test_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        if url.endswith("/api/v1/responses"):
            return FakeResp(
                {
                    "output_text": (
                        "See runbook rb-1:\n"
                        '{"root_cause": "CPU burn", "confidence": 0.9, '
                        '"claims": ['
                        '{"text": "Observed cpu=99%", "evidence_ids": ["E1"]}, '
                        '{"text": "Runbook says restart", "evidence_ids": ["rb-1"]}'
                        '], '
                        '"recommended_action": "restart_container"}'
                    ),
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "",
                                    "annotations": [{"type": "file_citation", "file_id": "rb-1"}],
                                }
                            ],
                        }
                    ],
                }
            )
        return FakeResp(
            {
                "choices": [
                    {"message": {"content": '{"verdict": "agree", "objections": [], "suggested_action": "restart_container"}'}}
                ]
            }
        )

    monkeypatch.setattr(rca.httpx, "post", fake_post)
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        res = rca.diagnose(conn, inc_id, [{"id": "E1", "kind": "metric", "content": "cpu=99%"}])
        # Claim citing rb-1 instead of an actual evidence ID is rejected by citation validation
        assert len(res["claims"]) == 1
        assert res["claims"][0]["evidence_ids"] == ["E1"]
        assert res["citations_valid"] is False
        assert res["consensus"] is False
        rows = db.query(conn, "SELECT content_json FROM debate WHERE incident_id = ? ORDER BY turn", (inc_id,))
        assert json.loads(rows[0]["content_json"])["meta"]["kb_citations"] == ["rb-1"]
    finally:
        conn.close()


def test_remember_outcome_noop_best_effort_and_redacted(monkeypatch):
    called = []

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        called.append(
            {
                "url": url,
                "headers": headers,
                "json": json,
                "timeout": timeout,
                "follow_redirects": kwargs.get("follow_redirects"),
            }
        )
        raise RuntimeError("network down")

    monkeypatch.setattr(rca.httpx, "post", fake_post)

    # No key -> no-op
    monkeypatch.delenv("ADAPTION_API_KEY", raising=False)
    monkeypatch.delenv("ADOPTION_KEY", raising=False)
    rca.remember_outcome("Incident #1 resolved by restart_container")
    assert called == []

    # With key -> calls stack with agentic_memory=True, redacts secrets, never raises
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_mem_key")
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    monkeypatch.delenv("ADAPTION_REASONING_EFFORT", raising=False)
    rca.remember_outcome("Resolved api CPU burn; db=postgresql://u:pw@db:5432/app")
    assert len(called) == 1
    assert called[0]["url"] == "https://api.prod.adaptionlabs.ai/api/v1/responses"
    assert called[0]["headers"] == {"Authorization": "Bearer adp_mem_key"}
    assert called[0]["follow_redirects"] is False
    assert called[0]["json"]["model"] == "stack/sentinel-sre"
    assert called[0]["json"]["agentic_memory"] is True
    assert called[0]["json"]["max_output_tokens"] == 512
    assert called[0]["json"]["reasoning"] == {"effort": "low"}
    assert "pw" not in called[0]["json"]["input"]
    assert "[REDACTED]" in called[0]["json"]["input"]


def test_detective_only_eval_and_fallback(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_eval_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    def stack_eval_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        assert url == "https://api.prod.adaptionlabs.ai/api/v1/responses"
        assert kwargs.get("follow_redirects") is False
        # detective_only defaults to memory=False (eval must not pollute prod memory)
        assert json["agentic_memory"] is False
        assert json["text"]["format"]["schema"] == rca.DETECTIVE_EVAL_SCHEMA
        assert "escalate_to_human" in json["instructions"]
        return FakeResp(
            {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": (
                                    '{"root_cause": "Database primary disk full", '
                                    '"confidence": 0.88, '
                                    '"claims": [{"text": "Disk full in evidence", "evidence_ids": ["E1"]}], '
                                    '"recommended_action": "escalate_to_human"}'
                                ),
                                "annotations": [{"type": "file_citation", "filename": "db-disk.md"}],
                            }
                        ],
                    }
                ],
                "usage": {"total_tokens": 250},
            }
        )

    monkeypatch.setattr(rca.httpx, "post", stack_eval_post)
    out = rca.detective_only("[E1] (log) postgres disk usage 100% read-only")
    assert out["recommended_action"] == "escalate_to_human"
    assert out["ai_available"] is True
    assert out["meta"]["provider"] == "adaption-stack"
    assert out["meta"]["kb_citations"] == ["db-disk.md"]
    assert out["meta"]["memory"] is False
    assert out["meta"]["tokens"] == 250

    # Failure returns {'error': short reason, 'meta': {...}} instead of rules
    def fail_post(*args, **kwargs):
        raise rca.httpx.ConnectError("down")

    monkeypatch.setattr(rca.httpx, "post", fail_post)
    fb = rca.detective_only("service=api cpu=98.5% high load")
    assert fb["ai_available"] is False
    assert "error" in fb and fb["error"]
    assert "recommended_action" not in fb
    assert fb["meta"]["provider"] != "rules"


def test_detective_only_memory_flag_controls_payload_and_meta(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_mem_flag_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    captured = []

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "output_text": (
                    '{"root_cause": "CPU saturation", "confidence": 0.9, '
                    '"claims": [], "recommended_action": "restart_container"}'
                )
            }

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        captured.append(json)
        return FakeResp()

    monkeypatch.setattr(rca.httpx, "post", fake_post)

    out_default = rca.detective_only("[E1] (log) cpu=99%")
    assert captured[-1]["agentic_memory"] is False
    assert out_default["meta"]["memory"] is False

    out_on = rca.detective_only("[E1] (log) cpu=99%", memory=True)
    assert captured[-1]["agentic_memory"] is True
    assert out_on["meta"]["memory"] is True

    out_off = rca.detective_only("[E1] (log) cpu=99%", memory=False)
    assert captured[-1]["agentic_memory"] is False
    assert out_off["meta"]["memory"] is False

    # Legacy positional llm still works (second arg callable -> llm, memory off).
    def fake_llm(system, prompt, schema, num_predict, timeout):
        return (
            '{"root_cause": "CPU saturation", "confidence": 0.9, '
            '"claims": [], "recommended_action": "restart_container"}'
        )

    out_legacy = rca.detective_only("[E1] (log) cpu=99%", fake_llm)
    assert out_legacy["recommended_action"] == "restart_container"
    assert out_legacy["meta"]["provider"] == "custom"
    assert out_legacy["meta"]["memory"] is False


def test_detective_only_surfaces_retry_after_on_429(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_retry_after_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)

    def post_429(url, *, headers=None, json=None, timeout=None, **kwargs):
        assert json["agentic_memory"] is False
        req = rca.httpx.Request("POST", url)
        resp = rca.httpx.Response(429, headers={"Retry-After": "7"}, request=req)
        raise rca.httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp)

    monkeypatch.setattr(rca.httpx, "post", post_429)
    out = rca.detective_only("[E1] (log) cpu=99%")
    assert "429" in out["error"]
    assert out["ai_available"] is False
    assert out["meta"]["retry_after_s"] == 7.0
    assert out["retry_after_s"] == 7.0
    assert out["meta"]["memory"] is False


def test_debate_deadline_stops_fallback_chain_past_deadline(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_deadline_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    clock = [100.0]
    monkeypatch.setattr(rca.time, "monotonic", lambda: clock[0])

    seen = []

    def slow_stack(url, **kwargs):
        seen.append(url)
        clock[0] += 65.0
        raise rca.httpx.ReadTimeout("timed out past deadline")

    monkeypatch.setattr(rca.httpx, "post", slow_stack)
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        res = rca.diagnose(conn, inc_id, [{"id": "E1", "kind": "metric", "content": "cpu=97%"}])
        assert res["ai_available"] is False
        assert seen == ["https://api.prod.adaptionlabs.ai/api/v1/responses"]
    finally:
        conn.close()


def test_critic_object_with_invalid_citations_is_unusable_no_consensus():
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [
            {"id": "E1", "kind": "metric", "content": "service=api cpu=96.0%"},
            {"id": "E2", "kind": "image_history", "content": "api image tag history: api:v1 -> api:v2"},
        ]
        calls = []

        def mock_llm(system, prompt, schema, num_predict, timeout):
            calls.append(system)
            if len(calls) == 1:
                return json.dumps(
                    {
                        "root_cause": "CPU saturation in api",
                        "confidence": 0.9,
                        "claims": [{"text": 'High CPU "cpu=96.0%"', "evidence_ids": ["E1"]}],
                        "recommended_action": "restart_container",
                    }
                )
            return json.dumps(
                {
                    "verdict": "object",
                    "objections": [
                        {"text": "Rollback because bogus id", "evidence_ids": ["E99"]},
                        {"text": 'Misquoted "nonexistent log line"', "evidence_ids": ["E2"]},
                    ],
                    "suggested_action": "rollback_deployment",
                }
            )

        res = rca.diagnose(conn, inc_id, evidence, llm=mock_llm)
        assert res["recommended_action"] == "restart_container"
        # An objection whose citations all fail validation must never count as consensus.
        assert res["consensus"] is False
        agents = [r["agent"] for r in db.query(conn, "SELECT agent FROM debate WHERE incident_id = ? ORDER BY turn", (inc_id,))]
        assert agents == ["Detective"]
    finally:
        conn.close()


def test_post_parse_deadline_discards_turn_and_attempt_timeout_uses_min(monkeypatch):
    # 1) Deadline crossed during parse+validation discards the turn
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        evidence = [{"id": "E1", "kind": "metric", "content": "cpu=97%"}]
        clock = [100.0]
        monkeypatch.setattr(rca.time, "monotonic", lambda: clock[0])

        orig_parse_critic = rca._parse_critic

        def slow_parse_critic(*args, **kwargs):
            clock[0] += 60.0
            return orig_parse_critic(*args, **kwargs)

        monkeypatch.setattr(rca, "_parse_critic", slow_parse_critic)
        turns = [
            json.dumps(
                {
                    "root_cause": "CPU saturation",
                    "confidence": 0.9,
                    "claims": [{"text": 'CPU "cpu=97%"', "evidence_ids": ["E1"]}],
                    "recommended_action": "restart_container",
                }
            ),
            json.dumps(
                {
                    "verdict": "agree",
                    "objections": [],
                    "suggested_action": "restart_container",
                }
            ),
        ]
        res = rca.diagnose(conn, inc_id, evidence, llm=lambda *_: turns.pop(0))
        assert res["consensus"] is False
        assert res["ai_available"] is True
        debate_rows = db.query(conn, "SELECT * FROM debate WHERE incident_id = ?", (inc_id,))
        assert len(debate_rows) == 1
    finally:
        conn.close()

    # 2) Attempt timeout = min(ADAPTION_CALL_TIMEOUT_S, remaining)
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_timeout_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    seen_timeouts = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    def capture_timeout_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        seen_timeouts.append(timeout)
        return FakeResp({"output_text": '{"root_cause":"x","confidence":0.9,"claims":[],"recommended_action":"restart_container"}'})

    monkeypatch.setattr(rca.httpx, "post", capture_timeout_post)
    rca._call_default_llm_with_meta("sys", "prompt", rca.DETECTIVE_SCHEMA, 100, 50.0)
    rca._call_default_llm_with_meta("sys", "prompt", rca.DETECTIVE_SCHEMA, 100, 5.0)
    assert seen_timeouts == [pytest.approx(20.0, abs=0.5), pytest.approx(5.0, abs=0.5)]


def test_non_finite_or_out_of_range_confidence_rejected_and_continues_fallback(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_conf_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)

    for bad_conf in ("NaN", "Infinity", "-Infinity", "1.5", "-0.1", "true", '"0.9"'):
        raw = (
            '{"root_cause":"CPU burn","confidence":'
            + bad_conf
            + ',"claims":[{"text":"High cpu","evidence_ids":["E1"]}],"recommended_action":"restart_container"}'
        )
        assert rca._parse_detective(raw, {"E1": "cpu=99%"}) is None

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    seen_urls = []

    def bad_stack_then_good_chat(url, *, headers=None, json=None, timeout=None, **kwargs):
        seen_urls.append(url)
        if url.endswith("/api/v1/responses"):
            return FakeResp(
                {
                    "output_text": '{"root_cause":"CPU burn","confidence":NaN,"claims":[{"text":"High cpu","evidence_ids":["E1"]}],"recommended_action":"restart_container"}'
                }
            )
        if url.endswith("/api/v1/chat/completions"):
            if json["model"] == rca._adaption_model():
                return FakeResp(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": '{"root_cause":"CPU burn","confidence":0.85,"claims":[{"text":"High cpu","evidence_ids":["E1"]}],"recommended_action":"restart_container"}'
                                }
                            }
                        ]
                    }
                )
            return FakeResp(
                {
                    "choices": [
                        {
                            "message": {
                                "content": '{"verdict":"agree","objections":[],"suggested_action":"restart_container"}'
                            }
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected URL {url}")

    monkeypatch.setattr(rca.httpx, "post", bad_stack_then_good_chat)
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        res = rca.diagnose(conn, inc_id, [{"id": "E1", "kind": "metric", "content": "cpu=99%"}])
        assert res["ai_available"] is True
        assert res["confidence"] == pytest.approx(0.85)
        assert seen_urls[0].endswith("/api/v1/responses")
        assert seen_urls[1].endswith("/api/v1/chat/completions")
    finally:
        conn.close()


def test_detective_only_one_attempt_and_chat_fallback_only_when_stack_unavailable(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_eval_only_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    # 1) Invalid reply from stack does NOT fall back to chat, ollama, or rules
    calls_invalid = []

    def invalid_stack_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        calls_invalid.append(url)
        return FakeResp(
            {
                "output_text": '{"root_cause":"CPU","confidence":NaN,"claims":[],"recommended_action":"restart_container"}'
            }
        )

    monkeypatch.setattr(rca.httpx, "post", invalid_stack_post)
    out_invalid = rca.detective_only("cpu=99%")
    assert calls_invalid == ["https://api.prod.adaptionlabs.ai/api/v1/responses"]
    assert "error" in out_invalid
    assert "recommended_action" not in out_invalid
    assert out_invalid["meta"]["provider"] == "adaption-stack"

    # 2) Stack HTTP 503 unavailable -> falls back to chat once (no ollama)
    calls_503 = []

    def stack_503_then_chat(url, *, headers=None, json=None, timeout=None, **kwargs):
        calls_503.append(url)
        if url.endswith("/api/v1/responses"):
            req = rca.httpx.Request("POST", url)
            resp = rca.httpx.Response(503, request=req)
            raise rca.httpx.HTTPStatusError("Service Unavailable", request=req, response=resp)
        assert url.endswith("/api/v1/chat/completions")
        return FakeResp(
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"root_cause":"Ambiguous lock","confidence":0.55,"claims":[{"text":"Saw lock","evidence_ids":["E1"]}],"recommended_action":"escalate_to_human"}'
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr(rca.httpx, "post", stack_503_then_chat)
    out_chat = rca.detective_only("[E1] (log) postgres lock wait")
    assert calls_503 == [
        "https://api.prod.adaptionlabs.ai/api/v1/responses",
        "https://api.prod.adaptionlabs.ai/api/v1/chat/completions",
    ]
    assert out_chat["recommended_action"] == "escalate_to_human"
    assert out_chat["meta"]["provider"] == "adaption-chat"

    # 3) Unconfigured stack skips directly to chat
    monkeypatch.setenv("ADAPTION_STACK", "")
    calls_unconf = []

    def chat_only_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        calls_unconf.append(url)
        return FakeResp(
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"root_cause":"CPU burn","confidence":0.9,"claims":[{"text":"High cpu","evidence_ids":["E1"]}],"recommended_action":"restart_container"}'
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr(rca.httpx, "post", chat_only_post)
    out_unconf = rca.detective_only("cpu=99%")
    assert calls_unconf == ["https://api.prod.adaptionlabs.ai/api/v1/chat/completions"]
    assert out_unconf["recommended_action"] == "restart_container"


def test_adaption_responses_sends_reasoning_and_min_token_budget(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_reason_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    monkeypatch.setenv("ADAPTION_REASONING_EFFORT", "high")
    captured = []

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "output": [
                    {"type": "reasoning", "summary": []},
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": '{"ok": true}'}],
                    },
                ]
            }

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        captured.append(json)
        return FakeResp()

    monkeypatch.setattr(rca.httpx, "post", fake_post)
    content, meta = rca._call_adaption_responses(
        "sys", "prompt", 2000, 5.0, use_file_search=False
    )
    assert content == '{"ok": true}'
    assert captured[0]["reasoning"] == {"effort": "high"}
    assert captured[0]["max_output_tokens"] == 2000
    assert "tools" not in captured[0]
    assert meta["provider"] == "adaption-stack"


def test_adaption_incomplete_response_falls_back(monkeypatch, caplog):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_incomplete_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    seen_urls = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    detective_content = json.dumps(
        {
            "root_cause": "CPU saturation",
            "confidence": 0.9,
            "claims": [{"text": 'CPU high "cpu=97%"', "evidence_ids": ["E1"]}],
            "recommended_action": "restart_container",
        }
    )

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        seen_urls.append(url)
        if url.endswith("/api/v1/responses"):
            return FakeResp(
                {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [{"type": "reasoning", "summary": []}],
                }
            )
        if json["model"] == rca._adaption_critic_model():
            content = (
                '{"verdict": "agree", "objections": [], "suggested_action": "restart_container"}'
            )
        else:
            content = detective_content
        return FakeResp({"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(rca.httpx, "post", fake_post)
    conn = db.connect(":memory:")
    try:
        inc_id = _open_incident(conn)
        with caplog.at_level(logging.WARNING):
            res = rca.diagnose(
                conn, inc_id, [{"id": "E1", "kind": "metric", "content": "cpu=97%"}]
            )
        assert res["ai_available"] is True
        assert res["consensus"] is True
        assert res["recommended_action"] == "restart_container"
        assert seen_urls[0].endswith("/api/v1/responses")
        assert seen_urls[1].endswith("/api/v1/chat/completions")
        assert any("max_output_tokens" in r.getMessage() for r in caplog.records)
    finally:
        conn.close()


def test_extract_responses_text_ignores_reasoning_item_first():
    data = {
        "output": [
            {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "thinking about cpu"}],
            },
            {
                "type": "file_search_call",
                "results": [{"text": "runbook_id: RB-07"}],
            },
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": "first"},
                    {"type": "output_text", "text": "second"},
                ],
            },
        ]
    }
    text, citations = rca._extract_responses_text_and_citations(data)
    assert text == "first\nsecond"
    assert citations == ["RB-07"]


def test_extract_responses_citations_from_annotation_index_and_file_search():
    data = {
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "ok",
                        "annotations": [
                            {"type": "file_citation", "filename": "cpu-runbook.md", "index": 12},
                            {"type": "file_citation", "file_id": "file-abc"},
                        ],
                    }
                ],
            },
            {
                "type": "file_search_call",
                "results": [
                    {"text": "symptoms ... runbook_id: RB-01"},
                    {"text": "postgres down runbook_id: RB-07"},
                    {"text": "duplicate runbook_id: RB-01"},
                    "plain result runbook_id: RB-10",
                ],
            },
        ]
    }
    text, citations = rca._extract_responses_text_and_citations(data)
    assert text == "ok"
    assert citations == [
        "cpu-runbook.md (index 12)",
        "file-abc",
        "RB-01",
        "RB-07",
        "RB-10",
    ]


def test_adaption_responses_sends_text_format_json_schema(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_schema_key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    captured = []

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"output_text": '{"ok": true}'}

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        captured.append(json)
        return FakeResp()

    monkeypatch.setattr(rca.httpx, "post", fake_post)
    rca._call_adaption_responses(
        "sys", "prompt", 400, 5.0, schema=rca.DETECTIVE_SCHEMA, use_file_search=False
    )
    assert captured[0]["text"] == {
        "format": {
            "type": "json_schema",
            "name": "diagnosis",
            "schema": rca.DETECTIVE_SCHEMA,
            "strict": True,
        }
    }

    # No schema (e.g. remember_outcome-style calls) -> no text.format field
    rca._call_adaption_responses("sys", "prompt", 400, 5.0, use_file_search=False)
    assert "text" not in captured[1]


def test_adaption_chat_enforces_min_token_budget_and_flags_truncation(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_chat_key")
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    captured = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        captured.append(json)
        return FakeResp(
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"verdict": "agree", "objections": [], "suggested_action": "restart_container"}'
                        },
                        "finish_reason": "stop",
                    }
                ]
            }
        )

    monkeypatch.setattr(rca.httpx, "post", fake_post)
    rca._call_adaption_chat("sys", "prompt", rca.CRITIC_SCHEMA, 600, 5.0)
    assert captured[0]["max_tokens"] == 1500

    rca._call_adaption_chat("sys", "prompt", rca.CRITIC_SCHEMA, 2000, 5.0)
    assert captured[1]["max_tokens"] == 2000

    def truncated_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        return FakeResp({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})

    monkeypatch.setattr(rca.httpx, "post", truncated_post)
    with pytest.raises(ValueError, match="Adaption chat truncated"):
        rca._call_adaption_chat("sys", "prompt", rca.CRITIC_SCHEMA, 600, 5.0)

    # Parseable JSON is still rejected when the reply was cut off at the token limit.
    def truncated_json_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        content = '{"verdict": "agree", "objections": [], "suggested_action": "restart_container"}'
        return FakeResp({"choices": [{"message": {"content": content}, "finish_reason": "length"}]})

    monkeypatch.setattr(rca.httpx, "post", truncated_json_post)
    with pytest.raises(ValueError, match="Adaption chat truncated"):
        rca._call_adaption_chat("sys", "prompt", rca.CRITIC_SCHEMA, 600, 5.0)


def test_adaption_responses_forces_file_search_tool_choice(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "adp_tool_key")
    monkeypatch.setenv("ADAPTION_KB_DATASET_ID", "kb-test-1")
    monkeypatch.delenv("ADAPTION_BASE_URL", raising=False)
    monkeypatch.delenv("ADAPTION_STACK", raising=False)
    captured = []

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"output_text": '{"ok": true}'}

    def fake_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        captured.append(json)
        return FakeResp()

    monkeypatch.setattr(rca.httpx, "post", fake_post)
    rca._call_adaption_responses("sys", "prompt", 400, 5.0)
    assert captured[0]["tools"][0]["dataset_ids"] == ["kb-test-1"]
    assert captured[0]["tool_choice"] == {"type": "function", "name": "file_search"}

    rca._call_adaption_responses("sys", "prompt", 400, 5.0, use_file_search=False)
    assert "tool_choice" not in captured[1]
