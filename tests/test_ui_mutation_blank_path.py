"""POST /mutations/create must not report success when every path is blank."""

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
    absent. Mutation payload creation does not need that module.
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
    monkeypatch.setattr(module, "project_root", tmp_path)
    return app, tmp_path


def _post(client, payload_name, summary, paths, contents):
    return client.post(
        "/mutations/create",
        data={
            "payload_name": payload_name,
            "summary": summary,
            "file_paths": paths,
            "file_contents": contents,
        },
    )


def test_blank_paths_do_not_create_a_payload(dashboard):
    app, root = dashboard
    client = TestClient(app, client=("127.0.0.1", 50000))

    blank = _post(
        client,
        "fictional-blank.json",
        "fictional blank path",
        ["   ", "\t"],
        ["fictional content that must not be stored", "also unused"],
    )

    assert blank.status_code == 400
    assert blank.json()["detail"] == "At least one file change required"
    assert not (root / "MUTATIONS").exists()
    assert not (root / "MUTATIONS" / "fictional-blank.json").exists()

    created = _post(
        client,
        "fictional-kept.json",
        "fictional kept path",
        ["   ", "notes/fictional.txt"],
        ["ignored fictional", "kept fictional line"],
    )
    assert created.status_code == 200
    body = created.json()
    assert body["status"] == "created"
    assert body["payload_name"] == "MUTATIONS/fictional-kept.json"
    stored = json.loads((root / "MUTATIONS" / "fictional-kept.json").read_text(encoding="utf-8"))
    assert stored["summary"] == "fictional kept path"
    assert stored["touched_paths"] == ["notes/fictional.txt"]
    assert stored["changes"] == [
        {"path": "notes/fictional.txt", "content": "kept fictional line"}
    ]
    assert stored["base"]["notes/fictional.txt"]["sha256"] == "MISSING"


def _multipart(payload_name, summary, paths, contents):
    boundary = "----elysia-mutation-blank"
    fields = [("payload_name", payload_name), ("summary", summary)]
    fields.extend(("file_paths", path) for path in paths)
    fields.extend(("file_contents", content) for content in contents)
    chunks = []
    for name, value in fields:
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        )
    chunks.append(f"--{boundary}--\r\n")
    body = "".join(chunks).encode("utf-8")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    return body, headers


def _live_post(port, payload_name, summary, paths, contents):
    body, headers = _multipart(payload_name, summary, paths, contents)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/mutations/create",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_http_refuses_blank_paths(dashboard):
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
            "fictional-live-blank.json",
            "fictional live blank",
            ["   "],
            ["fictional content that must not be stored"],
        )
        assert status == 400
        assert body["detail"] == "At least one file change required"
        assert not (root / "MUTATIONS" / "fictional-live-blank.json").exists()

        created_status, created = _live_post(
            port,
            "fictional-live-kept.json",
            "fictional live kept",
            ["notes/fictional-live.txt"],
            [""],
        )
        assert created_status == 200
        assert created["status"] == "created"
        stored = json.loads(
            (root / "MUTATIONS" / "fictional-live-kept.json").read_text(encoding="utf-8")
        )
        assert stored["changes"] == [
            {"path": "notes/fictional-live.txt", "content": ""}
        ]
    finally:
        server.should_exit = True
        thread.join(5)
