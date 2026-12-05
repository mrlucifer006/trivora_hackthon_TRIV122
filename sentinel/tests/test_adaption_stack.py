"""Tests for Adaption stack resolution in sentinel/adaption_client.py.

Covers the live dashboard bug: GET /stacks/{id} needs the stack UUID, so
without ADAPTION_STACK_ID the client must resolve the stack via
stacks.list() (matching model_id / name), and errors shown on the
dashboard must be short fixed text, never the raw exception message.
No network, Docker, or Ollama: a fake SDK client is injected.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = str(Path(__file__).resolve().parents[2])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sentinel import adaption_client

STACK_UUID = "11111111-2222-3333-4444-555555555555"
RAW_400 = (
    "Error code: 400 - {'statusCode': 400, 'message': "
    "'Validation failed (uuid is expected)'}"
)


class FakeStacks:
    def __init__(self, entries=(), *, list_exc=None, get_exc=None):
        self.entries = list(entries)
        self.list_exc = list_exc
        self.get_exc = get_exc
        self.list_calls = 0
        self.get_calls = []

    def list(self):
        self.list_calls += 1
        if self.list_exc is not None:
            raise self.list_exc
        return list(self.entries)

    def get(self, stack_id):
        self.get_calls.append(stack_id)
        if self.get_exc is not None:
            raise self.get_exc
        for entry in self.entries:
            if getattr(entry, "id", None) == stack_id:
                return entry
        raise RuntimeError(RAW_400)


class FakeClient:
    def __init__(self, stacks):
        self.stacks = stacks


def _entry(**overrides):
    fields = {
        "id": STACK_UUID,
        "model_id": "stack/sentinel-sre",
        "name": "sentinel-sre",
        "model": "glm-5.3-flash",
        "status": "active",
        "agentic_memory": True,
        "self_improvement": False,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    adaption_client.clear_cache()
    monkeypatch.setenv("ADAPTION_API_KEY", "test-secret-key-12345")
    monkeypatch.setenv("ADAPTION_STACK", "stack/sentinel-sre")
    monkeypatch.delenv("ADAPTION_STACK_ID", raising=False)
    yield
    adaption_client.clear_cache()


def test_stack_list_match_by_model_id():
    other = _entry(id="99999999-8888-7777-6666-555555555555", model_id="stack/other", name="other")
    matched = _entry()
    stacks = FakeStacks([other, matched])
    client = FakeClient(stacks)

    res = adaption_client.get_stack_info(client=client, force_refresh=True)

    assert res["available"] is True
    assert res["name"] == "sentinel-sre"
    assert res["model"] == "glm-5.3-flash"
    assert res["status"] == "active"
    assert res["agentic_memory"] is True
    assert res["memory"] is True
    assert res["self_improvement"] is False
    assert res["stack_id"] == STACK_UUID
    assert stacks.list_calls == 1
    # The entry carries full detail, so get() (the old buggy path) is not used.
    assert stacks.get_calls == []


def test_stack_list_match_by_name_after_stack_prefix():
    matched = _entry(model_id="stack/some-other-model", name="sentinel-sre")
    stacks = FakeStacks([matched])
    client = FakeClient(stacks)

    res = adaption_client.get_stack_info(client=client, force_refresh=True)

    assert res["available"] is True
    assert res["name"] == "sentinel-sre"
    assert res["status"] == "active"
    assert stacks.list_calls == 1


def test_stack_id_env_uses_get_with_uuid_and_not_list(monkeypatch):
    monkeypatch.setenv("ADAPTION_STACK_ID", STACK_UUID)
    stacks = FakeStacks([_entry()])
    client = FakeClient(stacks)

    res = adaption_client.get_stack_info(client=client, force_refresh=True)

    assert res["available"] is True
    assert res["name"] == "sentinel-sre"
    assert res["model"] == "glm-5.3-flash"
    assert res["status"] == "active"
    assert res["agentic_memory"] is True
    assert res["self_improvement"] is False
    assert stacks.get_calls == [STACK_UUID]
    assert stacks.list_calls == 0


def test_stack_list_error_is_sanitized_short_fixed_text():
    stacks = FakeStacks(list_exc=RuntimeError(RAW_400))
    client = FakeClient(stacks)

    res = adaption_client.get_stack_info(client=client, force_refresh=True)

    assert res["available"] is False
    assert res["error"] == "unavailable (HTTP 400)"
    assert "Validation failed" not in res["error"]
    assert "uuid is expected" not in res["error"]
    assert "statusCode" not in res["error"]
    assert "test-secret-key-12345" not in res["error"]
    assert len(res["error"]) <= 160


def test_stack_uuid_error_is_sanitized_short_fixed_text(monkeypatch):
    monkeypatch.setenv("ADAPTION_STACK_ID", STACK_UUID)
    stacks = FakeStacks([_entry()], get_exc=RuntimeError(RAW_400))
    client = FakeClient(stacks)

    res = adaption_client.get_stack_info(client=client, force_refresh=True)

    assert res["available"] is False
    assert res["error"] == "unavailable (HTTP 400)"
    assert "Validation failed" not in res["error"]
    assert stacks.get_calls == [STACK_UUID]
    assert stacks.list_calls == 0


def test_stack_list_no_match_is_unavailable():
    stacks = FakeStacks([_entry(model_id="stack/other", name="other")])
    client = FakeClient(stacks)

    res = adaption_client.get_stack_info(client=client, force_refresh=True)

    assert res["available"] is False
    assert res["error"] == "unavailable (not found)"


def test_legacy_stack_info_drops_non_uuid_stack_id():
    info = adaption_client._legacy_stack_info({"stack": "stack/sentinel-sre", "stack_id": "sk-not-a-uuid-secret"})
    assert info["id"] is None and info["stack_id"] is None
    ok = adaption_client._legacy_stack_info({"stack": "stack/sentinel-sre", "stack_id": "840c5c8b-317b-4413-87dd-7ad906c6911b"})
    assert ok["stack_id"] == "840c5c8b-317b-4413-87dd-7ad906c6911b"


class _ResetStacks:
    def __init__(self, entries, new_model_id="stack/sentinel-sre", fail_create=False):
        self.entries, self.new_model_id, self.fail_create = entries, new_model_id, fail_create
        self.deleted, self.created = [], []

    def list(self):
        return list(self.entries)

    def delete(self, stack_id):
        self.deleted.append(stack_id)

    def create(self, **kw):
        if self.fail_create:
            raise RuntimeError("boom secret-key-123")
        self.created.append(kw)
        return SimpleNamespace(id="new-uuid", model_id=self.new_model_id)


def test_reset_stack_memory_recreates_same_stack(monkeypatch):
    monkeypatch.setenv("ADAPTION_STACK", "stack/sentinel-sre")
    old = SimpleNamespace(id="old-uuid", model_id="stack/sentinel-sre", name="sentinel-sre", model="glm-5.3-flash",
                          tools=[SimpleNamespace(server_label="slack")], agentic_memory=True, self_improvement=False)
    other = SimpleNamespace(id="x", model_id="stack/other", name="other")
    stacks = _ResetStacks([other, old])
    res = adaption_client.reset_stack_memory(client=SimpleNamespace(stacks=stacks))
    assert res == {"ok": True, "model_id": "stack/sentinel-sre"}
    assert stacks.deleted == ["old-uuid"]
    assert stacks.created == [{"name": "sentinel-sre", "model": "glm-5.3-flash", "tools": ["slack"],
                               "agentic_memory": True, "self_improvement": False, "status": "active"}]


def test_reset_stack_memory_failures_never_raise_or_leak(monkeypatch):
    monkeypatch.setenv("ADAPTION_STACK", "stack/sentinel-sre")
    assert adaption_client.reset_stack_memory(client=SimpleNamespace(stacks=_ResetStacks([])))["error"] == "stack not found"
    old = SimpleNamespace(id="old", model_id="stack/sentinel-sre", name="sentinel-sre", model="m")
    res = adaption_client.reset_stack_memory(client=SimpleNamespace(stacks=_ResetStacks([old], fail_create=True)))
    assert res == {"ok": False, "error": "reset failed (RuntimeError)"}
    res = adaption_client.reset_stack_memory(client=SimpleNamespace(stacks=_ResetStacks([old], new_model_id="stack/sentinel-sre-2")))
    assert res["ok"] is False and "different model_id" in res["error"]
