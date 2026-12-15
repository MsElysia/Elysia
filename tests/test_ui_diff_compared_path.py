"""GET /diff must not open a compared path outside the repository."""

import json
import os
import sys
import threading
import types
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SECRET = "FICTIONAL_OUTSIDE_SECRET_do_not_show"


def _load_dashboard_app():
    """Load the real FastAPI app.

    ``python -m uvicorn project_guardian.ui.app:app`` still runs
    ``project_guardian/__init__.py``, which imports GuardianCore. That import
    fails on this checkout because ``project_guardian.module_activity`` is
    absent. The diff route does not need that module.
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
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    secret = outside / "fictional-secret.txt"
    secret.write_text(SECRET + "\n", encoding="utf-8")
    os.chmod(secret, 0)

    notes = project / "notes"
    notes.mkdir()
    (notes / "fictional.txt").write_text("in repo fictional\n", encoding="utf-8")
    (notes / "fictional-link").symlink_to(secret)
    (notes / "escape").symlink_to(outside)
    (notes / "local-link").symlink_to(notes / "fictional.txt")
    dangling = outside / "missing-fictional.txt"
    (notes / "dangling-link").symlink_to(dangling)
    dotdot = "../" + outside.name + "/fictional-secret.txt"
    mutations = project / "MUTATIONS"
    mutations.mkdir()
    paths = [
        "notes/fictional.txt",
        "notes/local-link",
        "notes/missing.txt",
        str(secret),
        dotdot,
        "notes/fictional-link",
        "notes/escape/fictional-secret.txt",
        "notes/dangling-link",
        "notes/../notes/fictional.txt",
        "",
    ]
    payload = {
        "touched_paths": paths,
        "changes": [{"path": item, "content": "proposed fictional\n"} for item in paths],
        "summary": "fictional in-repo payload",
    }
    payload["changes"][0]["content"] = "proposed in repo\n"
    payload["changes"][1]["content"] = "proposed local link\n"
    (mutations / "fictional.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(module, "project_root", project)
    try:
        yield app, secret, dotdot
    finally:
        os.chmod(secret, 0o644)


def _url(path):
    return "/diff?" + urllib.parse.urlencode({"mutation": "fictional.json", "path": path})


def _assert_refused(response):
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid path"
    body = response.text
    assert SECRET not in body
    assert "Permission denied" not in body
    assert "fictional-secret.txt" not in body


def _assert_in_repo_reaches_render(client, url):
    try:
        response = client.get(url)
    except TypeError as exc:
        assert "unhashable" in str(exc)
        return
    assert response.status_code == 200
    assert SECRET not in response.text


def test_diff_refuses_compared_paths_outside_the_repository(dashboard):
    app, secret, dotdot = dashboard
    client = TestClient(app, client=("127.0.0.1", 50000))

    _assert_refused(client.get(_url(str(secret))))
    _assert_refused(client.get(_url(dotdot)))
    _assert_refused(client.get(_url("notes/fictional-link")))
    _assert_refused(client.get(_url("notes/escape/fictional-secret.txt")))
    _assert_refused(client.get(_url("notes/dangling-link")))
    _assert_refused(client.get(_url("")))
    _assert_refused(client.get(_url("notes/../notes/fictional.txt")))

    other = client.get(_url("notes/other.txt"))
    assert other.status_code == 400
    assert other.json()["detail"] == "Path not in mutation touched_paths"

    _assert_in_repo_reaches_render(client, _url("notes/fictional.txt"))
    _assert_in_repo_reaches_render(client, _url("notes/local-link"))
    _assert_in_repo_reaches_render(client, _url("notes/missing.txt"))


def _live_get(port, url):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{url}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def test_live_http_refuses_compared_paths_outside_the_repository(dashboard):
    app, secret, dotdot = dashboard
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

        for path in (
            str(secret),
            dotdot,
            "notes/fictional-link",
            "notes/escape/fictional-secret.txt",
            "notes/dangling-link",
        ):
            status, body = _live_get(port, _url(path))
            assert status == 400, (path, status, body[:200])
            assert "Invalid path" in body
            assert SECRET not in body
            assert "Permission denied" not in body
            assert str(secret) not in body

        status, body = _live_get(port, _url("notes/fictional.txt"))
        assert status in (200, 500)
        assert status != 400
        assert SECRET not in body
        if status == 200:
            assert "proposed in repo" in body

        status, body = _live_get(port, _url("notes/local-link"))
        assert status in (200, 500)
        assert SECRET not in body
    finally:
        server.should_exit = True
        thread.join(5)
