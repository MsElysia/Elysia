"""POST /control/task must not activate one unknown TASK_TYPE."""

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
ALLOWED = (
    "RUN_ACCEPTANCE",
    "CLEAR_CURRENT_TASK",
    "APPLY_MUTATION",
    "READ_ONLY_ANALYSIS",
)
UNKNOWN_DETAIL = (
    "Unknown TASK_TYPE: FICTIONAL_KIND. "
    "Allowed: RUN_ACCEPTANCE, CLEAR_CURRENT_TASK, APPLY_MUTATION, READ_ONLY_ANALYSIS"
)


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


def test_unknown_type_is_not_activated(dashboard):
    app, root = dashboard
    client = TestClient(app, client=("127.0.0.1", 50000))
    control_before = (root / "CONTROL.md").read_text(encoding="utf-8")

    unknown = root / "TASKS" / "TASK-FICTIONAL-UNKNOWN.md"
    unknown_text = "GOAL: fictional\n  TASK_TYPE: FICTIONAL_KIND\n"
    unknown.write_text(unknown_text, encoding="utf-8")
    unknown_response = _post(client, "TASK-FICTIONAL-UNKNOWN")
    assert unknown_response.status_code == 400
    assert unknown_response.json()["detail"] == UNKNOWN_DETAIL
    assert unknown.read_text(encoding="utf-8") == unknown_text
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    lowered = root / "TASKS" / "TASK-FICTIONAL-LOWER.md"
    lowered.write_text("TASK_TYPE: run_acceptance\n", encoding="utf-8")
    lowered_response = _post(client, "TASK-FICTIONAL-LOWER")
    assert lowered_response.status_code == 400
    assert "Unknown TASK_TYPE: run_acceptance" in lowered_response.json()["detail"]
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    extra = root / "TASKS" / "TASK-FICTIONAL-EXTRA.md"
    extra.write_text("TASK_TYPE: RUN_ACCEPTANCE extra\n", encoding="utf-8")
    extra_response = _post(client, "TASK-FICTIONAL-EXTRA")
    assert extra_response.status_code == 400
    assert "Unknown TASK_TYPE: RUN_ACCEPTANCE extra" in extra_response.json()["detail"]
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    invalid = _post(client, "../TASK-FICTIONAL")
    assert invalid.status_code == 400
    assert invalid.json()["detail"] == "Task name contains invalid characters"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    for task_type in ALLOWED:
        name = f"TASK-FICTIONAL-{task_type}"
        path = root / "TASKS" / f"{name}.md"
        text = f"GOAL: fictional\n  TASK_TYPE: {task_type}\n"
        path.write_text(text, encoding="utf-8")
        activated = _post(client, name)
        assert activated.status_code == 200
        body = activated.json()
        assert body["status"] == "updated"
        assert body["current_task"] == name
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == f"CURRENT_TASK: {name}\n"
        assert path.read_text(encoding="utf-8") == text

    spaced = root / "TASKS" / "TASK-FICTIONAL-SPACED.md"
    spaced.write_text("TASK_TYPE:   RUN_ACCEPTANCE   \n", encoding="utf-8")
    spaced_response = _post(client, "TASK-FICTIONAL-SPACED")
    assert spaced_response.status_code == 200
    assert spaced_response.json()["current_task"] == "TASK-FICTIONAL-SPACED"

    missing = _post(client, "TASK-FICTIONAL-MISSING")
    assert missing.status_code == 200
    assert missing.json()["current_task"] == "TASK-FICTIONAL-MISSING"
    assert not (root / "TASKS" / "TASK-FICTIONAL-MISSING.md").exists()

    notype = root / "TASKS" / "TASK-FICTIONAL-NOTYPE.md"
    notype.write_text("Notes only. No directive on its own line.\n", encoding="utf-8")
    notype_response = _post(client, "TASK-FICTIONAL-NOTYPE")
    assert notype_response.status_code == 200
    assert notype_response.json()["current_task"] == "TASK-FICTIONAL-NOTYPE"

    blank = root / "TASKS" / "TASK-FICTIONAL-BLANK.md"
    blank.write_text("TASK_TYPE:\n", encoding="utf-8")
    blank_response = _post(client, "TASK-FICTIONAL-BLANK")
    assert blank_response.status_code == 200
    assert blank_response.json()["current_task"] == "TASK-FICTIONAL-BLANK"

    repeated = root / "TASKS" / "TASK-FICTIONAL-MULTI.md"
    repeated.write_text("TASK_TYPE: RUN_ACCEPTANCE\nTASK_TYPE: CLEAR_CURRENT_TASK\n", encoding="utf-8")
    repeated_response = _post(client, "TASK-FICTIONAL-MULTI")
    assert repeated_response.status_code == 200
    assert repeated_response.json()["current_task"] == "TASK-FICTIONAL-MULTI"

    link_target = root / "outside-fictional.md"
    link_target.write_text("TASK_TYPE: FICTIONAL_KIND\n", encoding="utf-8")
    link = root / "TASKS" / "TASK-FICTIONAL-LINK.md"
    link.symlink_to(link_target)
    link_response = _post(client, "TASK-FICTIONAL-LINK")
    assert link_response.status_code == 200
    assert link_response.json()["current_task"] == "TASK-FICTIONAL-LINK"
    assert link_target.read_text(encoding="utf-8") == "TASK_TYPE: FICTIONAL_KIND\n"

    cleared = _post(client, "none")
    assert cleared.status_code == 200
    assert cleared.json()["current_task"] == "none"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: none\n"

    idle = _post(client, "NONE")
    assert idle.status_code == 200
    assert idle.json()["current_task"] == "NONE"
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"


def _form(task):
    boundary = "----elysia-task-type-unknown"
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


def test_live_http_refuses_unknown_type(dashboard):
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

        unknown = root / "TASKS" / "TASK-FICTIONAL-LIVE.md"
        unknown.write_text("TASK_TYPE: FICTIONAL_KIND\n", encoding="utf-8")
        status, body = _live_post(port, "TASK-FICTIONAL-LIVE")
        assert status == 400
        assert body["detail"] == UNKNOWN_DETAIL
        assert unknown.read_text(encoding="utf-8") == "TASK_TYPE: FICTIONAL_KIND\n"
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"

        typed = root / "TASKS" / "TASK-FICTIONAL-LIVEOK.md"
        typed.write_text("TASK_TYPE: READ_ONLY_ANALYSIS\n", encoding="utf-8")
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
