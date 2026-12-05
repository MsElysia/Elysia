"""POST /control/task must report the CONTROL.md failure without wrapping it."""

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
    """Load the real FastAPI app.

    ``project_guardian/__init__.py`` imports GuardianCore, which imports the
    missing ``project_guardian.module_activity``. Setting the current task
    does not need that module.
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


def _post(client, task):
    return client.post("/control/task", data={"task": task})


def test_control_task_reports_plain_update_failure(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    monkeypatch.setattr(module, "project_root", tmp_path)
    client = TestClient(app, client=("127.0.0.1", 50000))

    missing = _post(client, "TASK-FICTIONAL-MISSING")
    assert missing.status_code == 500
    assert missing.json()["detail"] == "Failed to update CONTROL.md"
    assert "updated" not in missing.json()
    assert not (tmp_path / "CONTROL.md").exists()

    control = tmp_path / "CONTROL.md"
    untouched = "NOTES: keep-fictional\n"
    control.write_text(untouched, encoding="utf-8")
    no_line = _post(client, "TASK-FICTIONAL-NOLINE")
    assert no_line.status_code == 500
    assert no_line.json()["detail"] == "Failed to update CONTROL.md"
    assert control.read_text(encoding="utf-8") == untouched

    control.unlink()
    control.mkdir()
    directory = _post(client, "TASK-FICTIONAL-DIR")
    assert directory.status_code == 500
    assert directory.json()["detail"] == "Failed to update CONTROL.md"
    assert control.is_dir()
    control.rmdir()

    control.write_text(
        "NOTES: keep-fictional\nCURRENT_TASK: NONE\n",
        encoding="utf-8",
    )
    updated = _post(client, "TASK-FICTIONAL-OK")
    assert updated.status_code == 200
    body = updated.json()
    assert body["status"] == "updated"
    assert body["current_task"] == "TASK-FICTIONAL-OK"
    assert control.read_text(encoding="utf-8") == (
        "NOTES: keep-fictional\nCURRENT_TASK: TASK-FICTIONAL-OK\n"
    )

    cleared = _post(client, "NONE")
    assert cleared.status_code == 200
    assert cleared.json()["current_task"] == "NONE"
    assert control.read_text(encoding="utf-8") == (
        "NOTES: keep-fictional\nCURRENT_TASK: NONE\n"
    )

    invalid = _post(client, "bad name")
    assert invalid.status_code == 400
    assert invalid.json()["detail"] == "Task name contains invalid characters"
    assert control.read_text(encoding="utf-8") == (
        "NOTES: keep-fictional\nCURRENT_TASK: NONE\n"
    )

    def _boom(_task):
        raise RuntimeError("fictional-writer-failed")

    monkeypatch.setattr(module, "_write_control_md", _boom)
    failed = _post(client, "TASK-FICTIONAL-BOOM")
    assert failed.status_code == 500
    assert failed.json()["detail"] == "Error updating task: fictional-writer-failed"
    assert control.read_text(encoding="utf-8") == (
        "NOTES: keep-fictional\nCURRENT_TASK: NONE\n"
    )


def _form(task):
    body = urllib.parse.urlencode({"task": task}).encode("utf-8")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    return body, headers


def _live_post(port, task):
    body, headers = _form(task)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/control/task",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_http_reports_plain_control_failure(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    monkeypatch.setattr(module, "project_root", tmp_path)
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

        status, body = _live_post(port, "TASK-FICTIONAL-LIVE")
        assert status == 500
        assert body["detail"] == "Failed to update CONTROL.md"
        assert "updated" not in body
        assert not (tmp_path / "CONTROL.md").exists()

        control = tmp_path / "CONTROL.md"
        untouched = "NOTES: keep-fictional\n"
        control.write_text(untouched, encoding="utf-8")
        no_line_status, no_line = _live_post(port, "TASK-FICTIONAL-NOLINE")
        assert no_line_status == 500
        assert no_line["detail"] == "Failed to update CONTROL.md"
        assert control.read_text(encoding="utf-8") == untouched

        control.unlink()
        control.mkdir()
        dir_status, dir_body = _live_post(port, "TASK-FICTIONAL-DIR")
        assert dir_status == 500
        assert dir_body["detail"] == "Failed to update CONTROL.md"
        assert control.is_dir()
        control.rmdir()

        control.write_text("CURRENT_TASK: NONE\n", encoding="utf-8")
        ok_status, ok_body = _live_post(port, "TASK-FICTIONAL-LIVEOK")
        assert ok_status == 200
        assert ok_body["status"] == "updated"
        assert ok_body["current_task"] == "TASK-FICTIONAL-LIVEOK"
        assert control.read_text(encoding="utf-8") == "CURRENT_TASK: TASK-FICTIONAL-LIVEOK\n"
    finally:
        server.should_exit = True
        thread.join(5)
