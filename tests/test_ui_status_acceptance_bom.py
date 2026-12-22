"""GET /api/status must report last-acceptance JSON that starts with a UTF-8 BOM."""

import json
import socket
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path
from unittest.mock import patch

import uvicorn
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BOM_NOTE = "fictional-bom-acceptance-json"
PLAIN_NOTE = "fictional-plain-acceptance-json"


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


def _write_project(root: Path) -> Path:
    reports = root / "REPORTS"
    reports.mkdir(parents=True)
    (root / "CONTROL.md").write_text("CURRENT_TASK: NONE\n", encoding="utf-8")
    return reports / "acceptance_last.json"


def _payload(note: str, status: str, exit_code: int) -> dict:
    return {
        "timestamp": "2026-12-22T00:00:00Z",
        "status": status,
        "exit_code": exit_code,
        "note": note,
    }


def _write_json(path: Path, note: str, status: str, exit_code: int, *, bom: bool) -> None:
    text = json.dumps(_payload(note, status, exit_code))
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)


def _assert_reported(body, status, exit_code):
    assert body["last_acceptance"] == "2026-12-22T00:00:00Z"
    assert body["acceptance_status"] == status
    assert body["acceptance_exit_code"] == exit_code
    assert "local_only_enforced" in body


def _assert_empty(body):
    assert body["last_acceptance"] is None
    assert body["acceptance_status"] is None
    assert body["acceptance_exit_code"] is None


def test_api_status_reads_bom_and_plain_acceptance_json(tmp_path):
    app = _load_dashboard_app()
    artifact = _write_project(tmp_path)
    _write_json(artifact, BOM_NOTE, "fail", 7, bom=True)

    with patch("project_guardian.ui.app.project_root", tmp_path):
        with patch("project_guardian.ui.app.review_queue") as mock_queue:
            mock_queue.list_pending.return_value = []
            client = TestClient(app, client=("127.0.0.1", 50000))
            bom_response = client.get("/api/status")
            assert bom_response.status_code == 200
            _assert_reported(bom_response.json(), "fail", 7)

            _write_json(artifact, PLAIN_NOTE, "pass", 0, bom=False)
            plain_response = client.get("/api/status")
            assert plain_response.status_code == 200
            _assert_reported(plain_response.json(), "pass", 0)

            artifact.write_text("{not-json", encoding="utf-8")
            invalid_response = client.get("/api/status")
            assert invalid_response.status_code == 200
            _assert_empty(invalid_response.json())

            artifact.unlink()
            missing_response = client.get("/api/status")
            assert missing_response.status_code == 200
            _assert_empty(missing_response.json())


def test_live_uvicorn_reports_bom_acceptance_json(tmp_path):
    app = _load_dashboard_app()
    artifact = _write_project(tmp_path)
    _write_json(artifact, BOM_NOTE, "fail", 3, bom=True)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    with patch("project_guardian.ui.app.project_root", tmp_path):
        with patch("project_guardian.ui.app.review_queue") as mock_queue:
            mock_queue.list_pending.return_value = []
            config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                for _ in range(50):
                    if server.started:
                        break
                    time.sleep(0.1)
                assert server.started
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/status", timeout=10
                ) as response:
                    assert response.status == 200
                    body = json.loads(response.read().decode("utf-8"))
                _assert_reported(body, "fail", 3)
                assert BOM_NOTE not in json.dumps(body)
            finally:
                server.should_exit = True
                thread.join(timeout=5)
