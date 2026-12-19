"""Exercise the existing review routes with real disposable stores.

The complete UI app has a separate import blocker. Extract only the two exact
async definitions with their decorators in a minimal FastAPI app; no substitute
decision logic. Direct calls also cover persistence fault injection.
"""
import ast
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import httpx
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse

from project_guardian.approval_store import ApprovalStore, ApprovalHistoryUnavailable
from project_guardian.review_queue import ReviewQueue, ReviewQueueStorageUnavailable


@pytest.fixture
def endpoints(tmp_path):
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    source = Path(__file__).resolve().parents[1] / "project_guardian/ui/app.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names = {"approve_review", "deny_review"}
    declared = [node for node in tree.body
                if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
    assert {node.name for node in declared} == names
    scope = dict(app=FastAPI(), Request=Request, Form=Form,
                 HTTPException=HTTPException, JSONResponse=JSONResponse,
                 ApprovalHistoryUnavailable=ApprovalHistoryUnavailable,
                 ReviewQueueStorageUnavailable=ReviewQueueStorageUnavailable,
                 review_queue=queue, approval_store=store)
    exec(compile(ast.Module(body=declared, type_ignores=[]), str(source), "exec"), scope)
    return queue, store, scope


def snapshot(queue, store):
    return tuple(p.read_bytes() if p.exists() else None
                 for p in (queue.queue_file, store.store_file))


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_valid_decision_persists_matching_provenance(endpoints, decision):
    queue, store, routes = endpoints
    context = {"target": "example.com", "nested": {"a": None}}
    request_id = queue.enqueue("WebReader", "network_access", context)
    before = queue.queue_file.read_bytes()
    result = asyncio.run(routes[decision + "_review"](
        request_id, notes="reviewed", approver="reviewer"))
    status = "approved" if decision == "approve" else "denied"
    assert result.status_code == 200 and json.loads(result.body)["status"] == status
    reopened = ReviewQueue(queue.queue_file)
    request = reopened.get_request(request_id)
    approval = ApprovalStore(store.store_file).get_approval(request_id)
    assert request.status == status and request.context == context
    assert request.approver == approval.approver == "reviewer"
    assert request.notes == approval.notes == "reviewed"
    assert approval.approved is (decision == "approve")
    assert store.is_approved(request_id, context=context) is (decision == "approve")
    assert not store.is_approved(request_id, context={"target": "other.example.com"})
    assert queue.queue_file.read_bytes().startswith(before)
    assert reopened.list_pending() == []


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("approver", ["", "   ", "\t\n", None])
def test_invalid_provenance_has_no_side_effects(endpoints, decision, approver):
    queue, store, routes = endpoints
    request_id = queue.enqueue("WebReader", "network_access", {"target": "example.com"})
    before = snapshot(queue, store)
    with pytest.raises(HTTPException) as rejected:
        asyncio.run(routes[decision + "_review"](request_id, notes="test", approver=approver))
    assert rejected.value.status_code == 400
    assert snapshot(queue, store) == before
    assert queue.get_request(request_id).status == "pending"
    assert store.get_approval(request_id) is None


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_queue_rejection_cannot_write_authority_or_report_success(endpoints, decision):
    queue, store, routes = endpoints
    request_id = queue.enqueue("WebReader", "network_access", {})
    before = snapshot(queue, store)
    with patch.object(queue, "update_status", return_value=False) as rejected:
        with pytest.raises(HTTPException) as error:
            asyncio.run(routes[decision + "_review"](request_id, notes="", approver="reviewer"))
        assert rejected.call_count == 1
    assert 400 <= error.value.status_code < 600
    assert snapshot(queue, store) == before


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("existing", ["queue-final", "store-final"])
def test_finalized_state_is_not_reversed_or_completed_by_inference(endpoints, decision, existing):
    queue, store, routes = endpoints
    request_id = queue.enqueue("WebReader", "network_access", {})
    if existing == "queue-final":
        assert queue.update_status(request_id, "denied", approver="original")
    else:
        assert store.deny(request_id, approver="original")
    before = snapshot(queue, store)
    with pytest.raises(HTTPException) as error:
        asyncio.run(routes[decision + "_review"](request_id, notes="", approver="new"))
    assert 400 <= error.value.status_code < 600
    assert snapshot(queue, store) == before


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_fsync_failure_has_no_authority_or_success(endpoints, decision):
    queue, store, routes = endpoints
    request_id = queue.enqueue("WebReader", "network_access", {})
    before = queue.queue_file.read_bytes()
    with patch("project_guardian.review_queue.os.fsync", side_effect=OSError("fixture fault")):
        with pytest.raises(HTTPException) as error:
            asyncio.run(routes[decision + "_review"](request_id, notes="", approver="reviewer"))
    assert error.value.status_code == 500
    assert store.get_approval(request_id) is None
    assert queue.queue_file.read_bytes().startswith(before)
    # The append may have reached storage before fsync failed. Don't retry a
    # terminal decision or create authority solely from the queue.
    final = queue.get_request(request_id)
    assert final.status == ("approved" if decision == "approve" else "denied")
    after = snapshot(queue, store)
    with pytest.raises(HTTPException):
        asyncio.run(routes[decision + "_review"](request_id, notes="", approver="reviewer"))
    assert snapshot(queue, store) == after


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_normalized_provenance_is_identical_in_both_records(endpoints, decision):
    queue, store, routes = endpoints
    request_id = queue.enqueue("WebReader", "network_access", {})
    notes = "n" * 1200
    result = asyncio.run(routes[decision + "_review"](
        request_id, notes=notes, approver="  " + "r" * 120 + "  "))
    assert result.status_code == 200
    final = queue.get_request(request_id)
    record = store.get_approval(request_id)
    assert final.approver == record.approver == "r" * 100
    assert final.notes == record.notes == "n" * 1000


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_invalid_notes_and_missing_request_do_not_write(endpoints, decision):
    queue, store, routes = endpoints
    request_id = queue.enqueue("WebReader", "network_access", {})
    before = snapshot(queue, store)
    with pytest.raises(HTTPException) as rejected:
        asyncio.run(routes[decision + "_review"](request_id, notes=None, approver="reviewer"))
    assert rejected.value.status_code == 400
    with pytest.raises(HTTPException) as missing:
        asyncio.run(routes[decision + "_review"]("unknown", notes="", approver="reviewer"))
    assert missing.value.status_code == 404
    assert snapshot(queue, store) == before


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("failure", ["rejected", "unavailable"])
def test_authority_write_failure_cannot_report_success_or_infer_approval(endpoints, decision, failure):
    queue, store, routes = endpoints
    context = {"target": "example.com"}
    request_id = queue.enqueue("WebReader", "network_access", context)
    before = queue.queue_file.read_bytes()
    fault = {"return_value": False} if failure == "rejected" else {"side_effect": OSError("fixture failure")}
    with patch.object(store, decision, **fault):
        with pytest.raises(HTTPException) as error:
            asyncio.run(routes[decision + "_review"](request_id, notes="", approver="reviewer"))
    assert error.value.status_code == (409 if failure == "rejected" else 500)
    assert store.get_approval(request_id) is None
    assert store.is_approved(request_id, context=context) is False
    # Two separate files are not a transaction. Never roll back audit history
    # or infer authorization from a terminal queue row.
    assert queue.queue_file.read_bytes().startswith(before)
    assert queue.get_request(request_id).status == ("approved" if decision == "approve" else "denied")
    after = snapshot(queue, store)
    with pytest.raises(HTTPException):
        asyncio.run(routes[decision + "_review"](request_id, notes="", approver="reviewer"))
    assert snapshot(queue, store) == after


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("encoding", ["urlencoded", "multipart"])
@pytest.mark.parametrize("fields,expected", [
    ([], "human"),
    ([("approver", "")], None),
    ([("approver", "  \t")], None),
    ([("approver", " reviewer ")], "reviewer"),
    ([("approver", ""), ("approver", "reviewer")], None),
    ([("approver", "reviewer"), ("approver", "")], None),
])
def test_http_form_provenance(endpoints, decision, encoding, fields, expected):
    from urllib.parse import urlencode

    queue, store, routes = endpoints
    context = {"target": "example.com"}
    request_id = queue.enqueue("WebReader", "network_access", context)
    before = snapshot(queue, store)
    fields = [("notes", "reviewed")] + fields
    if encoding == "urlencoded":
        payload = dict(content=urlencode(fields),
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    else:
        payload = dict(files=[(name, (None, value)) for name, value in fields])

    async def post():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=routes["app"]),
            base_url="http://test",
        ) as client:
            return await client.post(f"/reviews/{request_id}/{decision}", **payload)

    response = asyncio.run(post())
    if expected is None:
        assert response.status_code == 400
        assert snapshot(queue, store) == before
        assert queue.get_request(request_id).status == "pending"
        assert store.get_approval(request_id) is None
    else:
        assert response.status_code == 200
        final = ReviewQueue(queue.queue_file).get_request(request_id)
        record = ApprovalStore(store.store_file).get_approval(request_id)
        assert final.status == ("approved" if decision == "approve" else "denied")
        assert final.context == context
        assert final.approver == record.approver == expected
        assert final.notes == record.notes == "reviewed"
        assert record.approved is (decision == "approve")
