"""POST /tasks/create must not store an APPLY_MUTATION task the runtime cannot load."""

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
    """Load the real FastAPI app.

    ``python -m uvicorn project_guardian.ui.app:app`` still runs
    ``project_guardian/__init__.py``, which imports GuardianCore. That import
    fails on this checkout because ``project_guardian.module_activity`` is
    absent. Task creation does not need that module.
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
    (tmp_path / "MUTATIONS").mkdir()
    (tmp_path / "CONTROL.md").write_text("CURRENT_TASK: NONE\n", encoding="utf-8")
    monkeypatch.setattr(module, "project_root", tmp_path)
    return app, tmp_path


def _post(client, task_id, task_type, mutation_file="", activate_now="false", request_id=""):
    return client.post(
        "/tasks/create",
        data={
            "task_id": task_id,
            "task_type": task_type,
            "mutation_file": mutation_file,
            "allow_governance_mutation": "false",
            "request_id": request_id,
            "activate_now": activate_now,
        },
    )


def test_missing_mutation_file_is_not_activated(dashboard):
    app, root = dashboard
    client = TestClient(app, client=("127.0.0.1", 50000))
    control_before = (root / "CONTROL.md").read_text(encoding="utf-8")

    missing = _post(
        client,
        "TASK-FICTIONAL-MISS",
        "APPLY_MUTATION",
        "MUTATIONS/fictional-missing.json",
        "true",
    )
    assert missing.status_code == 400
    assert missing.json()["detail"] == "Mutation file not found: MUTATIONS/fictional-missing.json"
    assert not (root / "TASKS" / "TASK-FICTIONAL-MISS.md").exists()
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    injected = _post(
        client,
        "TASK-FICTIONAL-NL",
        "APPLY_MUTATION",
        "MUTATIONS/fictional.json\nTASK_TYPE: CLEAR_CURRENT_TASK\n.json",
        "true",
    )
    assert injected.status_code == 400
    assert injected.json()["detail"] == "MUTATION_FILE must be MUTATIONS/*.json"
    assert not (root / "TASKS" / "TASK-FICTIONAL-NL.md").exists()

    directory = root / "MUTATIONS" / "fictional-dir.json"
    directory.mkdir()
    not_file = _post(
        client,
        "TASK-FICTIONAL-DIR",
        "APPLY_MUTATION",
        "MUTATIONS/fictional-dir.json",
        "true",
    )
    assert not_file.status_code == 400
    assert not_file.json()["detail"] == "Mutation file is not a file: MUTATIONS/fictional-dir.json"
    assert not (root / "TASKS" / "TASK-FICTIONAL-DIR.md").exists()
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    traversal = _post(
        client,
        "TASK-FICTIONAL-DOT",
        "APPLY_MUTATION",
        "MUTATIONS/../fictional.json",
        "true",
    )
    assert traversal.status_code == 400
    assert traversal.json()["detail"] == "MUTATION_FILE must not contain .. segments"
    assert not (root / "TASKS" / "TASK-FICTIONAL-DOT.md").exists()
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    outside = root / "fictional-outside.json"
    outside.write_text('{"summary":"outside-fictional"}\n', encoding="utf-8")
    link = root / "MUTATIONS" / "fictional-escape.json"
    link.symlink_to(outside)
    escaped = _post(
        client,
        "TASK-FICTIONAL-ESC",
        "APPLY_MUTATION",
        "MUTATIONS/fictional-escape.json",
        "true",
    )
    assert escaped.status_code == 400
    assert escaped.json()["detail"] == "MUTATION_FILE is outside MUTATIONS/"
    assert not (root / "TASKS" / "TASK-FICTIONAL-ESC.md").exists()
    assert outside.read_text(encoding="utf-8") == '{"summary":"outside-fictional"}\n'
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    payload = root / "MUTATIONS" / "nested"
    payload.mkdir()
    payload_file = payload / "fictional.json"
    payload_file.write_text('{"summary":"keep-fictional"}\n', encoding="utf-8")
    created = _post(
        client,
        "TASK-FICTIONAL-OK",
        "APPLY_MUTATION",
        "MUTATIONS/nested/fictional.json",
        "true",
        "fictional-request",
    )
    assert created.status_code == 200
    body = created.json()
    assert body["status"] == "created"
    assert body["task_id"] == "TASK-FICTIONAL-OK"
    task_file = root / "TASKS" / "TASK-FICTIONAL-OK.md"
    assert task_file.read_text(encoding="utf-8") == (
        "TASK_TYPE: APPLY_MUTATION\n"
        "MUTATION_FILE: MUTATIONS/nested/fictional.json\n"
        "ALLOW_GOVERNANCE_MUTATION: false\n"
        "REQUEST_ID: fictional-request\n"
    )
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: TASK-FICTIONAL-OK\n"
    assert payload_file.read_text(encoding="utf-8") == '{"summary":"keep-fictional"}\n'

    other = _post(client, "TASK-FICTIONAL-RUN", "RUN_ACCEPTANCE", "", "false")
    assert other.status_code == 200
    assert (root / "TASKS" / "TASK-FICTIONAL-RUN.md").read_text(encoding="utf-8") == (
        "TASK_TYPE: RUN_ACCEPTANCE\n"
    )


def _multipart(task_id, task_type, mutation_file, activate_now):
    boundary = "----elysia-task-mutation"
    parts = (
        ("task_id", task_id),
        ("task_type", task_type),
        ("mutation_file", mutation_file),
        ("allow_governance_mutation", "false"),
        ("activate_now", activate_now),
    )
    chunks = []
    for name, value in parts:
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        )
    chunks.append(f"--{boundary}--\r\n")
    body = "".join(chunks).encode("utf-8")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    return body, headers


def _live_post(port, task_id, task_type, mutation_file, activate_now):
    body, headers = _multipart(task_id, task_type, mutation_file, activate_now)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/tasks/create",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_http_refuses_missing_mutation_file(dashboard):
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

        status, body = _live_post(
            port,
            "TASK-FICTIONAL-LIVE",
            "APPLY_MUTATION",
            "MUTATIONS/fictional-missing.json",
            "true",
        )
        assert status == 400
        assert body["detail"] == "Mutation file not found: MUTATIONS/fictional-missing.json"
        assert not (root / "TASKS" / "TASK-FICTIONAL-LIVE.md").exists()
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"

        payload = root / "MUTATIONS" / "fictional-live.json"
        payload.write_text('{"summary":"live-fictional"}\n', encoding="utf-8")
        created_status, created = _live_post(
            port,
            "TASK-FICTIONAL-LIVEOK",
            "APPLY_MUTATION",
            "MUTATIONS/fictional-live.json",
            "false",
        )
        assert created_status == 200
        assert created["status"] == "created"
        assert created["task_id"] == "TASK-FICTIONAL-LIVEOK"
        assert (root / "TASKS" / "TASK-FICTIONAL-LIVEOK.md").read_text(encoding="utf-8") == (
            "TASK_TYPE: APPLY_MUTATION\n"
            "MUTATION_FILE: MUTATIONS/fictional-live.json\n"
            "ALLOW_GOVERNANCE_MUTATION: false\n"
        )
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"
        assert payload.read_text(encoding="utf-8") == '{"summary":"live-fictional"}\n'
    finally:
        server.should_exit = True
        thread.join(5)
