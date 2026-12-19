"""Preserve approval audit bytes and pending reviews when durable history is damaged."""
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from project_guardian.approval_store import ApprovalStore
from project_guardian.review_queue import ReviewQueue
from project_guardian.ui import app as ui


def _damage(healthy, kind):
    records = json.loads(healthy)
    key = next(iter(records))
    if kind == "truncated":
        return healthy[:-2]
    if kind == "encoding":
        return b"\xff\xfe"
    if kind == "empty":
        return b""
    if kind == "root":
        return b"[]"
    if kind == "duplicate":
        return ("{" + json.dumps(key) + ":" + json.dumps(records[key]) + ","
                + json.dumps(key) + ":" + json.dumps(records[key]) + "}").encode()
    if kind == "identity":
        records[key]["request_id"] = "different-synthetic-id"
    elif kind == "boolean":
        records[key]["approved"] = "true"
    elif kind == "schema":
        del records[key]["notes"]
    elif kind == "context":
        records[key]["context_hash"] = "invalid"
    else:
        raise AssertionError(kind)
    return json.dumps(records).encode()


@pytest.mark.parametrize("kind", [
    "truncated", "encoding", "empty", "root", "duplicate",
    "identity", "boolean", "schema", "context",
])
def test_damaged_history_refuses_all_decisions_and_preserves_bytes(tmp_path, kind, monkeypatch):
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    monkeypatch.setattr(ui, "review_queue", queue)
    monkeypatch.setattr(ui, "approval_store", store)
    prior = queue.enqueue("Synthetic", "draft_review", {"draft": "one"})
    pending = queue.enqueue("Synthetic", "draft_review", {"draft": "two"})
    client = TestClient(ui.app, client=("127.0.0.1", 12345))
    assert client.post(f"/reviews/{prior}/deny", data={"notes":"synthetic denial"}).status_code == 200
    healthy = store.store_file.read_bytes()
    damaged = _damage(healthy, kind)
    store.store_file.write_bytes(damaged)
    queue_before = queue.queue_file.read_bytes()
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_bytes(b"unrelated")
    view = client.get(f"/reviews/{pending}")
    assert view.status_code == 503
    assert view.json()["detail"] == "Approval history unavailable; restore verified history before retrying"
    for decision in ("deny", "approve"):
        result = client.post(f"/reviews/{pending}/{decision}", data={"notes":"synthetic"})
        assert result.status_code == 503
        assert result.json()["detail"] == "Approval history unavailable; restore verified history before retrying"
        assert str(tmp_path) not in result.text
        assert store.store_file.read_bytes() == damaged
        assert queue.queue_file.read_bytes() == queue_before
        assert queue.get_request(pending).status == "pending"
        assert not store.is_approved(pending, {"draft": "two"})
        assert not store.is_approved(prior, {"draft": "one"})
        assert not store.store_file.with_suffix(".tmp").exists()
    # Operator-style explicit restoration of the known synthetic original,
    # not automatic repair, allows a fresh denial and preserves the prior one.
    store.store_file.write_bytes(healthy)
    result = client.post(f"/reviews/{pending}/deny", data={"notes":"recovered"})
    assert result.status_code == 200
    reopened = ApprovalStore(store.store_file)
    assert reopened.get_approval(prior).approved is False
    assert reopened.get_approval(pending).approved is False
    assert sentinel.read_bytes() == b"unrelated"


def test_unreadable_history_is_not_absence(tmp_path, monkeypatch):
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    store.deny("prior")
    pending = queue.enqueue("Synthetic", "draft_review", {})
    monkeypatch.setattr(ui, "review_queue", queue)
    monkeypatch.setattr(ui, "approval_store", store)
    before_store = store.store_file.read_bytes()
    before_queue = queue.queue_file.read_bytes()
    original = open

    def unreadable(path, *args, **kwargs):
        if path == store.store_file:
            raise PermissionError("synthetic private path")
        return original(path, *args, **kwargs)

    with patch("project_guardian.approval_store.open", side_effect=unreadable, create=True):
        client = TestClient(ui.app, client=("127.0.0.1", 12345))
        result = client.post(f"/reviews/{pending}/deny")
        assert result.status_code == 503
        assert "synthetic private path" not in result.text
        assert store.is_approved("prior") is False
    assert store.store_file.read_bytes() == before_store
    assert queue.queue_file.read_bytes() == before_queue


def test_direct_store_does_not_infer_authority_or_overwrite_damaged_map(tmp_path):
    from project_guardian.approval_store import ApprovalHistoryUnavailable

    path = tmp_path / "approvals.json"
    store = ApprovalStore(path)
    context = {"draft": "synthetic"}
    assert store.approve("valid", context=context)
    assert store.deny("prior")
    healthy = path.read_bytes()
    records = json.loads(healthy)
    records["prior"]["approved"] = 1
    bad = json.dumps(records).encode()
    path.write_bytes(bad)
    assert not store.is_approved("valid", context=context)
    for action in (lambda: store.get_approval("missing"),
                   lambda: store.deny("new"),
                   lambda: store.approve("new", context=context)):
        with pytest.raises(ApprovalHistoryUnavailable):
            action()
        assert path.read_bytes() == bad
        assert not path.with_suffix(".tmp").exists()
    path.write_bytes(healthy)
    assert store.is_approved("valid", context=context)
    assert store.is_approved("valid", context={"draft": "different"}) is False
    assert store.deny("prior") is False
    assert store.approve("prior", context=context) is False
    assert path.read_bytes() == healthy


def test_genuinely_absent_store_can_be_initialized(tmp_path):
    path = tmp_path / "approvals.json"
    store = ApprovalStore(path)
    assert store.get_approval("new") is None
    assert store.is_approved("new") is False
    assert store.deny("new")
    assert ApprovalStore(path).get_approval("new").approved is False
