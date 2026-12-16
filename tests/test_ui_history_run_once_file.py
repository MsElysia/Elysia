"""GET /history/run-once/{filename} must not read a file outside REPORTS/run_once_history/."""

import json
import os
import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SECRET = "FICTIONAL_OUTSIDE_SECRET_do_not_show"
INSIDE_LABEL = "fictional-inside-run"


def _load_dashboard_app():
    """Load the real FastAPI app.

    ``python -m uvicorn project_guardian.ui.app:app`` still runs
    ``project_guardian/__init__.py``, which imports GuardianCore. That import
    fails on this checkout because ``project_guardian.module_activity`` is
    absent. The history detail route does not need that module.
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


def _history_record(label: str) -> str:
    return json.dumps(
        {
            "timestamp": "2026-12-16T00:00:00Z",
            "result": {
                "status": "idle",
                "current_task": "TASK-FICTIONAL",
                "outcome": label,
            },
        }
    )


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    secret = outside / "fictional-secret.txt"
    secret.write_text(SECRET + "\nnot json\n", encoding="utf-8")
    readable = outside / "readable-secret.txt"
    readable.write_text(SECRET + "\nnot json\n", encoding="utf-8")
    notes = project / "notes"
    notes.mkdir()
    (notes / "fictional.txt").write_text("in repo fictional\n", encoding="utf-8")
    history = project / "REPORTS" / "run_once_history"
    history.mkdir(parents=True)
    inside = history / "inside.json"
    inside.write_text(_history_record(INSIDE_LABEL), encoding="utf-8")
    (history / "notjson.json").write_text(SECRET + "\nnot json\n", encoding="utf-8")
    (history / "linked.json").symlink_to(readable)
    (history / "locked.json").symlink_to(secret)
    (history / "dirlink.json").symlink_to(outside)
    (history / "dangling.json").symlink_to(outside / "missing-secret.txt")
    (history / "repofile.json").symlink_to(notes / "fictional.txt")
    (history / "parentlink.json").symlink_to(project)
    (history / "inside-link.json").symlink_to(inside)
    (history / "inside-missing.json").symlink_to(history / "nope.json")
    chain = history / "chain.json"
    (history / "chain-hop.json").symlink_to(readable)
    chain.symlink_to(history / "chain-hop.json")
    (history / "loop.json").symlink_to(history / "loop.json")
    os.chmod(secret, 0)
    monkeypatch.setattr(module, "project_root", project)
    try:
        yield {"app": app, "secret": secret}
    finally:
        os.chmod(secret, 0o644)


def _assert_refused(response):
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid history filename"
    body = response.text
    assert SECRET not in body
    assert "Permission denied" not in body
    assert "Errno 13" not in body
    assert "Errno 21" not in body
    assert "Is a directory" not in body
    assert "Expecting value" not in body
    assert "fictional-secret.txt" not in body
    assert "readable-secret.txt" not in body
    assert "in repo fictional" not in body


def _assert_reaches_renderer(response):
    assert response.status_code in (200, 500)
    assert response.status_code != 400
    body = response.text
    assert "Invalid history filename" not in body
    assert "Error reading history file" not in body
    assert SECRET not in body
    if response.status_code == 200:
        assert INSIDE_LABEL in body


def test_run_once_history_refuses_a_file_outside_the_history_dir(dashboard):
    client = TestClient(
        dashboard["app"],
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )

    for name in (
        "linked.json",
        "locked.json",
        "dirlink.json",
        "dangling.json",
        "repofile.json",
        "parentlink.json",
        "chain.json",
        "chain-hop.json",
        "loop.json",
    ):
        _assert_refused(client.get(f"/history/run-once/{name}"))

    missing = client.get("/history/run-once/fictional-missing.json")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "History file not found"

    inside_missing = client.get("/history/run-once/inside-missing.json")
    assert inside_missing.status_code == 404
    assert inside_missing.json()["detail"] == "History file not found"

    bad_name = client.get("/history/run-once/foo..bar.json")
    assert bad_name.status_code == 400
    assert bad_name.json()["detail"] == "Invalid filename"
    assert "Invalid history filename" not in bad_name.text

    not_json = client.get("/history/run-once/notjson.json")
    assert not_json.status_code == 500
    assert "Error reading history file" in not_json.text
    assert "Expecting value" in not_json.text
    assert SECRET not in not_json.text

    _assert_reaches_renderer(client.get("/history/run-once/inside.json"))
    _assert_reaches_renderer(client.get("/history/run-once/inside-link.json"))


def _live_get(port, url):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{url}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def test_live_http_refuses_a_run_once_history_file_outside_the_directory(dashboard):
    app = dashboard["app"]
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

        for name in (
            "linked.json",
            "locked.json",
            "dirlink.json",
            "dangling.json",
            "chain.json",
            "loop.json",
        ):
            status, body = _live_get(port, f"/history/run-once/{name}")
            assert status == 400, name
            assert "Invalid history filename" in body
            assert SECRET not in body
            assert "Permission denied" not in body
            assert "Errno 13" not in body
            assert "Errno 21" not in body
            assert "Expecting value" not in body
            assert "fictional-secret.txt" not in body

        status, body = _live_get(port, "/history/run-once/fictional-missing.json")
        assert status == 404
        assert "History file not found" in body

        status, body = _live_get(port, "/history/run-once/inside-missing.json")
        assert status == 404
        assert "History file not found" in body

        status, body = _live_get(port, "/history/run-once/foo..bar.json")
        assert status == 400
        assert "Invalid filename" in body
        assert "Invalid history filename" not in body

        status, body = _live_get(port, "/history/run-once/notjson.json")
        assert status == 500
        assert "Error reading history file" in body
        assert "Expecting value" in body
        assert SECRET not in body

        status, body = _live_get(port, "/history/run-once/inside.json")
        assert status in (200, 500)
        assert status != 400
        assert "Error reading history file" not in body
        assert SECRET not in body
        if status == 200:
            assert INSIDE_LABEL in body

        status, body = _live_get(port, "/history/run-once/inside-link.json")
        assert status in (200, 500)
        assert "Error reading history file" not in body
        assert SECRET not in body
    finally:
        server.should_exit = True
        thread.join(5)
