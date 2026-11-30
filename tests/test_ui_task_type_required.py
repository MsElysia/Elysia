"""POST /control/task must not activate a present task file that has no TASK_TYPE."""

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


def test_task_without_type_is_not_activated(dashboard):
    app, root = dashboard
    client = TestClient(app, client=("127.0.0.1", 50000))
    control_before = (root / "CONTROL.md").read_text(encoding="utf-8")

    empty = root / "TASKS" / "TASK-FICTIONAL-EMPTY.md"
    empty.write_text("", encoding="utf-8")
    empty_response = _post(client, "TASK-FICTIONAL-EMPTY")
    assert empty_response.status_code == 400
    assert empty_response.json()["detail"] == (
        "Missing TASK_TYPE directive: TASKS/TASK-FICTIONAL-EMPTY.md"
    )
    assert empty.read_text(encoding="utf-8") == ""
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    prose = root / "TASKS" / "TASK-FICTIONAL-NOTYPE.md"
    prose_text = "Notes mention TASK_TYPE: RUN_ACCEPTANCE only inside a sentence.\n"
    prose.write_text(prose_text, encoding="utf-8")
    prose_response = _post(client, "TASK-FICTIONAL-NOTYPE")
    assert prose_response.status_code == 400
    assert prose_response.json()["detail"] == (
        "Missing TASK_TYPE directive: TASKS/TASK-FICTIONAL-NOTYPE.md"
    )
    assert prose.read_text(encoding="utf-8") == prose_text
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    lowered = root / "TASKS" / "TASK-FICTIONAL-LOWER.md"
    lowered.write_text("task_type: RUN_ACCEPTANCE\n", encoding="utf-8")
    lowered_response = _post(client, "TASK-FICTIONAL-LOWER")
    assert lowered_response.status_code == 400
    assert "Missing TASK_TYPE directive" in lowered_response.json()["detail"]
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    unreadable = root / "TASKS" / "TASK-FICTIONAL-LOCKED.md"
    unreadable.write_text("TASK_TYPE: RUN_ACCEPTANCE\n", encoding="utf-8")
    unreadable.chmod(0)
    try:
        locked_response = _post(client, "TASK-FICTIONAL-LOCKED")
        assert locked_response.status_code == 400
        assert locked_response.json()["detail"] == (
            "Task file is not readable: TASKS/TASK-FICTIONAL-LOCKED.md"
        )
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before
    finally:
        unreadable.chmod(0o644)
    assert unreadable.read_text(encoding="utf-8") == "TASK_TYPE: RUN_ACCEPTANCE\n"

    invalid = _post(client, "../TASK-FICTIONAL")
    assert invalid.status_code == 400
    assert invalid.json()["detail"] == "Task name contains invalid characters"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    typed = root / "TASKS" / "TASK-FICTIONAL-TYPED.md"
    typed.write_text("GOAL: fictional\n  TASK_TYPE: RUN_ACCEPTANCE\n", encoding="utf-8")
    activated = _post(client, "TASK-FICTIONAL-TYPED")
    assert activated.status_code == 200
    body = activated.json()
    assert body["status"] == "updated"
    assert body["current_task"] == "TASK-FICTIONAL-TYPED"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == (
        "CURRENT_TASK: TASK-FICTIONAL-TYPED\n"
    )
    assert typed.read_text(encoding="utf-8") == "GOAL: fictional\n  TASK_TYPE: RUN_ACCEPTANCE\n"

    cleared = _post(client, "none")
    assert cleared.status_code == 200
    assert cleared.json()["current_task"] == "none"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: none\n"

    idle = _post(client, "NONE")
    assert idle.status_code == 200
    assert idle.json()["current_task"] == "NONE"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"


def _form(task):
    boundary = "----elysia-task-type"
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


def test_live_http_refuses_task_without_type(dashboard):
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

        task_file = root / "TASKS" / "TASK-FICTIONAL-LIVE.md"
        task_file.write_text("operator notes without a directive\n", encoding="utf-8")
        status, body = _live_post(port, "TASK-FICTIONAL-LIVE")
        assert status == 400
        assert body["detail"] == "Missing TASK_TYPE directive: TASKS/TASK-FICTIONAL-LIVE.md"
        assert task_file.read_text(encoding="utf-8") == "operator notes without a directive\n"
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"

        typed = root / "TASKS" / "TASK-FICTIONAL-LIVEOK.md"
        typed.write_text("TASK_TYPE: CLEAR_CURRENT_TASK\n", encoding="utf-8")
        created_status, created = _live_post(port, "TASK-FICTIONAL-LIVEOK")
        assert created_status == 200
        assert created["status"] == "updated"
        assert created["current_task"] == "TASK-FICTIONAL-LIVEOK"
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == (
            "CURRENT_TASK: TASK-FICTIONAL-LIVEOK\n"
        )

        idle_status, idle = _live_post(port, "NONE")
        assert idle_status == 200
        assert idle["current_task"] == "NONE"
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"
    finally:
        server.should_exit = True
        thread.join(5)
