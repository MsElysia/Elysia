"""GET /api/status must not report acceptance JSON that resolves outside REPORTS/."""

import json
import os
import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SECRET = "FICTIONAL_OUTSIDE_JSON_do_not_report"
INSIDE_NOTE = "fictional-inside-acceptance-json"
SIBLING_NOTE = "fictional-sibling-acceptance-json"


def _load_dashboard_app():
    """Load the real FastAPI app.

    ``python -m uvicorn project_guardian.ui.app:app`` still runs
    ``project_guardian/__init__.py``, which imports GuardianCore. That import
    fails on this checkout because ``project_guardian.module_activity`` is
    absent. This route does not need that module.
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


def _retarget(path: Path, target: Path) -> None:
    if path.is_symlink() or path.exists():
        path.unlink()
    path.symlink_to(target)


def _write_json(path: Path, note: str, status: str = "pass", exit_code: int = 0) -> None:
    path.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-21T00:00:00",
                "status": status,
                "exit_code": exit_code,
                "note": note,
            }
        ),
        encoding="utf-8",
    )


def _assert_empty_acceptance(body):
    assert body["last_acceptance"] is None
    assert body["acceptance_status"] is None
    assert body["acceptance_exit_code"] is None
    assert SECRET not in json.dumps(body)
    assert "local_only_enforced" in body


def _assert_reported(body, status, exit_code):
    assert body["last_acceptance"] == "2026-12-21T00:00:00"
    assert body["acceptance_status"] == status
    assert body["acceptance_exit_code"] == exit_code
    assert SECRET not in json.dumps(body)


def test_api_status_skips_acceptance_json_outside_reports(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    reports = project / "REPORTS"
    reports.mkdir()
    (project / "CONTROL.md").write_text("CURRENT_TASK: NONE\n", encoding="utf-8")
    secret = outside / "fictional-outside.json"
    _write_json(secret, SECRET)
    locked = outside / "locked-outside.json"
    _write_json(locked, SECRET)
    notes = project / "notes"
    notes.mkdir()
    in_repo = notes / "fictional.json"
    _write_json(in_repo, SECRET)
    sibling = reports / "sibling.json"
    _write_json(sibling, SIBLING_NOTE, status="fail", exit_code=3)
    hop = reports / "hop.json"
    hop.symlink_to(secret)
    artifact = reports / "acceptance_last.json"
    original_root = module.project_root
    monkeypatch.setattr(module, "project_root", project)
    client = TestClient(
        app,
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )
    os.chmod(locked, 0)
    try:
        outside_targets = (
            secret,
            locked,
            outside,
            outside / "missing-outside.json",
            in_repo,
            project,
            hop,
        )
        for target in outside_targets:
            _retarget(artifact, target)
            response = client.get("/api/status")
            assert response.status_code == 200
            _assert_empty_acceptance(response.json())
            assert SECRET in secret.read_text(encoding="utf-8")

        if artifact.is_symlink() or artifact.exists():
            artifact.unlink()
        artifact.symlink_to(artifact)
        response = client.get("/api/status")
        assert response.status_code == 200
        _assert_empty_acceptance(response.json())

        if artifact.is_symlink() or artifact.exists():
            artifact.unlink()
        response = client.get("/api/status")
        assert response.status_code == 200
        _assert_empty_acceptance(response.json())

        _write_json(artifact, INSIDE_NOTE, status="fail", exit_code=3)
        response = client.get("/api/status")
        assert response.status_code == 200
        _assert_reported(response.json(), "fail", 3)

        _retarget(artifact, sibling)
        response = client.get("/api/status")
        assert response.status_code == 200
        _assert_reported(response.json(), "fail", 3)
    finally:
        os.chmod(locked, 0o644)
        module.project_root = original_root


def _live_get(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_http_skips_acceptance_json_outside_reports(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    reports = project / "REPORTS"
    reports.mkdir()
    (project / "CONTROL.md").write_text("CURRENT_TASK: NONE\n", encoding="utf-8")
    secret = outside / "fictional-outside.json"
    _write_json(secret, SECRET)
    artifact = reports / "acceptance_last.json"
    artifact.symlink_to(secret)
    original_root = module.project_root
    monkeypatch.setattr(module, "project_root", project)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(50):
            if server.started:
                break
            threading.Event().wait(0.1)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        status, body = _live_get(port)
        assert status == 200
        _assert_empty_acceptance(body)

        artifact.unlink()
        _write_json(artifact, INSIDE_NOTE, status="fail", exit_code=3)
        status, body = _live_get(port)
        assert status == 200
        _assert_reported(body, "fail", 3)
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        module.project_root = original_root
