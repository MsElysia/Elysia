"""Exercise the exact review-list route and local-only middleware in ASGI.

Full app startup has a separate import blocker. Render the real templates with
the actual route, queue, and authority store, using disposable files.
"""
import ast
import asyncio
import json
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from project_guardian.approval_store import ApprovalStore
from project_guardian.review_queue import ReviewQueue


@pytest.fixture
def listing(tmp_path):
    root = Path(__file__).resolve().parents[1]
    queue = ReviewQueue(tmp_path / "REPORTS" / "review_queue.jsonl")
    store = ApprovalStore(tmp_path / "approvals.json")
    app = FastAPI()
    source = root / "project_guardian/ui/app.py"
    names = {"list_reviews", "local_only_middleware", "is_loopback",
             "_render_template", "_redact_sensitive_context"}
    nodes = [n for n in ast.parse(source.read_text(encoding="utf-8")).body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert {n.name for n in nodes} == names
    scope = dict(app=app, Request=Request, HTTPException=HTTPException, HTMLResponse=HTMLResponse,
                 FASTAPI_AVAILABLE=True, templates=Jinja2Templates(directory=root / "project_guardian/ui/templates"),
                 project_root=tmp_path, review_queue=queue, approval_store=store,
                 json=json, Dict=Dict, Any=Any)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), scope)
    return queue, store, app


def get(app, status=None, host="127.0.0.1"):
    async def request():
        async with httpx.AsyncClient(base_url="http://test",
                transport=httpx.ASGITransport(app=app, client=(host, 1234),
                                             raise_app_exceptions=False)) as client:
            return await client.get("/reviews", params={} if status is None else {"status": status})
    return asyncio.run(request())


def snapshot(queue, store):
    return tuple(p.read_bytes() if p.is_file() else None
                 for p in (queue.queue_file, store.store_file))


def test_review_list_latest_projection_and_filters(listing):
    queue, store, app = listing
    pending, approved, denied = [queue.enqueue("WebReader", "network_access",
                                    {"target": f"target-{i}"}) for i in range(3)]
    assert queue.update_status(approved, "approved", "reviewer-a", "reviewed")
    assert store.approve(approved, approver="reviewer-a", notes="reviewed",
                         context=queue.get_request(approved).context)
    assert store.is_approved(approved, context=queue.get_request(approved).context)
    assert queue.update_status(denied, "denied", "reviewer-b", "reviewed")
    assert store.deny(denied, "reviewer-b", "reviewed")
    before = snapshot(queue, store)
    # Reopen exactly as a fresh process would, leaving the decorated route
    # intact while replacing only its already-configured persistent stores.
    scope = next(r.endpoint.__globals__ for r in app.routes
                 if getattr(r, "path", None) == "/reviews")
    scope["review_queue"] = ReviewQueue(queue.queue_file)
    scope["approval_store"] = ApprovalStore(store.store_file)
    for status, included in [(None, [pending]), ("pending", [pending]),
                             ("approved", [approved]), ("denied", [denied]),
                             ("all", [pending, approved, denied])]:
        response = get(app, status)
        assert response.status_code == 200
        for ident in (pending, approved, denied):
            assert (ident in response.text) == (ident in included)
        for label in ("Pending (1)", "Approved (1)", "Denied (1)", "All (3)"):
            assert label in response.text
        if approved in included:
            assert "reviewer-a" in response.text
        if denied in included:
            assert "reviewer-b" in response.text
    assert snapshot(queue, store) == before


def test_queue_state_is_not_authority(listing):
    queue, store, app = listing
    terminal = queue.enqueue("WebReader", "network_access", {"target": "one"})
    pending = queue.enqueue("WebReader", "network_access", {"target": "two"})
    assert queue.update_status(terminal, "approved", "reviewer")
    assert store.approve(pending, approver="reviewer", context=queue.get_request(pending).context)
    assert store.is_approved(pending, context=queue.get_request(pending).context)
    before = snapshot(queue, store)
    approved = get(app, "approved")
    assert approved.status_code == 200 and terminal in approved.text and pending not in approved.text
    assert "does not grant authority" in approved.text
    assert not store.is_approved(terminal, context={"target": "one"})
    assert pending in get(app, "pending").text
    assert snapshot(queue, store) == before


@pytest.mark.parametrize("damage", ["torn", "invalid-json", "invalid-utf8", "duplicate",
                                    "changed-context", "invalid-schema", "orphan"])
def test_damaged_queue_is_unavailable_not_empty_or_fabricated(listing, damage):
    queue, store, app = listing
    ident = queue.enqueue("WebReader", "network_access", {"target": "original"})
    row = queue.get_request(ident).to_dict()
    if damage == "torn":
        payload = json.dumps(row).encode()
    elif damage == "invalid-json":
        payload = b"{bad}\n"
    elif damage == "invalid-utf8":
        payload = b"\xff\n"
    elif damage == "duplicate":
        payload = (json.dumps(row) + "\n").encode()
    else:
        row.update(status="approved", approver="reviewer", notes="", updated_at="later")
        if damage == "changed-context":
            row["context"] = {"target": "changed"}
        elif damage == "invalid-schema":
            row.pop("approver")
        else:
            row["request_id"] = "orphan"
        payload = (json.dumps(row) + "\n").encode()
    with queue.queue_file.open("ab") as f:
        f.write(payload)
    before = snapshot(queue, store)
    for status in ("all", "pending", "approved", "denied"):
        response = get(app, status)
        assert response.status_code == 503
        assert "Review queue unavailable" in response.text
        assert "No pending requests" not in response.text
        assert ident not in response.text
    assert snapshot(queue, store) == before


def test_missing_empty_and_read_failure(listing):
    queue, store, app = listing
    for create in (False, True):
        if create:
            queue.queue_file.touch()
        before = snapshot(queue, store)
        response = get(app, "all")
        assert response.status_code == 200 and "All (0)" in response.text
        assert snapshot(queue, store) == before
    queue.queue_file.unlink()
    queue.queue_file.mkdir()
    response = get(app, "all")
    assert response.status_code == 503 and "Review queue unavailable" in response.text


def test_remote_denied_without_read(listing):
    queue, store, app = listing
    ident = queue.enqueue("WebReader", "network_access", {"target": "original"})
    before = snapshot(queue, store)
    with patch.object(queue, "list_requests", side_effect=AssertionError("remote read"), create=True) as read:
        response = get(app, "all", host="192.0.2.5")
        read.assert_not_called()
    assert response.status_code == 403 and ident not in response.text
    assert snapshot(queue, store) == before


def test_uses_configured_queue_and_never_queries_authority(listing, tmp_path):
    queue, store, app = listing
    ignored = queue.enqueue("WebReader", "network_access", {})
    configured = ReviewQueue(tmp_path / "custom.jsonl")
    expected = configured.enqueue("WebReader", "network_access", {"target": "configured"})
    scope = next(r.endpoint.__globals__ for r in app.routes
                 if getattr(r, "path", None) == "/reviews")
    scope["review_queue"] = configured
    before = snapshot(configured, store)
    with patch.object(store, "get_approval", side_effect=AssertionError("authority query")) as read:
        result = get(app, "all")
        read.assert_not_called()
    assert result.status_code == 200 and expected in result.text and ignored not in result.text
    assert snapshot(configured, store) == before
