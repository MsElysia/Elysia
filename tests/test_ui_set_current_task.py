"""POST /control/task must not mark a missing task current."""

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

ROOT = Path(__file__).resolve().parents[1]


def _load_dashboard_app():
    """Load the real FastAPI app without importing GuardianCore.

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


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    (tmp_path / "TASKS").mkdir()
    (tmp_path / "CONTROL.md").write_text("CURRENT_TASK: NONE\n", encoding="utf-8")
    monkeypatch.setattr(module, "project_root", tmp_path)
    return app, tmp_path


def _post(client, task):
    return client.post("/control/task", data={"task": task})


def test_missing_task_is_not_activated(dashboard):
    app, root = dashboard
    client = TestClient(app, client=("127.0.0.1", 50000))
    control_before = (root / "CONTROL.md").read_text(encoding="utf-8")

    missing = _post(client, "TASK-FICTIONAL-MISSING")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Task file not found: TASKS/TASK-FICTIONAL-MISSING.md"
    assert not (root / "TASKS" / "TASK-FICTIONAL-MISSING.md").exists()
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    outside = root.parent / "fictional-outside.md"
    outside.write_text("TASK_TYPE: RUN_ACCEPTANCE\n", encoding="utf-8")
    link = root / "TASKS" / "TASK-FICTIONAL-LINK.md"
    link.symlink_to(outside)
    linked = _post(client, "TASK-FICTIONAL-LINK")
    assert linked.status_code == 400
    assert linked.json()["detail"] == (
        "Task file must be a regular file inside TASKS: TASKS/TASK-FICTIONAL-LINK.md"
    )
    assert outside.read_text(encoding="utf-8") == "TASK_TYPE: RUN_ACCEPTANCE\n"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    directory = root / "TASKS" / "TASK-FICTIONAL-DIR.md"
    directory.mkdir()
    not_file = _post(client, "TASK-FICTIONAL-DIR")
    assert not_file.status_code == 400
    assert "regular file" in not_file.json()["detail"]
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    invalid = _post(client, "../TASK-FICTIONAL")
    assert invalid.status_code == 400
    assert invalid.json()["detail"] == "Task name contains invalid characters"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    cleared = _post(client, "none")
    assert cleared.status_code == 200
    assert cleared.json()["status"] == "updated"
    assert cleared.json()["current_task"] == "none"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: none\n"

    task_file = root / "TASKS" / "TASK-FICTIONAL-OK.md"
    task_file.write_text("TASK_TYPE: RUN_ACCEPTANCE\n", encoding="utf-8")
    activated = _post(client, "TASK-FICTIONAL-OK")
    assert activated.status_code == 200
    body = activated.json()
    assert body["status"] == "updated"
    assert body["current_task"] == "TASK-FICTIONAL-OK"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: TASK-FICTIONAL-OK\n"
    assert task_file.read_text(encoding="utf-8") == "TASK_TYPE: RUN_ACCEPTANCE\n"

    idle = _post(client, "NONE")
    assert idle.status_code == 200
    assert idle.json()["current_task"] == "NONE"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"


def _form(task):
    boundary = "----elysia-set-task"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="task"\r\n\r\n'
        f"{task}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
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


def test_live_http_refuses_missing_task(dashboard):
    app, root = dashboard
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
        assert status == 404
        assert body["detail"] == "Task file not found: TASKS/TASK-FICTIONAL-LIVE.md"
        assert not (root / "TASKS" / "TASK-FICTIONAL-LIVE.md").exists()
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"

        task_file = root / "TASKS" / "TASK-FICTIONAL-LIVEOK.md"
        task_file.write_text("TASK_TYPE: CLEAR_CURRENT_TASK\n", encoding="utf-8")
        created_status, created = _live_post(port, "TASK-FICTIONAL-LIVEOK")
        assert created_status == 200
        assert created["status"] == "updated"
        assert created["current_task"] == "TASK-FICTIONAL-LIVEOK"
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == (
            "CURRENT_TASK: TASK-FICTIONAL-LIVEOK\n"
        )
        assert task_file.read_text(encoding="utf-8") == "TASK_TYPE: CLEAR_CURRENT_TASK\n"
    finally:
        server.should_exit = True
        thread.join(5)
