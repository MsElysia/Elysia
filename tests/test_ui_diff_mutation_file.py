"""GET /diff must not read a mutation file outside MUTATIONS/."""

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


def _payload() -> str:
    return json.dumps(
        {
            "summary": "fictional inside",
            "touched_paths": ["notes/fictional.txt"],
            "changes": [{"path": "notes/fictional.txt", "content": "proposed fictional\n"}],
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
    locked = outside / "locked-secret.txt"
    locked.write_text(SECRET + "\nnot json\n", encoding="utf-8")
    absolute = outside / "abs-secret.json"
    absolute.write_text(SECRET + "\nnot json\n", encoding="utf-8")
    notes = project / "notes"
    notes.mkdir()
    (notes / "fictional.txt").write_text("in repo fictional\n", encoding="utf-8")
    mutations = project / "MUTATIONS"
    mutations.mkdir()
    inside = mutations / "inside.json"
    inside.write_text(_payload(), encoding="utf-8")
    (mutations / "linked.json").symlink_to(secret)
    (mutations / "locked.json").symlink_to(locked)
    (mutations / "dirlink.json").symlink_to(outside)
    (mutations / "dangling.json").symlink_to(outside / "missing-secret.txt")
    (mutations / "repofile.json").symlink_to(notes / "fictional.txt")
    (mutations / "parentlink.json").symlink_to(project)
    (mutations / "inside-link.json").symlink_to(inside)
    (mutations / "inside-missing.json").symlink_to(mutations / "nope.json")
    (mutations / "chain-hop.json").symlink_to(secret)
    (mutations / "chain.json").symlink_to(mutations / "chain-hop.json")
    hop = mutations / "hop"
    hop.symlink_to(outside)
    os.chmod(locked, 0)
    monkeypatch.setattr(module, "project_root", project)
    try:
        yield {
            "app": app,
            "locked": locked,
            "absolute": absolute,
        }
    finally:
        os.chmod(locked, 0o644)


def _assert_refused(response):
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid mutation filename"
    body = response.text
    assert SECRET not in body
    assert "Permission denied" not in body
    assert "Errno 13" not in body
    assert "Errno 21" not in body
    assert "Is a directory" not in body
    assert "Expecting value" not in body
    assert "fictional-secret.txt" not in body
    assert "locked-secret.txt" not in body
    assert "abs-secret.json" not in body


def _assert_reaches_renderer(response):
    assert response.status_code in (200, 500)
    assert response.status_code != 400
    body = response.text
    assert "Invalid mutation filename" not in body
    assert "Error reading mutation file" not in body
    assert SECRET not in body
    if response.status_code == 200:
        assert "Diff Viewer" in body
        assert "fictional inside" in body or "notes/fictional.txt" in body


def _diff(client, mutation, path="notes/fictional.txt"):
    return client.get("/diff", params={"mutation": mutation, "path": path})


def test_diff_refuses_a_mutation_file_outside_mutations(dashboard):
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
        "MUTATIONS/linked.json",
        "hop/abs-secret.json",
        str(dashboard["absolute"]),
    ):
        _assert_refused(_diff(client, name))

    missing = _diff(client, "fictional-missing.json")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Mutation file not found"

    inside_missing = _diff(client, "inside-missing.json")
    assert inside_missing.status_code == 404
    assert inside_missing.json()["detail"] == "Mutation file not found"

    dotdot = _diff(client, "../outside.json")
    assert dotdot.status_code == 400
    assert dotdot.json()["detail"] == "Invalid mutation filename"

    _assert_reaches_renderer(_diff(client, "inside.json"))
    _assert_reaches_renderer(_diff(client, "inside-link.json"))
    _assert_reaches_renderer(_diff(client, "MUTATIONS/inside.json"))


def _live_get(port, mutation, path="notes/fictional.txt"):
    query = urllib.parse.urlencode({"mutation": mutation, "path": path})
    request = urllib.request.Request(f"http://127.0.0.1:{port}/diff?{query}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def test_live_http_refuses_a_diff_mutation_file_outside_mutations(dashboard):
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
            "MUTATIONS/linked.json",
            "hop/abs-secret.json",
            str(dashboard["absolute"]),
        ):
            status, body = _live_get(port, name)
            assert status == 400, name
            assert "Invalid mutation filename" in body
            assert SECRET not in body
            assert "Permission denied" not in body
            assert "Errno 13" not in body
            assert "Errno 21" not in body
            assert "Expecting value" not in body
            assert "fictional-secret.txt" not in body
            assert "abs-secret.json" not in body

        status, body = _live_get(port, "fictional-missing.json")
        assert status == 404
        assert "Mutation file not found" in body

        status, body = _live_get(port, "inside-missing.json")
        assert status == 404
        assert "Mutation file not found" in body

        status, body = _live_get(port, "../outside.json")
        assert status == 400
        assert "Invalid mutation filename" in body

        for name in ("inside.json", "inside-link.json", "MUTATIONS/inside.json"):
            status, body = _live_get(port, name)
            assert status in (200, 500), name
            assert status != 400
            assert "Error reading mutation file" not in body
            assert "Invalid mutation filename" not in body
            assert SECRET not in body
            if status == 200:
                assert "Diff Viewer" in body
    finally:
        server.should_exit = True
        thread.join(5)
