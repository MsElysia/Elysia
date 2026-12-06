"""Repeat review decisions must stay readable and report the real HTTP status."""

import json
import sys
import threading
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import uvicorn
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def _load_dashboard_app():
    """Load the real FastAPI app without importing GuardianCore.

    ``project_guardian/__init__.py`` imports GuardianCore, which imports the
    missing ``project_guardian.module_activity``. Review decisions do not need
    that module.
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


def _enqueue(queue):
    return queue.enqueue(
        "fictional-component",
        "fictional-action",
        {"note": "fictional-review"},
    )


def _post(client, action, request_id):
    return client.post(
        f"/reviews/{request_id}/{action}",
        data={"notes": "fictional-note", "approver": "fictional-operator"},
    )


def test_repeat_review_decision_reports_conflict(tmp_path, monkeypatch):
    app, module, queue, store = _bind_stores(monkeypatch, tmp_path)
    client = TestClient(app, client=("127.0.0.1", 50000))

    approve_id = _enqueue(queue)
    pending_id = _enqueue(queue)
    first = _post(client, "approve", approve_id)
    assert first.status_code == 200
    assert first.json()["status"] == "approved"
    assert first.json()["request_id"] == approve_id

    recorded = queue.get_request(approve_id)
    assert recorded is not None
    assert recorded.status == "approved"
    pending = queue.list_pending()
    assert [item.request_id for item in pending] == [pending_id]
    saved = json.loads(store.store_file.read_text(encoding="utf-8"))
    assert saved[approve_id]["approved"] is True
    assert saved[approve_id]["notes"] == "fictional-note"
    assert saved[approve_id]["approver"] == "fictional-operator"

    again = _post(client, "approve", approve_id)
    assert again.status_code == 400
    assert again.json()["detail"] == "Request already approved/denied"
    assert "approved" not in again.json()
    assert queue.get_request(approve_id).status == "approved"
    assert list(json.loads(store.store_file.read_text(encoding="utf-8"))) == [approve_id]

    cross = _post(client, "deny", approve_id)
    assert cross.status_code == 400
    assert cross.json()["detail"] == "Request already approved/denied"
    assert queue.get_request(approve_id).status == "approved"

    deny_id = _enqueue(queue)
    denied = _post(client, "deny", deny_id)
    assert denied.status_code == 200
    assert denied.json()["status"] == "denied"
    assert queue.get_request(deny_id).status == "denied"
    deny_again = _post(client, "deny", deny_id)
    assert deny_again.status_code == 400
    assert deny_again.json()["detail"] == "Request already approved/denied"
    assert queue.get_request(deny_id).status == "denied"

    missing = _post(client, "approve", "fictional-missing")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Review request not found"
    missing_deny = _post(client, "deny", "fictional-missing")
    assert missing_deny.status_code == 404
    assert missing_deny.json()["detail"] == "Review request not found"

    def _boom(*_args, **_kwargs):
        raise RuntimeError("fictional-approve-failed")

    fresh = _enqueue(queue)
    monkeypatch.setattr(store, "approve", _boom)
    failed = _post(client, "approve", fresh)
    assert failed.status_code == 500
    assert failed.json()["detail"] == "Error approving request: fictional-approve-failed"
    assert queue.get_request(fresh).status == "pending"

    def _deny_boom(*_args, **_kwargs):
        raise RuntimeError("fictional-deny-failed")

    monkeypatch.setattr(store, "deny", _deny_boom)
    failed_deny = _post(client, "deny", fresh)
    assert failed_deny.status_code == 500
    assert failed_deny.json()["detail"] == "Error denying request: fictional-deny-failed"
    assert queue.get_request(fresh).status == "pending"
    assert module.review_queue is queue


def _live_post(port, action, request_id):
    body = urllib.parse.urlencode(
        {"notes": "fictional-note", "approver": "fictional-operator"}
    ).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/reviews/{request_id}/{action}",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_http_repeat_review_decision(tmp_path, monkeypatch):
    app, _module, queue, store = _bind_stores(monkeypatch, tmp_path)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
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

        approve_id = _enqueue(queue)
        status, body = _live_post(port, "approve", approve_id)
        assert status == 200
        assert body["status"] == "approved"
        assert queue.get_request(approve_id).status == "approved"

        again_status, again = _live_post(port, "approve", approve_id)
        assert again_status == 400
        assert again["detail"] == "Request already approved/denied"
        assert queue.get_request(approve_id).status == "approved"
        assert json.loads(store.store_file.read_text(encoding="utf-8"))[approve_id]["approved"] is True

        cross_status, cross = _live_post(port, "deny", approve_id)
        assert cross_status == 400
        assert cross["detail"] == "Request already approved/denied"

        deny_id = _enqueue(queue)
        deny_status, denied = _live_post(port, "deny", deny_id)
        assert deny_status == 200
        assert denied["status"] == "denied"
        deny_again_status, deny_again = _live_post(port, "deny", deny_id)
        assert deny_again_status == 400
        assert deny_again["detail"] == "Request already approved/denied"
        assert queue.get_request(deny_id).status == "denied"

        missing_status, missing = _live_post(port, "approve", "fictional-missing")
        assert missing_status == 404
        assert missing["detail"] == "Review request not found"
    finally:
        server.should_exit = True
        thread.join(5)
