"""Missing authority history must not masquerade as a new review store."""
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from project_guardian.approval_store import ApprovalStore
from project_guardian.review_queue import ReviewQueue
from project_guardian.ui import app as ui


@pytest.mark.parametrize("prior_decision", ["deny", "approve"])
@pytest.mark.parametrize("damage", ["missing", "empty-map", "partial-map"])
@pytest.mark.parametrize("decision", ["deny", "approve"])
def test_known_missing_history_requires_restoration(tmp_path, monkeypatch, prior_decision, damage, decision):
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    monkeypatch.setattr(ui, "review_queue", queue)
    monkeypatch.setattr(ui, "approval_store", store)
    client = TestClient(ui.app, client=("127.0.0.1", 12345))
    prior = queue.enqueue("Synthetic", "draft_review", {"draft": "one"})
    other = queue.enqueue("Synthetic", "draft_review", {"draft": "other"})
    pending = queue.enqueue("Synthetic", "draft_review", {"draft": "two"})
    assert client.post(f"/reviews/{prior}/{prior_decision}").status_code == 200
    assert client.post(f"/reviews/{other}/deny").status_code == 200
    original = store.store_file.read_bytes()
    retained = tmp_path / "retained-original.json"
    if damage == "missing":
        store.store_file.rename(retained)
        expected = None
    else:
        retained.write_bytes(original)
        records = json.loads(original)
        del records[prior]
        expected = json.dumps(records if damage == "partial-map" else {}).encode()
        store.store_file.write_bytes(expected)
    # Reopen both stores, so refusal cannot depend on process-local state.
    queue = ReviewQueue(queue.queue_file)
    store = ApprovalStore(store.store_file)
    monkeypatch.setattr(ui, "review_queue", queue)
    monkeypatch.setattr(ui, "approval_store", store)
    before = queue.queue_file.read_bytes()
    response = client.post(f"/reviews/{pending}/{decision}")
    assert response.status_code == 503
    assert "restore verified history" in response.json()["detail"]
    assert client.get(f"/reviews/{pending}").status_code == 503
    assert queue.queue_file.read_bytes() == before
    assert (store.store_file.read_bytes() if store.store_file.exists() else None) == expected
    assert retained.read_bytes() == original
    assert not store.store_file.with_suffix(".tmp").exists()
    assert not store.is_approved(pending, {"draft": "two"})
    assert not store.is_approved(prior, {"draft": "one"})
    # Explicit verified restoration allows the real handler to add a decision,
    # without rewriting the queue prefix or changing either retained record.
    store.store_file.write_bytes(retained.read_bytes())
    assert client.post(f"/reviews/{pending}/{decision}").status_code == 200
    after = json.loads(store.store_file.read_bytes())
    assert all(after[k] == v for k, v in json.loads(original).items())
    assert after[pending]["approved"] is (decision == "approve")
    assert queue.queue_file.read_bytes().startswith(before)
    assert retained.read_bytes() == original


def test_queue_first_failure_requires_reconciliation_before_next_decision(tmp_path, monkeypatch):
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    monkeypatch.setattr(ui, "review_queue", queue)
    monkeypatch.setattr(ui, "approval_store", store)
    client = TestClient(ui.app, client=("127.0.0.1", 12345))
    first = queue.enqueue("Synthetic", "draft_review", {})
    failed = queue.enqueue("Synthetic", "draft_review", {})
    next_id = queue.enqueue("Synthetic", "draft_review", {})
    assert client.post(f"/reviews/{first}/deny").status_code == 200
    original = store.store_file.read_bytes()
    with patch.object(store, "_save_store", side_effect=OSError("synthetic write failure")):
        assert client.post(f"/reviews/{failed}/deny").status_code == 500
    assert queue.get_request(failed).status == "denied"
    assert store.store_file.read_bytes() == original
    before = queue.queue_file.read_bytes()
    for decision in ("approve", "deny"):
        assert client.post(f"/reviews/{next_id}/{decision}").status_code == 503
        assert queue.queue_file.read_bytes() == before
        assert store.store_file.read_bytes() == original
        assert not store.is_approved(failed)
        assert not store.is_approved(next_id)


def test_incomplete_queue_cannot_prove_first_use(tmp_path, monkeypatch):
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    monkeypatch.setattr(ui, "review_queue", queue)
    monkeypatch.setattr(ui, "approval_store", store)
    pending = queue.enqueue("Synthetic", "draft_review", {})
    with queue.queue_file.open("ab") as f:
        f.write(b'not a valid complete record\n')
    before = queue.queue_file.read_bytes()
    client = TestClient(ui.app, client=("127.0.0.1", 12345))
    assert client.post(f"/reviews/{pending}/deny").status_code == 503
    assert queue.queue_file.read_bytes() == before
    assert not store.store_file.exists()


def test_conflicting_restored_decision_is_not_reconciliation(tmp_path, monkeypatch):
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    monkeypatch.setattr(ui, "review_queue", queue)
    monkeypatch.setattr(ui, "approval_store", store)
    client = TestClient(ui.app, client=("127.0.0.1", 12345))
    prior = queue.enqueue("Synthetic", "draft_review", {})
    pending = queue.enqueue("Synthetic", "draft_review", {})
    assert client.post(f"/reviews/{prior}/approve").status_code == 200
    original = store.store_file.read_bytes()
    conflicting = json.loads(original)
    conflicting[prior]["approved"] = False
    conflicting[prior]["context_hash"] = ""
    store.store_file.write_text(json.dumps(conflicting), encoding="utf-8")
    before = queue.queue_file.read_bytes(), store.store_file.read_bytes()
    assert client.get(f"/reviews/{prior}").status_code == 503
    assert client.post(f"/reviews/{pending}/deny").status_code == 503
    assert (queue.queue_file.read_bytes(), store.store_file.read_bytes()) == before
    store.store_file.write_bytes(original)
    assert client.post(f"/reviews/{pending}/deny").status_code == 200
