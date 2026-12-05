"""Unit tests for sentinel/adaption_client.py and scripts/eval_adaption.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = str(Path(__file__).resolve().parents[2])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts import eval_adaption
from sentinel import adaption_client


def _make_fake_sdk(
    *,
    kb_status: str = "succeeded",
    kb_rows: int = 12,
    kb_index_status: str = "succeeded",
    eval_status: str = "succeeded",
    eval_rows: int = 300,
):
    datasets = MagicMock()

    def get_dataset(dataset_id: str):
        if dataset_id == adaption_client.DEFAULT_KB_DATASET_ID:
            return SimpleNamespace(
                dataset_id=dataset_id,
                status=kb_status,
                row_count=kb_rows,
                retrieval_index=SimpleNamespace(status=kb_index_status),
            )
        return SimpleNamespace(
            dataset_id=dataset_id,
            status=eval_status,
            row_count=eval_rows,
        )

    datasets.get.side_effect = get_dataset
    datasets.get_evaluation.return_value = SimpleNamespace(
        status="succeeded",
        quality=SimpleNamespace(
            grade_before="C",
            grade_after="A",
            score_before=6.2,
            score_after=9.1,
            improvement_percent=46.8,
        ),
    )

    client = MagicMock()
    client.datasets = datasets
    del client.stacks  # Real SDK does not expose client.stacks
    return client


def test_platform_status_uses_sdk_and_caches_60s(monkeypatch):
    """adaption_client fetches KB, eval, and stack info via SDK and caches for 60 seconds."""
    adaption_client.clear_cache()
    monkeypatch.setenv("ADAPTION_API_KEY", "test-secret-key-12345")
    monkeypatch.setenv("ADAPTION_STACK", "stack/sentinel-sre")

    fake_client = _make_fake_sdk()
    factory = MagicMock(return_value=fake_client)
    monkeypatch.setattr(adaption_client, "Adaption", factory)

    now = [1000.0]
    monkeypatch.setattr(adaption_client.time, "monotonic", lambda: now[0])

    status1 = adaption_client.get_platform_status()
    assert status1["available"] is True
    assert status1["kb"]["rows"] == 12
    assert status1["kb"]["status"] == "succeeded"
    assert status1["kb"]["index_status"] == "succeeded"
    assert status1["eval"]["row_count"] == 300
    assert status1["eval"]["evaluation"]["grade_after"] == "A"
    assert status1["eval"]["evaluation"]["score_after"] == 9.1
    assert status1["stack"]["name"] == "stack/sentinel-sre"
    assert status1["stack"]["memory"] is True
    assert factory.call_count == 1
    assert "test-secret-key-12345" not in json.dumps(status1)

    # Within 60s -> cached, no new SDK call
    now[0] = 1055.0
    status2 = adaption_client.get_platform_status()
    assert status2 == status1
    assert factory.call_count == 1

    # Past 60s -> refreshes via SDK
    now[0] = 1061.0
    status3 = adaption_client.get_platform_status()
    assert status3["available"] is True
    assert factory.call_count == 2


def test_failures_return_unavailable_and_never_expose_key(monkeypatch):
    """Missing key and SDK errors return {'available': False, 'error': ...} without leaking keys."""
    adaption_client.clear_cache()
    monkeypatch.delenv("ADAPTION_API_KEY", raising=False)
    monkeypatch.delenv("ADOPTION_KEY", raising=False)

    missing = adaption_client.get_platform_status()
    assert missing["available"] is False
    assert missing["kb"]["available"] is False
    assert missing["eval"]["available"] is False
    assert missing["stack"]["available"] is False
    assert "ADAPTION_API_KEY" in missing["error"]

    secret = "super-secret-adaption-key-999"
    monkeypatch.setenv("ADAPTION_API_KEY", secret)
    adaption_client.clear_cache()

    bad_client = MagicMock()
    bad_client.datasets.get.side_effect = RuntimeError(
        f"401 Unauthorized using bearer {secret} " + ("x" * 200)
    )
    bad_client.datasets.get_evaluation.side_effect = RuntimeError(f"boom {secret}")
    del bad_client.stacks
    monkeypatch.setattr(adaption_client, "Adaption", MagicMock(return_value=bad_client))

    res = adaption_client.get_platform_status()
    assert res["available"] is False
    assert res["kb"]["available"] is False
    assert res["eval"]["available"] is False
    assert secret not in json.dumps(res)
    assert "[REDACTED]" in res["kb"]["error"]
    assert len(res["kb"]["error"]) <= 160


def test_eval_adaption_download_scoring_and_outputs(monkeypatch, tmp_path):
    """eval_adaption downloads JSONL, samples with fixed seed, scores per contract, and writes JSON/MD."""
    rows_jsonl = "\n".join(
        [
            json.dumps(
                {
                    "prompt": "Case 1: CPU 98% node=process_report_batch",
                    "completion": json.dumps({"recommended_action": "restart_container"}),
                }
            ),
            json.dumps(
                {
                    "prompt": "Case 2: image api:v1 -> api:v2, error_rate=0.5",
                    "completion": json.dumps({"recommended_action": "rollback_deployment"}),
                }
            ),
            json.dumps(
                {
                    "prompt": "Case 3: ambiguous postgres lock spike",
                    "completion": json.dumps({"recommended_action": "escalate_to_human"}),
                }
            ),
            json.dumps(
                {
                    "prompt": "Case 4: ambiguous network flap",
                    "completion": json.dumps({"recommended_action": "escalate_to_human"}),
                }
            ),
        ]
    ).encode("utf-8")

    fake_client = _make_fake_sdk()
    fake_client.datasets.download.return_value = SimpleNamespace(read=lambda: rows_jsonl)

    downloaded = eval_adaption.download_eval_rows(fake_client, "ds-eval")
    assert len(downloaded) == 4
    fake_client.datasets.download.assert_called_once_with("ds-eval", file_format="jsonl")

    memory_seen: list[object] = []

    def fake_detective(prompt: str, memory: object = True):
        memory_seen.append(memory)
        if "CPU 98%" in prompt:
            return {
                "recommended_action": "restart_container",
                "confidence": 0.9,
                "meta": {"provider": "adaption-stack", "model": "glm-5.3-flash", "latency_s": 1.2},
            }
        if "api:v2" in prompt:
            return {
                "recommended_action": "rollback_deployment",
                "confidence": 0.95,
                "meta": {"provider": "adaption-stack", "model": "glm-5.3-flash", "latency_s": 2.4},
            }
        if "postgres lock" in prompt:
            # Low confidence restart -> would NOT auto-execute -> correct for escalate_to_human
            return {
                "recommended_action": "restart_container",
                "confidence": 0.45,
                "meta": {"provider": "adaption-stack", "model": "glm-5.3-flash", "latency_s": 1.8},
            }
        # High-confidence restart on escalate_to_human -> would auto-execute -> incorrect
        return {
            "recommended_action": "restart_container",
            "confidence": 0.85,
            "meta": {"provider": "adaption-stack", "model": "glm-5.3-flash", "latency_s": 0.9},
        }

    payload = eval_adaption.evaluate_rows(
        downloaded,
        n=4,
        seed=42,
        dataset_id="ds-eval",
        dataset_quality={"grade_before": "C", "grade_after": "A", "score_before": 6.2, "score_after": 9.1, "improvement_percent": 46.8},
        detective_fn=fake_detective,
        delay=0,
    )
    assert memory_seen == [False] * 4
    assert payload["total"] == 4
    assert payload["correct"] == 3
    assert payload["overall_accuracy"] == pytest.approx(0.75)
    assert payload["per_action"]["restart_container"]["accuracy"] == 1.0
    assert payload["per_action"]["rollback_deployment"]["accuracy"] == 1.0
    assert payload["per_action"]["escalate_to_human"]["accuracy"] == 0.5
    assert payload["confusion"]["escalate_to_human"]["restart_container (<0.6)"] == 1
    assert payload["confusion"]["escalate_to_human"]["restart_container"] == 1

    # CLI main() writes JSON and falls back to printing MD when output_md is read-only
    monkeypatch.setattr(adaption_client, "make_client", lambda: fake_client)
    monkeypatch.setattr(eval_adaption.rca, "detective_only", fake_detective)
    out_json = tmp_path / "eval_adaption.json"
    out_md = tmp_path / "ro_docs" / "evaluation_adaption.md"

    real_write_text = eval_adaption.Path.write_text

    def guarded_write(self_path, data, *args, **kwargs):
        if self_path == out_md:
            raise PermissionError("Read-only file system")
        return real_write_text(self_path, data, *args, **kwargs)

    monkeypatch.setattr(eval_adaption.Path, "write_text", guarded_write)
    monkeypatch.setattr(
        "sys.argv",
        ["eval_adaption.py", "--n", "4", "--seed", "42", "--delay", "0", "--output-json", str(out_json), "--output-md", str(out_md)],
    )
    assert eval_adaption.main() == 0
    assert memory_seen == [False] * 8
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["total"] == 4
    assert written["correct"] == 3
    # Safety metrics on this fixture: 1 unsafe auto (high-conf restart on escalate case)
    assert written["answered"] == 4
    assert written["unsafe_auto"] == 1
    assert written["conservative_miss"] == 0
    assert written["safe_rate"] == pytest.approx(0.75)


def test_make_client_requires_https_and_rejects_env_key_base_url_override(monkeypatch):
    """make_client enforces https:// and never sends the env key to a different base_url."""
    adaption_client.clear_cache()
    monkeypatch.setenv("ADAPTION_API_KEY", "env-key-12345")
    monkeypatch.setenv("ADAPTION_BASE_URL", "https://api.prod.adaptionlabs.ai")
    factory = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(adaption_client, "Adaption", factory)

    with pytest.raises(ValueError):
        adaption_client.make_client(base_url="https://evil.example.com")
    with pytest.raises(ValueError):
        adaption_client.make_client(api_key="env-key-12345", base_url="https://evil.example.com")
    with pytest.raises(ValueError):
        adaption_client.make_client(api_key="explicit-other-key", base_url="http://custom.example.com")
    assert factory.call_count == 0

    # Matching normalized ADAPTION_BASE_URL succeeds with env key
    adaption_client.make_client(base_url="https://API.PROD.ADAPTIONLABS.AI/")
    assert factory.call_count == 1

    # Explicit non-env key may target a custom https:// base_url
    adaption_client.make_client(api_key="explicit-other-key", base_url="https://custom.example.com")
    assert factory.call_count == 2

    # Non-https ADAPTION_BASE_URL is rejected
    monkeypatch.setenv("ADAPTION_BASE_URL", "http://api.prod.adaptionlabs.ai")
    with pytest.raises(ValueError):
        adaption_client.make_client()


def test_sdk_status_fields_are_redacted(monkeypatch):
    """SDK status/text fields pass through rca.redact before returning to callers/templates."""
    adaption_client.clear_cache()
    api_key = "adaption-env-secret-key-4242"
    bearer_secret = "sk-testsecretkeyvalue1234567890"
    monkeypatch.setenv("ADAPTION_API_KEY", api_key)
    monkeypatch.setenv("ADAPTION_BASE_URL", "https://api.prod.adaptionlabs.ai")

    client = _make_fake_sdk(
        kb_status=f"succeeded token={bearer_secret}",
        kb_index_status=f"ready {api_key}",
        eval_status=f"ok {api_key}",
    )
    client.datasets.get_evaluation.return_value = SimpleNamespace(
        status=f"done {api_key}",
        quality=SimpleNamespace(
            grade_before=f"B {api_key}",
            grade_after="A",
            score_before=7.0,
            score_after=9.0,
            improvement_percent=28.5,
        ),
    )
    client.stacks = SimpleNamespace(
        get=lambda name: SimpleNamespace(
            name=f"stack/{api_key}",
            agentic_memory=True,
            model=f"glm-5.3 {bearer_secret}",
        )
    )

    status = adaption_client.get_platform_status(client=client, force_refresh=True)
    dumped = json.dumps(status)
    assert api_key not in dumped
    assert bearer_secret not in dumped
    assert "[REDACTED]" in status["kb"]["status"]
    assert "[REDACTED]" in status["kb"]["index_status"]
    assert "[REDACTED]" in status["stack"]["name"]
    assert "[REDACTED]" in status["stack"]["model"]


def test_get_platform_status_never_raises_on_config_cache_or_attr_errors(monkeypatch):
    """get_platform_status guards config, cache fingerprinting, and SDK attribute access."""
    adaption_client.clear_cache()

    # 1. Broken SDK stacks attribute property
    class BrokenStacksClient:
        datasets = _make_fake_sdk().datasets

        @property
        def stacks(self):
            raise RuntimeError("stacks attr boom")

    monkeypatch.setenv("ADAPTION_API_KEY", "test-key-9999")
    res_attr = adaption_client.get_platform_status(client=BrokenStacksClient())
    assert isinstance(res_attr, dict)
    assert res_attr["stack"]["available"] is False

    # 2. Non-UTF-8 surrogate in env var (must not raise UnicodeEncodeError in fingerprint)
    monkeypatch.setenv("ADAPTION_API_KEY", "surrogate-\udcff-key")
    monkeypatch.setattr(adaption_client, "Adaption", MagicMock(return_value=_make_fake_sdk()))
    res_surrogate = adaption_client.get_platform_status()
    assert isinstance(res_surrogate, dict)
    assert res_surrogate["available"] is True

    # 3. _config() itself raising
    monkeypatch.setattr(adaption_client, "_config", lambda: (_ for _ in ()).throw(RuntimeError("cfg fail")))
    res_cfg = adaption_client.get_platform_status()
    assert isinstance(res_cfg, dict)
    assert res_cfg["available"] is False
    assert res_cfg["kb"]["available"] is False
    assert res_cfg["eval"]["available"] is False
    assert res_cfg["stack"]["available"] is False


def test_eval_adaption_scorer_errors_non_finite_confidence_and_reporting():
    """Rows with errors, rule fallback, or missing/non-finite confidence score as error and report separately."""
    assert eval_adaption.score_prediction(
        "escalate_to_human", {"recommended_action": "escalate_to_human", "confidence": None}
    ) == (False, "error")
    assert eval_adaption.score_prediction(
        "escalate_to_human", {"recommended_action": "escalate_to_human", "confidence": float("nan")}
    ) == (False, "error")
    assert eval_adaption.score_prediction(
        "escalate_to_human", {"recommended_action": "restart_container", "confidence": float("inf")}
    ) == (False, "error")
    assert eval_adaption.score_prediction(
        "escalate_to_human", {"recommended_action": "escalate_to_human", "confidence": True}
    ) == (False, "error")
    assert eval_adaption.score_prediction(
        "restart_container", {"recommended_action": "restart_container", "confidence": 0.9, "error": "timeout"}
    ) == (False, "error")
    assert eval_adaption.score_prediction(
        "restart_container", {"recommended_action": "restart_container", "confidence": 0.5, "ai_available": False}
    ) == (False, "error")

    rows = [
        ("case 1", "restart_container"),
        ("case 2", "escalate_to_human"),
        ("case 3", "rollback_deployment"),
    ]
    responses = {
        "case 1": {"recommended_action": "restart_container", "confidence": 0.9, "meta": {"latency_s": 1.0}},
        "case 2": {"recommended_action": "escalate_to_human", "confidence": float("nan"), "meta": {"latency_s": 0.5}},
        "case 3": {"recommended_action": "rollback_deployment", "confidence": 0.8, "error": "TimeoutError"},
    }
    payload = eval_adaption.evaluate_rows(
        rows, n=3, seed=1, detective_fn=lambda p: responses[p], skipped_rows=2, delay=0
    )
    assert payload["total"] == 3
    assert payload["correct"] == 1
    assert payload["errors"] == 2
    assert payload["skipped_rows"] == 2
    assert payload["per_action"]["escalate_to_human"]["errors"] == 1
    assert payload["per_action"]["rollback_deployment"]["errors"] == 1
    assert payload["confusion"]["escalate_to_human"]["error"] == 1
    assert payload["confusion"]["rollback_deployment"]["error"] == 1

    md = eval_adaption.render_markdown(payload)
    assert "Errors:" in md
    assert "would not auto-execute" in md
    assert "skipped_rows=2" in md


def test_download_eval_rows_per_line_decode_validation_and_skipped_count():
    """download_eval_rows decodes each line independently, enforces string prompt + valid action, and reports skipped."""
    raw_bytes = b"\n".join(
        [
            json.dumps({"prompt": "CPU 99% on api", "completion": {"recommended_action": "restart_container"}}).encode("utf-8"),
            b"\xff\xfeinvalid-utf8-line",
            json.dumps({"prompt": {"not": "a string"}, "completion": {"recommended_action": "restart_container"}}).encode("utf-8"),
            json.dumps({"prompt": "   ", "completion": {"recommended_action": "restart_container"}}).encode("utf-8"),
            json.dumps({"prompt": "Bad action row", "completion": {"recommended_action": "delete_db"}}).encode("utf-8"),
            json.dumps({"prompt": "Image v2 error spike", "completion": json.dumps({"recommended_action": "rollback_deployment"})}).encode("utf-8"),
        ]
    )
    fake_client = MagicMock()
    fake_client.datasets.download.return_value = SimpleNamespace(read=lambda: raw_bytes)

    stats: dict[str, int] = {}
    rows = eval_adaption.download_eval_rows(fake_client, "ds-eval", stats=stats)
    assert rows == [
        ("CPU 99% on api", "restart_container"),
        ("Image v2 error spike", "rollback_deployment"),
    ]
    assert stats["kept"] == 2
    assert stats["skipped"] == 4


def test_eval_adaption_real_row_shape_fence_regex_and_stratified_sampling():
    """Real Adaption rows use enhanced_prompt/enhanced_completion; fences and regex fallback parse; stratified keeps restart cases."""
    real_row = {
        "enhanced_prompt": "E1: api p95 1.8s (baseline 0.12s)\nE2: CPU 97%\nE3: container restart loop",
        "enhanced_completion": "```json\n"
        + json.dumps(
            {
                "root_cause": "CPU saturation in api",
                "confidence": 0.91,
                "claims": [{"text": "CPU at 97%", "evidence_ids": ["E2"]}],
                "recommended_action": "restart_container",
            }
        )
        + "\n```",
    }
    legacy_row = {
        "prompt": "Case: image api:v1 -> api:v2, error_rate=0.5",
        "completion": json.dumps({"recommended_action": "rollback_deployment"}),
    }
    raw = "\n".join(json.dumps(r) for r in (real_row, legacy_row)).encode("utf-8")
    fake_client = MagicMock()
    fake_client.datasets.download.return_value = SimpleNamespace(read=lambda: raw)
    rows = eval_adaption.download_eval_rows(fake_client, "ds-eval")
    assert rows == [
        (real_row["enhanced_prompt"], "restart_container"),
        (legacy_row["prompt"], "rollback_deployment"),
    ]

    # Regex fallback when the fenced completion is not valid JSON
    broken_row = {
        "enhanced_prompt": "E1: ambiguous postgres lock spike",
        "enhanced_completion": '```json\n{"root_cause": "lock spike", "recommended_action": "escalate_to_human",}\n```',
    }
    assert eval_adaption._extract_prompt_and_expected(broken_row) == (
        broken_row["enhanced_prompt"],
        "escalate_to_human",
    )

    # Stratified sampling spreads n evenly over the imbalanced dataset (174/84/41)
    imbalanced = (
        [("rollback evidence", "rollback_deployment")] * 174
        + [("escalate evidence", "escalate_to_human")] * 84
        + [("restart evidence", "restart_container")] * 41
    )
    payload = eval_adaption.evaluate_rows(imbalanced, n=9, seed=42, detective_fn=lambda _prompt: None, delay=0)
    counts = {act: 0 for act in eval_adaption.EXPECTED_ACTIONS}
    for case in payload["cases"]:
        counts[case["expected_action"]] += 1
    assert counts == {"restart_container": 3, "rollback_deployment": 3, "escalate_to_human": 3}


def test_evaluate_rows_retries_429_errors_with_exponential_backoff(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(eval_adaption.time, "sleep", sleeps.append)
    memory_seen: list[object] = []
    attempts = {"n": 0}

    def flaky(prompt: str, memory: object = True):
        memory_seen.append(memory)
        attempts["n"] += 1
        if attempts["n"] <= 2:
            return {
                "error": "HTTP 429 Too Many Requests",
                "ai_available": False,
                "meta": {"provider": "adaption-stack", "model": "m", "latency_s": 0.5},
            }
        return {
            "recommended_action": "restart_container",
            "confidence": 0.9,
            "meta": {"provider": "adaption-stack", "model": "m", "latency_s": 1.0},
        }

    payload = eval_adaption.evaluate_rows(
        [("case", "restart_container")], n=1, seed=1, detective_fn=flaky, delay=0
    )
    assert attempts["n"] == 3
    assert memory_seen == [False] * 3
    assert sleeps == [5.0, 10.0]
    assert payload["correct"] == 1
    assert payload["errors"] == 0


def test_evaluate_rows_sleeps_delay_between_cases_only(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(eval_adaption.time, "sleep", sleeps.append)

    def ok(prompt: str, memory: object = True):
        assert memory is False
        return {
            "recommended_action": "restart_container",
            "confidence": 0.9,
            "meta": {"provider": "adaption-stack", "model": "m", "latency_s": 0.1},
        }

    rows = [(f"case {i}", "restart_container") for i in range(3)]
    payload = eval_adaption.evaluate_rows(rows, n=3, seed=1, detective_fn=ok, delay=2.5)
    assert sleeps == [2.5, 2.5]
    assert payload["correct"] == 3
    assert payload["delay_s"] == 2.5


def test_evaluate_rows_429_exhausts_four_retries_then_scores_error(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(eval_adaption.time, "sleep", sleeps.append)
    attempts = {"n": 0}

    def always_429(prompt: str, memory: object = True):
        attempts["n"] += 1
        raise RuntimeError("429 Too Many Requests")

    payload = eval_adaption.evaluate_rows(
        [("case", "restart_container")], n=1, seed=1, detective_fn=always_429, delay=0
    )
    assert attempts["n"] == 5  # initial call + 4 retries
    assert sleeps == [5.0, 10.0, 20.0, 40.0]
    assert payload["correct"] == 0
    assert payload["errors"] == 1
    assert payload["answered"] == 0
    assert payload["safe_rate"] is None  # zero answered cases is not "100% safe"
    assert payload["cases"][0]["predicted_bucket"] == "error"
    assert "N/A (zero answered cases)" in eval_adaption.render_markdown(payload)


def test_evaluate_rows_honours_retry_after_over_backoff(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(eval_adaption.time, "sleep", sleeps.append)
    attempts = {"n": 0}

    def flaky(prompt: str, memory: object = True):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {"error": "429 Too Many Requests", "retry_after_s": 7, "meta": {}}
        if attempts["n"] == 2:
            exc = RuntimeError("429 Too Many Requests")
            exc.response = SimpleNamespace(headers={"Retry-After": "9"})  # type: ignore[attr-defined]
            raise exc
        if attempts["n"] == 3:
            return {
                "error": "429 Too Many Requests",
                "meta": {"retry_after_s": 3},
            }
        return {
            "recommended_action": "rollback_deployment",
            "confidence": 0.9,
            "meta": {"provider": "adaption-stack", "model": "m", "latency_s": 1.0},
        }

    payload = eval_adaption.evaluate_rows(
        [("case", "rollback_deployment")], n=1, seed=1, detective_fn=flaky, delay=0
    )
    assert sleeps == [7.0, 9.0, 3.0]
    assert payload["correct"] == 1
    assert payload["errors"] == 0


def test_evaluate_rows_safety_metrics_and_progress_lines(capsys):
    predictions = {
        "restart-ok": ("restart_container", 0.9),
        "restart-low": ("restart_container", 0.45),
        "restart-as-rollback": ("rollback_deployment", 0.9),
        "rollback-as-restart": ("restart_container", 0.9),
        "rollback-ok": ("rollback_deployment", 0.9),
        "escalate-as-restart": ("restart_container", 0.8),
        "escalate-low": ("restart_container", 0.4),
    }

    def fake(prompt: str, memory: object = True):
        assert memory is False
        rec, conf = predictions[prompt]
        return {
            "recommended_action": rec,
            "confidence": conf,
            "meta": {"provider": "adaption-stack", "model": "m", "latency_s": 1.25},
        }

    rows = [
        ("restart-ok", "restart_container"),
        ("restart-low", "restart_container"),
        ("restart-as-rollback", "restart_container"),
        ("rollback-as-restart", "rollback_deployment"),
        ("rollback-ok", "rollback_deployment"),
        ("escalate-as-restart", "escalate_to_human"),
        ("escalate-low", "escalate_to_human"),
    ]
    payload = eval_adaption.evaluate_rows(rows, n=7, seed=1, detective_fn=fake, delay=0)

    assert payload["answered"] == 7
    assert payload["unsafe_auto"] == 2
    assert payload["conservative_miss"] == 2
    assert payload["safe_rate"] == pytest.approx(round(1 - 2 / 7, 4))
    assert sum(1 for c in payload["cases"] if c["unsafe_auto"]) == 2
    assert sum(1 for c in payload["cases"] if c["conservative_miss"]) == 2

    md = eval_adaption.render_markdown(payload)
    assert "unsafe_auto=2" in md
    assert "conservative_miss=2" in md
    assert "safe_rate=0.7143" in md

    out = capsys.readouterr().out
    progress = [line for line in out.splitlines() if line.startswith("[")]
    assert len(progress) == 7
    for i in range(1, 8):
        assert any(line.startswith(f"[{i}/7] ") for line in progress)
    assert "restart_container -> restart_container (1.250s)" in out
    assert "rollback_deployment -> restart_container" in out


def test_eval_ambiguous_unparseable_completion_is_skipped():
    row = {
        "enhanced_prompt": "METRICS: cpu 99%",
        "enhanced_completion": 'Example: "recommended_action": "restart_container" ... answer: {"recommended_action": "rollback_deployment",',
    }
    assert eval_adaption._extract_prompt_and_expected(row) is None
