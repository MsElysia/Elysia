"""Review list status comes from ApprovalRecord.approved, not approval.status."""

import json
import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[1]


def _load_dashboard_app():
    """Load the real FastAPI app without importing GuardianCore.

    ``project_guardian/__init__.py`` imports GuardianCore, which imports the
    missing ``project_guardian.module_activity``. The review list does not
    need that module.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    if "project_guardian.ui.app" in sys.modules:
        return sys.modules["project_guardian.ui.app"].app
    try:
        from project_guardian.ui.app import app
        return app
    except ImportError as exc:
        if "module_activity" not in str(exc):
            raise
    pkg = sys.modules.get("project_guardian")
    if pkg is None:
        pkg = types.ModuleType("project_guardian")
        pkg.__path__ = [str(ROOT / "project_guardian")]
        sys.modules["project_guardian"] = pkg
    elif not getattr(pkg, "__path__", None):
        pkg.__path__ = [str(ROOT / "project_guardian")]
    from project_guardian.ui.app import app
    return app


def _bind_stores(monkeypatch, tmp_path):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    reports = tmp_path / "REPORTS"
    reports.mkdir()
    queue = module.ReviewQueue(reports / "review_queue.jsonl")
    store = module.ApprovalStore(reports / "approval_store.json")
    monkeypatch.setattr(module, "review_queue", queue)
    monkeypatch.setattr(module, "approval_store", store)
    monkeypatch.setattr(module, "project_root", tmp_path)
    return app, module, queue, store


def _seed(queue, store):
    """Queue lines stay pending. The approval file holds the decision."""
    approved_id = queue.enqueue(
        "fictional-component",
        "fictional-action",
        {"target": "fictional-approved-target", "password": "fictional-secret"},
    )
    denied_id = queue.enqueue(
        "fictional-component",
        "fictional-action",
        {"target": "fictional-denied-target"},
    )
    pending_id = queue.enqueue(
        "fictional-component",
        "fictional-action",
        {"target": "fictional-pending-target"},
    )
    assert store.approve(
        approved_id,
        approver="fictional-operator",
        notes="fictional-note",
        context={"target": "fictional-approved-target"},
    )
    assert store.deny(
        denied_id,
        approver="fictional-operator",
        notes="fictional-note",
    )
    record = store.get_approval(approved_id)
    assert record.approved is True
    assert not hasattr(record, "status")
    return approved_id, denied_id, pending_id


def _render_reviews(context):
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "project_guardian" / "ui" / "templates")),
        autoescape=select_autoescape(["html"]),
    )
    view = {key: value for key, value in context.items() if key != "request"}
    return env.get_template("reviews.html").render(**view)


def test_review_list_classifies_approval_boolean(tmp_path, monkeypatch):
    app, module, queue, store = _bind_stores(monkeypatch, tmp_path)
    approved_id, denied_id, pending_id = _seed(queue, store)
    client = TestClient(app, client=("127.0.0.1", 50000))
    captured = []
    original = module.templates.TemplateResponse

    def capture(*args, **kwargs):
        if len(args) >= 2 and isinstance(args[1], dict):
            captured.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(module.templates, "TemplateResponse", capture)

    with pytest.raises(TypeError, match="unhashable"):
        client.get("/reviews?status=all")

    assert captured, "review list did not reach template rendering"
    context = captured[0]
    by_id = {row["request_id"]: row for row in context["reviews"]}
    assert by_id[approved_id]["status"] == "approved"
    assert by_id[denied_id]["status"] == "denied"
    assert by_id[pending_id]["status"] == "pending"
    assert by_id[approved_id]["context"]["password"] == "[REDACTED]"
    assert context["counts"] == {
        "pending": 1,
        "approved": 1,
        "denied": 1,
        "all": 3,
    }

    html = _render_reviews(context)
    assert approved_id in html
    assert ">APPROVED<" in html
    assert ">DENIED<" in html
    assert ">PENDING<" in html
    assert "fictional-secret" not in html
    assert "Approved (1)" in html
    assert "Denied (1)" in html
    assert "Pending (1)" in html

    captured.clear()
    with pytest.raises(TypeError, match="unhashable"):
        client.get("/reviews?status=approved")
    approved_rows = captured[0]["reviews"]
    assert [row["request_id"] for row in approved_rows] == [approved_id]
    assert approved_rows[0]["status"] == "approved"

    captured.clear()
    with pytest.raises(TypeError, match="unhashable"):
        client.get("/reviews?status=pending")
    pending_rows = captured[0]["reviews"]
    assert [row["request_id"] for row in pending_rows] == [pending_id]

    captured.clear()
    with pytest.raises(TypeError, match="unhashable"):
        client.get("/reviews?status=denied")
    denied_rows = captured[0]["reviews"]
    assert [row["request_id"] for row in denied_rows] == [denied_id]

    original_get = store.get_approval

    def _unreadable(request_id):
        if request_id == approved_id:
            raise RuntimeError("fictional-approval-unreadable")
        return original_get(request_id)

    monkeypatch.setattr(store, "get_approval", _unreadable)
    captured.clear()
    with pytest.raises(TypeError, match="unhashable"):
        client.get("/reviews?status=all")
    fallback = {row["request_id"]: row["status"] for row in captured[0]["reviews"]}
    assert fallback[approved_id] == "pending"
    assert fallback[denied_id] == "denied"
    assert captured[0]["counts"]["pending"] == 2
    assert captured[0]["counts"]["approved"] == 0


def test_live_review_list_does_not_read_approval_status(tmp_path, monkeypatch):
    app, module, queue, store = _bind_stores(monkeypatch, tmp_path)
    approved_id, _denied_id, _pending_id = _seed(queue, store)
    saved = json.loads(store.store_file.read_text(encoding="utf-8"))
    assert "status" not in saved[approved_id]
    assert saved[approved_id]["approved"] is True

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if getattr(server, "started", False):
                break
            thread.join(0.05)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/reviews?status=all",
                timeout=5,
            ) as response:
                status = response.status
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status = exc.code
            body = exc.read().decode("utf-8")
        # Starlette 1.7 still rejects the old TemplateResponse call, so the
        # browser gets HTTP 500. The same request no longer fails earlier on
        # approval.status; that TypeError is asserted by the TestClient test.
        assert status == 500
        assert "Internal Server Error" in body
        assert "approval.status" not in body
        assert approved_id not in body
    finally:
        server.should_exit = True
        thread.join(5)
        assert module.approval_store is store
