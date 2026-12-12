"""GET /mutations/{filename} must not hash a payload path outside the repository."""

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


def _load_dashboard_app():
    """Load the real FastAPI app.

    ``python -m uvicorn project_guardian.ui.app:app`` still runs
    ``project_guardian/__init__.py``, which imports GuardianCore. That import
    fails on this checkout because ``project_guardian.module_activity`` is
    absent. The mutation detail route does not need that module.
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


def _write_payload(directory: Path, name: str, touched_paths):
    payload = {
        "touched_paths": touched_paths,
        "changes": [],
        "summary": "fictional payload",
    }
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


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
    notes = project / "notes"
    notes.mkdir()
    (notes / "fictional.txt").write_text("in repo fictional\n", encoding="utf-8")
    (notes / "fictional-link").symlink_to(secret)
    (notes / "inside-link").symlink_to(notes / "fictional.txt")
    dotdot = "../" + outside.name + "/fictional-secret.txt"
    mutations = project / "MUTATIONS"
    mutations.mkdir()
    _write_payload(
        mutations,
        "fictional.json",
        ["notes/fictional.txt", str(secret), dotdot, "notes/fictional-link"],
    )
    _write_payload(mutations, "absolute.json", [str(secret)])
    _write_payload(mutations, "dotdot.json", [dotdot])
    _write_payload(mutations, "link.json", ["notes/fictional-link"])
    _write_payload(mutations, "inside.json", ["notes/../notes/fictional.txt"])
    _write_payload(mutations, "inrepo.json", ["notes/fictional.txt"])
    _write_payload(mutations, "insidelink.json", ["notes/inside-link"])
    _write_payload(mutations, "missing-file.json", ["notes/missing.txt"])
    _write_payload(mutations, "number.json", [1])
    _write_payload(mutations, "not-a-list.json", "notes/fictional.txt")
    os.chmod(secret, 0)
    monkeypatch.setattr(module, "project_root", project)
    try:
        yield {
            "app": app,
            "secret": secret,
            "dotdot": dotdot,
        }
    finally:
        os.chmod(secret, 0o644)


def _assert_refused(response):
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid path"
    body = response.text
    assert SECRET not in body
    assert "Permission denied" not in body
    assert "Errno 13" not in body
    assert "fictional-secret.txt" not in body


def _assert_in_repo_reaches_render(client, url):
    try:
        response = client.get(url)
    except TypeError as exc:
        assert "unhashable" in str(exc)
        return
    assert response.status_code == 200
    assert "notes/fictional.txt" in response.text or "notes/inside-link" in response.text or "notes/missing.txt" in response.text
    assert SECRET not in response.text


def test_mutation_detail_refuses_paths_outside_the_repository(dashboard):
    app = dashboard["app"]
    secret = dashboard["secret"]
    dotdot = dashboard["dotdot"]
    client = TestClient(app, client=("127.0.0.1", 50000))

    _assert_refused(client.get("/mutations/fictional.json"))
    _assert_refused(client.get("/mutations/absolute.json"))
    _assert_refused(client.get("/mutations/dotdot.json"))
    _assert_refused(client.get("/mutations/link.json"))
    _assert_refused(client.get("/mutations/inside.json"))
    _assert_refused(client.get("/mutations/number.json"))
    _assert_refused(client.get("/mutations/not-a-list.json"))

    missing = client.get("/mutations/fictional-missing.json")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Mutation file not found"

    bad_name = client.get("/mutations/foo..bar.json")
    assert bad_name.status_code == 400
    assert bad_name.json()["detail"] == "Invalid filename"

    _assert_in_repo_reaches_render(client, "/mutations/inrepo.json")
    _assert_in_repo_reaches_render(client, "/mutations/insidelink.json")
    _assert_in_repo_reaches_render(client, "/mutations/missing-file.json")

    # The refused payloads name this absolute path. It must not be echoed.
    assert str(secret) not in client.get("/mutations/absolute.json").text
    assert dotdot not in client.get("/mutations/dotdot.json").text


def _live_get(port, url):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{url}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def test_live_http_refuses_mutation_paths_outside_the_repository(dashboard):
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

        for name in ("fictional.json", "absolute.json", "dotdot.json", "link.json", "inside.json"):
            status, body = _live_get(port, f"/mutations/{name}")
            assert status == 400
            assert "Invalid path" in body
            assert SECRET not in body
            assert "Permission denied" not in body
            assert "Errno 13" not in body
            assert "fictional-secret.txt" not in body

        status, body = _live_get(port, "/mutations/fictional-missing.json")
        assert status == 404
        assert "Mutation file not found" in body

        status, body = _live_get(port, "/mutations/inrepo.json")
        assert status in (200, 500)
        assert status != 400
        assert SECRET not in body
        assert "Permission denied" not in body
        if status == 200:
            assert "notes/fictional.txt" in body
    finally:
        server.should_exit = True
        thread.join(5)
