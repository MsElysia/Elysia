"""GET /api/acceptance-log and GET /acceptance-log must not read a file outside REPORTS/."""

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
INSIDE_LABEL = "fictional-inside-acceptance-log"
OLDER_LABEL = "fictional-older-history-log"
ROUTES = ("/api/acceptance-log", "/acceptance-log")


def _load_dashboard_app():
    """Load the real FastAPI app.

    ``python -m uvicorn project_guardian.ui.app:app`` still runs
    ``project_guardian/__init__.py``, which imports GuardianCore. That import
    fails on this checkout because ``project_guardian.module_activity`` is
    absent. These log routes do not need that module.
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
    locked = outside / "locked-secret.txt"
    locked.write_text(SECRET + "\n", encoding="utf-8")
    notes = project / "notes"
    notes.mkdir()
    (notes / "fictional.txt").write_text("in repo fictional\n", encoding="utf-8")
    reports = project / "REPORTS"
    reports.mkdir()
    history = reports / "acceptance_history"
    history.mkdir()
    (reports / "sibling.log").write_text(INSIDE_LABEL + "\n", encoding="utf-8")
    (history / "older.log").write_text(OLDER_LABEL + "\n", encoding="utf-8")
    (reports / "hop.log").symlink_to(secret)
    log = reports / "acceptance_last.log"
    log.write_text(INSIDE_LABEL + "\n", encoding="utf-8")
    os.chmod(locked, 0)
    original_root = module.project_root
    monkeypatch.setattr(module, "project_root", project)
    try:
        yield {
            "app": app,
            "log": log,
            "secret": secret,
            "locked": locked,
            "outside": outside,
            "notes": notes / "fictional.txt",
            "project": project,
            "reports": reports,
            "sibling": reports / "sibling.log",
            "older": history / "older.log",
            "hop": reports / "hop.log",
        }
    finally:
        os.chmod(locked, 0o644)
        module.project_root = original_root


def _retarget(log: Path, target: Path) -> None:
    if log.is_symlink() or log.exists():
        log.unlink()
    log.symlink_to(target)


def _assert_refused(response):
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid acceptance log"
    body = response.text
    assert SECRET not in body
    assert "Permission denied" not in body
    assert "Errno 13" not in body
    assert "Errno 21" not in body
    assert "Is a directory" not in body
    assert "fictional-secret.txt" not in body
    assert "locked-secret.txt" not in body
    assert "in repo fictional" not in body


def _assert_api_log(response, label):
    assert response.status_code == 200
    body = response.json()
    assert label in body["log"]
    assert SECRET not in body["log"]
    assert body["timestamp"]


def _assert_page_allows_file(response, label):
    assert response.status_code in (200, 500)
    assert response.status_code != 400
    body = response.text
    assert "Invalid acceptance log" not in body
    assert SECRET not in body
    if response.status_code == 200:
        assert label in body


def test_acceptance_log_refuses_a_file_outside_reports(dashboard):
    client = TestClient(
        dashboard["app"],
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )
    log = dashboard["log"]

    outside_targets = (
        dashboard["secret"],
        dashboard["locked"],
        dashboard["outside"],
        dashboard["outside"] / "missing-secret.txt",
        dashboard["notes"],
        dashboard["project"],
        dashboard["hop"],
    )
    for target in outside_targets:
        _retarget(log, target)
        for route in ROUTES:
            _assert_refused(client.get(route))

    _retarget(log, log)
    for route in ROUTES:
        _assert_refused(client.get(route))

    if log.is_symlink() or log.exists():
        log.unlink()
    missing = client.get("/api/acceptance-log")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Acceptance log not found"
    page = client.get("/acceptance-log")
    assert page.status_code != 400
    assert "Invalid acceptance log" not in page.text
    assert SECRET not in page.text

    _retarget(log, dashboard["reports"] / "missing-inside.log")
    inside_missing = client.get("/api/acceptance-log")
    assert inside_missing.status_code == 404
    assert inside_missing.json()["detail"] == "Acceptance log not found"

    if log.is_symlink() or log.exists():
        log.unlink()
    log.write_text(INSIDE_LABEL + "\n", encoding="utf-8")
    _assert_api_log(client.get("/api/acceptance-log"), INSIDE_LABEL)
    _assert_page_allows_file(client.get("/acceptance-log"), INSIDE_LABEL)

    queried = client.get("/api/acceptance-log?history=older.log")
    _assert_api_log(queried, INSIDE_LABEL)
    assert OLDER_LABEL not in queried.text

    _retarget(log, dashboard["sibling"])
    _assert_api_log(client.get("/api/acceptance-log"), INSIDE_LABEL)
    _assert_page_allows_file(client.get("/acceptance-log"), INSIDE_LABEL)

    _retarget(log, dashboard["older"])
    _assert_api_log(client.get("/api/acceptance-log"), OLDER_LABEL)


def _live_get(port, url):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{url}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def test_live_http_refuses_an_acceptance_log_outside_reports(dashboard):
    app = dashboard["app"]
    log = dashboard["log"]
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

        for target in (
            dashboard["secret"],
            dashboard["locked"],
            dashboard["outside"],
            dashboard["outside"] / "missing-secret.txt",
            dashboard["hop"],
            log,
        ):
            _retarget(log, target)
            for route in ROUTES:
                status, body = _live_get(port, route)
                assert status == 400, (route, target, status, body[:200])
                assert "Invalid acceptance log" in body
                assert SECRET not in body
                assert "Permission denied" not in body
                assert "Errno 13" not in body
                assert "Errno 21" not in body
                assert "Is a directory" not in body
                assert "fictional-secret.txt" not in body

        if log.is_symlink() or log.exists():
            log.unlink()
        status, body = _live_get(port, "/api/acceptance-log")
        assert status == 404
        assert "Acceptance log not found" in body
        assert SECRET not in body

        log.write_text(INSIDE_LABEL + "\n", encoding="utf-8")
        status, body = _live_get(port, "/api/acceptance-log")
        assert status == 200
        assert INSIDE_LABEL in body
        assert SECRET not in body
        status, body = _live_get(port, "/acceptance-log")
        assert status in (200, 500)
        assert status != 400
        assert "Invalid acceptance log" not in body
        assert SECRET not in body
        if status == 200:
            assert INSIDE_LABEL in body

        _retarget(log, dashboard["older"])
        status, body = _live_get(port, "/api/acceptance-log")
        assert status == 200
        assert OLDER_LABEL in body
        assert SECRET not in body
    finally:
        server.should_exit = True
        thread.join(5)
