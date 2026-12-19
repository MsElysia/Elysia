"""Controlled fact API refusal on unavailable durable storage."""
import copy

import pytest

from test_control_panel_restricted_runtime import (
    _auth, _memory, _panel, ORIGINAL, CORRECTED, OTHER_WORDING,
)
from test_memory_storage_admission import _files, _link


def _assert_refusal(response, tmp_path):
    assert response.status_code == 503
    assert response.is_json
    body = response.get_json()
    assert body["ok"] is False
    assert body["error"] == "persistence_unavailable"
    assert "storage" in body["detail"].lower()
    assert "reopen" in body["detail"].lower()
    assert str(tmp_path) not in response.get_data(as_text=True)
    assert ORIGINAL not in body["detail"]
    assert CORRECTED not in body["detail"]
    assert "fact" not in body and "memory_store" not in body


@pytest.mark.parametrize("operation", ["save", "legacy_correct", "reviewed_correct"])
@pytest.mark.parametrize("suppressed", [False, True])
def test_refusal_preserves_history_and_explicit_recovery(tmp_path, operation, suppressed, monkeypatch):
    directory = tmp_path / "configured" / "memory"
    path = directory / "guardian_memory.json"
    memory = _memory(path)
    panel = _panel(memory, config={"contained_startup": True, "memory_filepath": str(path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    saved = client.post("/api/restricted/v1/facts", headers=headers, json={"statement": ORIGINAL})
    assert saved.status_code == 201
    fact_id = saved.get_json()["fact"]["fact_id"]
    prior = copy.deepcopy(memory.memory_log)
    outside = tmp_path / "separate"
    directory.rename(outside)
    (outside / "unrelated.txt").write_text("synthetic sentinel")
    _link(directory, outside, directory=True)
    before = _files(outside)
    if operation == "save":
        route, payload = "/api/restricted/v1/facts", {"statement": CORRECTED}
    else:
        route = f"/api/restricted/v1/facts/{fact_id}/corrections"
        payload = {"statement": CORRECTED}
        if operation == "reviewed_correct":
            payload.update(expected_revision=1, expected_statement=ORIGINAL)
    assert client.post(route, json=payload).status_code == 401
    assert client.post(route, headers=headers, json={"statement": ""}).status_code == 400
    with monkeypatch.context() as patch:
        if suppressed:
            patch.setattr(memory, "remember", lambda **kwargs: None)
        _assert_refusal(client.post(route, headers=headers, json=payload), tmp_path)
    assert memory.persistence_blocked
    assert memory.memory_log == prior
    assert _files(outside) == before
    _assert_refusal(client.post("/api/restricted/v1/facts/retrieve", headers=headers,
                                json={"query": OTHER_WORDING}), tmp_path)
    _assert_refusal(client.get(f"/api/restricted/v1/facts/{fact_id}/history", headers=headers), tmp_path)
    directory.unlink()
    outside.rename(directory)
    _assert_refusal(client.post(route, headers=headers, json=payload), tmp_path)
    assert _files(directory) == before
    memory.load()
    assert not memory.persistence_blocked
    corrected = client.post(f"/api/restricted/v1/facts/{fact_id}/corrections",
                            headers=headers, json={"statement": CORRECTED,
                                                   "expected_revision": 1, "expected_statement": ORIGINAL})
    assert corrected.status_code == 200
    reopened = _panel(_memory(path), config={"contained_startup": True, "memory_filepath": str(path)})
    result = reopened.app.test_client().post("/api/restricted/v1/facts/retrieve",
                                             headers=_auth(reopened), json={"query": OTHER_WORDING})
    assert result.status_code == 200
    assert [(r["revision"], r["statement"]) for r in result.get_json()["matches"]] == [(2, CORRECTED)]


def test_unavailable_at_initial_load_is_not_empty_history(tmp_path):
    path = tmp_path / "configured" / "guardian_memory.json"
    path.mkdir(parents=True)
    (path / "sentinel.txt").write_text("synthetic sentinel")
    before = _files(path.parent)
    memory = _memory(path)
    assert memory.persistence_blocked
    panel = _panel(memory, config={"contained_startup": True, "memory_filepath": str(path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    correction = "/api/restricted/v1/facts/fact_aaaaaaaaaaaaaaaa/corrections"
    _assert_refusal(client.post(correction, headers=headers,
                                json={"statement": CORRECTED}), tmp_path)
    _assert_refusal(client.post("/api/restricted/v1/facts", headers=headers,
                                json={"statement": ORIGINAL}), tmp_path)
    assert _files(path.parent) == before
    assert memory.memory_log == []


def test_existing_suppressed_remember_fallback_still_commits_ordinary_fact(tmp_path, monkeypatch):
    path = tmp_path / "configured" / "guardian_memory.json"
    memory = _memory(path)
    panel = _panel(memory, config={"contained_startup": True, "memory_filepath": str(path)})
    monkeypatch.setattr(memory, "remember", lambda **kwargs: None)
    client = panel.app.test_client()
    saved = client.post("/api/restricted/v1/facts", headers=_auth(panel), json={"statement": ORIGINAL})
    assert saved.status_code == 201
    assert saved.get_json()["persistence_verified"] is True
    reopened = _memory(path)
    assert reopened.memory_log == memory.memory_log
    assert len(reopened.memory_log) == 1
