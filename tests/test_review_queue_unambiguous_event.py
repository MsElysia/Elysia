"""Raw duplicate event names must not create authority or revive queue history."""
import ast
import asyncio
import json
from pathlib import Path
from typing import Any, Dict

import httpx
import pytest
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from project_guardian.approval_store import ApprovalHistoryUnavailable, ApprovalStore
from project_guardian.review_queue import ReviewQueue, ReviewQueueStorageUnavailable


CONTEXT = {"target": "synthetic 水", "nested": [{"origin": "synthetic"}],
           "left": {"shared": 1}, "right": {"shared": 2}}
PRIVATE = "PRIVATE_SYNTHETIC_REVIEW_VALUE"


def snapshot(queue, store):
    return tuple(p.read_bytes() if p.exists() else None
                 for p in (queue.queue_file, store.store_file))


def append(queue, raw):
    with queue.queue_file.open("ab") as f:
        f.write(raw + b"\n")


def row(queue, key):
    return json.dumps(queue.get_request(key).to_dict()).encode()


def duplicate(raw, name, value, alias=None, *, last=False):
    """Insert a raw member, preserving the genuine event's other bytes."""
    key = alias if alias is not None else json.dumps(name)
    member = (key + ": " + json.dumps(value)).encode()
    return raw[:-1] + b", " + member + b"}" if last else b"{" + member + b", " + raw[1:]


@pytest.fixture
def stores(tmp_path):
    return ReviewQueue(tmp_path / "queue.jsonl"), ApprovalStore(tmp_path / "approvals.json")


@pytest.fixture
def http(stores, tmp_path):
    # Full app startup has a known unrelated import blocker. Compile the exact
    # decorated handlers and local middleware, with genuine stores/templates.
    queue, store = stores
    root = Path(__file__).resolve().parents[1]
    source = root / "project_guardian/ui/app.py"
    names = {"approve_review", "deny_review", "list_reviews", "local_only_middleware",
             "is_loopback", "_render_template", "_redact_sensitive_context"}
    nodes = [n for n in ast.parse(source.read_text(encoding="utf-8")).body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert {n.name for n in nodes} == names
    app = FastAPI()
    scope = dict(app=app, Request=Request, Form=Form, HTTPException=HTTPException,
                 JSONResponse=JSONResponse, HTMLResponse=HTMLResponse,
                 ApprovalHistoryUnavailable=ApprovalHistoryUnavailable,
                 ReviewQueueStorageUnavailable=ReviewQueueStorageUnavailable,
                 FASTAPI_AVAILABLE=True, templates=Jinja2Templates(directory=root / "project_guardian/ui/templates"),
                 project_root=tmp_path, review_queue=queue, approval_store=store,
                 json=json, Dict=Dict, Any=Any)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), scope)
    return app, scope


def request(app, path, method="GET"):
    async def run():
        async with httpx.AsyncClient(base_url="http://test",
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))) as client:
            return await client.request(method, path, data={"approver": "synthetic-reviewer"})
    return asyncio.run(run())


def complete_available(queue):
    try:
        queue.list_requests()
        return True
    except ValueError as exc:
        assert PRIVATE not in str(exc)
        return False


def quarantine(queue, keys, healthy):
    assert not complete_available(queue)
    assert all(queue.get_request(key) is None for key in keys)
    assert {r.request_id for r in queue.list_pending()} == {healthy}
    for key in keys:
        assert not queue.update_status(key, "approved", approver="synthetic")


def terminal_fixture(queue, key):
    before = queue.queue_file.read_bytes()
    assert queue.update_status(key, "approved", approver="synthetic-original", notes="reviewed")
    terminal = queue.queue_file.read_bytes().splitlines()[-1]
    # Only disposable fixture bytes are restored to construct the raw event.
    queue.queue_file.write_bytes(before)
    return terminal


@pytest.mark.parametrize("case", ["status", "status-equal", "escaped-status", "context",
    "context-equal", "escaped-context", "nested", "escaped-nested", "nested-equal",
    "approver", "notes", "updated-at", "escaped-approver", "same-id", "escaped-id"])
def test_terminal_duplicate_quarantines_before_and_after_replay(stores, case):
    queue, store = stores
    key = queue.enqueue("synthetic-component", "synthetic-action", CONTEXT)
    healthy = queue.enqueue("synthetic-component", "synthetic-action", {})
    terminal = terminal_fixture(queue, key)
    if case == "status":
        raw = duplicate(terminal, "status", "denied")
    elif case == "status-equal":
        raw = duplicate(terminal, "status", "approved")
    elif case == "escaped-status":
        raw = duplicate(terminal, "status", "denied", r'"st\u0061tus"')
    elif case.startswith("context") or case == "escaped-context":
        raw = duplicate(terminal, "context", CONTEXT if case == "context-equal" else {"target": PRIVATE},
                        r'"cont\u0065xt"' if case == "escaped-context" else None)
    elif "nested" in case:
        alias = r'"or\u0069gin"' if case == "escaped-nested" else '"origin"'
        value = "synthetic" if case == "nested-equal" else PRIVATE
        raw = terminal.replace(b'{"origin":', ("{" + alias + ": " + json.dumps(value) + ', "origin":').encode())
        assert raw != terminal
    elif case in ("same-id", "escaped-id"):
        raw = duplicate(terminal, "request_id", key, r'"request_\u0069d"' if case == "escaped-id" else None)
    else:
        name = {"updated-at": "updated_at", "escaped-approver": "approver"}.get(case, case)
        raw = duplicate(terminal, name, PRIVATE, r'"appr\u006fver"' if case == "escaped-approver" else None)
    # All these cases decode exactly to the previously valid terminal event on BASE.
    assert json.loads(raw) == json.loads(terminal)
    append(queue, raw)
    assert store.approve(key, approver="independent-synthetic", context=CONTEXT)
    before = snapshot(queue, store)
    quarantine(queue, [key], healthy)
    quarantine(ReviewQueue(queue.queue_file), [key], healthy)
    assert snapshot(queue, store) == before
    # Later genuine terminal and pending events cannot reanimate a damaged ID.
    append(queue, terminal)
    append(queue, json.dumps({k: v for k, v in json.loads(terminal).items()
                             if k not in ("approver", "notes", "updated_at")} | {"status": "pending"}).encode())
    after = snapshot(queue, store)
    quarantine(ReviewQueue(queue.queue_file), [key], healthy)
    assert snapshot(queue, store) == after
    assert ApprovalStore(store.store_file).is_approved(key, context=CONTEXT)


@pytest.mark.parametrize("case", ["distinct-first", "distinct-last", "escaped-distinct",
    "malformed-first", "malformed-last", "blank-first", "blank-last", "nested-id-not-owner",
    "three-identities"])
def test_every_top_level_identity_quarantined_not_nested(stores, case):
    queue, store = stores
    a = queue.enqueue("component", "action", {})
    b = queue.enqueue("component", "action", {})
    c = queue.enqueue("component", "action", {})
    healthy = queue.enqueue("component", "action", {})
    terminal = terminal_fixture(queue, b)
    keys = [b]
    if case.startswith("distinct") or case == "escaped-distinct":
        raw = duplicate(terminal, "request_id", a,
                        r'"request_\u0069d"' if case == "escaped-distinct" else None,
                        last=case == "distinct-last")
        keys.append(a)
    elif case == "three-identities":
        raw = duplicate(duplicate(terminal, "request_id", a), "request_id", c, r'"request_\u0069d"')
        keys.extend([a, c])
    elif case == "nested-id-not-owner":
        # A shadowed context contains a nested ID but that is not a queue member.
        raw = duplicate(terminal, "context", {"request_id": a, "nested": {"request_id": c}})
    else:
        v = {"malformed": a} if case.startswith("malformed") else "  "
        raw = duplicate(terminal, "request_id", v, last=case.endswith("last"))
    append(queue, raw)
    before = snapshot(queue, store)
    for _ in range(2):
        reopened = ReviewQueue(queue.queue_file)
        assert not complete_available(reopened)
        assert all(reopened.get_request(key) is None for key in keys)
        expected = {a, b, c, healthy} - set(keys)
        assert {r.request_id for r in reopened.list_pending()} == expected
        assert all(not reopened.update_status(key, "denied") for key in keys)
    assert snapshot(queue, store) == before
    append(queue, terminal)
    assert all(ReviewQueue(queue.queue_file).get_request(key) is None for key in keys)


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("case", ["status", "escaped-id", "nested"])
def test_duplicate_initial_event_cannot_create_authority(stores, http, decision, case):
    queue, store = stores
    app, scope = http
    key = queue.enqueue("component", "synthetic-action", CONTEXT)
    initial = queue.queue_file.read_bytes().rstrip(b"\n")
    if case == "status":
        raw = duplicate(initial, "status", "pending")
    elif case == "escaped-id":
        raw = duplicate(initial, "request_id", key, r'"request_\u0069d"')
    else:
        raw = initial.replace(b'{"origin":', b'{"origin": "PRIVATE_SYNTHETIC_REVIEW_VALUE", "origin":')
    assert raw != initial and json.loads(raw) == json.loads(initial)
    queue.queue_file.write_bytes(raw + b"\n")
    healthy = queue.enqueue("component", "action", {})
    before = snapshot(queue, store)
    observations = []
    for _ in range(2):
        scope["review_queue"] = ReviewQueue(queue.queue_file)
        scope["approval_store"] = ApprovalStore(store.store_file)
        listing = request(app, "/reviews?status=all")
        response = request(app, f"/reviews/{key}/{decision}", "POST")
        sibling = request(app, f"/reviews/{healthy}/{decision}", "POST")
        observations.append((listing.status_code, response.status_code, sibling.status_code))
        assert PRIVATE not in listing.text + response.text + sibling.text
    assert observations == [(503, 404, 503)] * 2
    assert snapshot(queue, store) == before
    assert store.get_approval(key) is None
    assert store.get_approval(healthy) is None


@pytest.mark.parametrize("raw", [b'{"context":{"request_id":"nested","request_id":"nested"}}',
                                  b'{"request_id":null,"request_id":false}',
                                  b'{"unknown":1,"unknown":1}', b'{broken}', b'\xff'])
def test_no_attributable_identity_keeps_healthy_points(stores, raw):
    queue, store = stores
    healthy = queue.enqueue("component", "action", {})
    append(queue, raw)
    before = snapshot(queue, store)
    reopened = ReviewQueue(queue.queue_file)
    assert not complete_available(reopened)
    assert reopened.get_request(healthy).status == "pending"
    assert [r.request_id for r in reopened.list_pending()] == [healthy]
    assert snapshot(queue, store) == before


def test_torn_tail_original_fence(stores):
    queue, store = stores
    key = queue.enqueue("component", "action", {})
    with queue.queue_file.open("ab") as f:
        f.write(b'{"request_id":')
    before = snapshot(queue, store)
    assert not complete_available(queue)
    assert queue.get_request(key) is None and queue.list_pending() == []
    assert not queue.update_status(key, "approved")
    assert snapshot(queue, store) == before


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_normal_unicode_and_legacy_pending_decision_binding(stores, http, decision):
    queue, store = stores
    app, scope = http
    key = queue.enqueue("component", "action", CONTEXT)
    initial = queue.queue_file.read_bytes()
    assert len(json.loads(initial)) == 6
    assert request(app, "/reviews?status=all").status_code == 200
    result = request(app, f"/reviews/{key}/{decision}", "POST")
    assert result.status_code == 200
    req = ReviewQueue(queue.queue_file).get_request(key)
    auth = ApprovalStore(store.store_file).get_approval(key)
    assert req.context == CONTEXT and req.status == ("approved" if decision == "approve" else "denied")
    assert auth.approved == (decision == "approve")
    assert req.approver == auth.approver == "synthetic-reviewer"
    assert store.is_approved(key, context=CONTEXT) == (decision == "approve")
    assert not store.is_approved(key, context={"target": "other"})
    assert queue.queue_file.read_bytes().startswith(initial)


@pytest.mark.parametrize("invalid", [None, False, 7, ["synthetic"], {"request_id": "nested"}])
@pytest.mark.parametrize("last", [False, True])
def test_valid_id_survives_attribution_when_shadowed_by_nonstring(stores, invalid, last):
    queue, store = stores
    key = queue.enqueue("component", "action", {})
    healthy = queue.enqueue("component", "action", {})
    final = terminal_fixture(queue, key)
    raw = duplicate(final, "request_id", invalid, last=last)
    append(queue, raw)
    before = snapshot(queue, store)
    quarantine(ReviewQueue(queue.queue_file), [key], healthy)
    assert snapshot(queue, store) == before


def test_duplicate_nested_identity_only_quarantines_root_owner(stores):
    queue, store = stores
    healthy = queue.enqueue("component", "action", {})
    root = queue.enqueue("component", "action", {"request_id": healthy})
    genuine = terminal_fixture(queue, root)
    raw = genuine.replace(b'"context": {', b'"context": {"request_id": "not-an-owner", ')
    assert raw != genuine and json.loads(raw) == json.loads(genuine)
    append(queue, raw)
    before = snapshot(queue, store)
    quarantine(ReviewQueue(queue.queue_file), [root], healthy)
    assert snapshot(queue, store) == before


def test_nonobject_root_does_not_turn_nested_members_into_attribution(stores):
    queue, store = stores
    key = queue.enqueue("component", "action", {})
    raw = b"[" + duplicate(row(queue, key), "request_id", key) + b"]"
    append(queue, raw)
    before = snapshot(queue, store)
    assert not complete_available(queue)
    assert queue.get_request(key).status == "pending"
    assert snapshot(queue, store) == before


def test_duplicate_after_terminal_quarantines_without_revoking_independent_authority(stores):
    queue, store = stores
    key = queue.enqueue("component", "action", CONTEXT)
    other = queue.enqueue("component", "action", {})
    assert queue.update_status(key, "approved", approver="synthetic")
    assert store.approve(key, approver="synthetic", context=CONTEXT)
    final = row(queue, key)
    # Ambiguous identity must quarantine both IDs even though one is terminal.
    append(queue, duplicate(final, "request_id", other))
    before = snapshot(queue, store)
    reopened = ReviewQueue(queue.queue_file)
    assert not complete_available(reopened)
    assert reopened.get_request(key) is None and reopened.get_request(other) is None
    assert reopened.list_pending() == []
    assert not reopened.update_status(other, "approved")
    assert snapshot(queue, store) == before
    assert ApprovalStore(store.store_file).is_approved(key, context=CONTEXT)


@pytest.mark.parametrize("status", ["approved", "denied"])
def test_six_field_legacy_terminal_still_lacks_provenance(stores, status):
    queue, store = stores
    key = queue.enqueue("component", "action", {})
    healthy = queue.enqueue("component", "action", {})
    original = json.loads(row(queue, key))
    append(queue, json.dumps(original | {"status": status}).encode())
    before = snapshot(queue, store)
    quarantine(ReviewQueue(queue.queue_file), [key], healthy)
    assert snapshot(queue, store) == before


def test_nonfinite_context_rejection_unchanged(stores):
    queue, store = stores
    key = queue.enqueue("component", "action", {})
    healthy = queue.enqueue("component", "action", {})
    raw = terminal_fixture(queue, key).replace(b'"context": {}', b'"context": {"number": NaN}')
    append(queue, raw)
    before = snapshot(queue, store)
    quarantine(ReviewQueue(queue.queue_file), [key], healthy)
    assert snapshot(queue, store) == before
