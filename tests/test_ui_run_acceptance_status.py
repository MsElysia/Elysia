"""POST /control/run-acceptance must report a non-zero script as a failure."""

import json
import os
import stat
import sys
import textwrap
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

STUB = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import sys
    from pathlib import Path
    args = sys.argv[1:]
    if "-File" not in args:
        sys.stderr.write("missing -File\\n")
        raise SystemExit(99)
    script = Path(args[args.index("-File") + 1])
    Path(sys.argv[0]).with_name("invocations.txt").open("a", encoding="utf-8").write(
        str(script) + "\\n"
    )
    code = 0
    for line in script.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("exit "):
            code = int(stripped.split()[1])
        elif low.startswith("stderr:"):
            sys.stderr.write(stripped.split(":", 1)[1].strip() + "\\n")
        elif stripped and not stripped.startswith("#"):
            sys.stdout.write(stripped + "\\n")
    raise SystemExit(code)
    """
)


def _load_dashboard_app():
    """Load the real FastAPI app without importing GuardianCore."""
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


def _install_powershell(tmp_path, monkeypatch):
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "powershell"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ.get("PATH", ""))
    return stub_dir


def _seed_project(tmp_path, script_text, artifact=None, log_text=None):
    scripts = tmp_path / "scripts"
    reports = tmp_path / "REPORTS"
    scripts.mkdir(exist_ok=True)
    reports.mkdir(exist_ok=True)
    script = scripts / "acceptance.ps1"
    script.write_text(script_text, encoding="utf-8")
    artifact_path = reports / "acceptance_last.json"
    log_path = reports / "acceptance_last.log"
    if artifact is None:
        if artifact_path.exists():
            artifact_path.unlink()
    else:
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
    if log_text is None:
        if log_path.exists():
            log_path.unlink()
    else:
        log_path.write_text(log_text, encoding="utf-8")
    return script, artifact_path, log_path


def _post(client):
    return client.post("/control/run-acceptance")


def _assert_no_temp_files(tmp_path):
    history = tmp_path / "REPORTS" / "acceptance_history"
    if not history.exists():
        return
    temps = list(history.glob("*.tmp"))
    assert temps == []


def test_failed_acceptance_reports_script_result(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    monkeypatch.setattr(module, "project_root", tmp_path)
    stub_dir = _install_powershell(tmp_path, monkeypatch)
    script, artifact_path, log_path = _seed_project(
        tmp_path,
        "api_key: fictional-secret-value\nstderr: fictional acceptance failed\nexit 3\n",
        {"status": "fail", "exit_code": 3, "note": "keep-fictional"},
        "fictional log\n",
    )
    original_artifact = artifact_path.read_text(encoding="utf-8")
    original_log = log_path.read_text(encoding="utf-8")
    client = TestClient(app, client=("127.0.0.1", 50000))

    failed = _post(client)
    assert failed.status_code == 500
    body = failed.json()
    assert body["status"] == "failed"
    assert body["success"] is False
    assert body["exit_code"] == 3
    assert "fictional-secret-value" not in body["stdout"]
    assert "api_key: [REDACTED]" in body["stdout"]
    assert body["stderr"] == "fictional acceptance failed\n"
    assert "cannot access local variable" not in json.dumps(body)
    assert artifact_path.read_text(encoding="utf-8") == original_artifact
    assert log_path.read_text(encoding="utf-8") == original_log
    history = tmp_path / "REPORTS" / "acceptance_history"
    copied_json = list(history.glob("*_fail_3.json"))
    copied_log = list(history.glob("*_fail_3.log"))
    assert len(copied_json) == 1
    assert len(copied_log) == 1
    saved = json.loads(copied_json[0].read_text(encoding="utf-8"))
    assert saved["note"] == "keep-fictional"
    assert saved["log_copied"] is True
    assert copied_log[0].read_text(encoding="utf-8") == original_log
    _assert_no_temp_files(tmp_path)
    invocation = (stub_dir / "invocations.txt").read_text(encoding="utf-8").strip()
    assert invocation.endswith("acceptance.ps1")

    _seed_project(
        tmp_path,
        "token: fictional-ok-token\nexit 0\n",
        {"status": "pass", "exit_code": 0, "note": "keep-fictional"},
        "fictional ok log\n",
    )
    passed = _post(client)
    assert passed.status_code == 200
    ok = passed.json()
    assert ok["status"] == "completed"
    assert ok["success"] is True
    assert ok["exit_code"] == 0
    assert "fictional-ok-token" not in ok["stdout"]
    assert "token: [REDACTED]" in ok["stdout"]
    assert list(history.glob("*_pass_0.json"))
    assert list(history.glob("*_pass_0.log"))
    _assert_no_temp_files(tmp_path)

    artifact_path.unlink()
    log_path.unlink()
    script.write_text("exit 2\n", encoding="utf-8")
    bare = _post(client)
    assert bare.status_code == 500
    bare_body = bare.json()
    assert bare_body["status"] == "failed"
    assert bare_body["success"] is False
    assert bare_body["exit_code"] == 2
    assert bare_body["status"] != "completed"

    script.unlink()
    missing = _post(client)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "acceptance.ps1 not found"


def _live_post(port):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/control/run-acceptance",
        data=b"",
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_http_reports_failed_acceptance(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    monkeypatch.setattr(module, "project_root", tmp_path)
    _install_powershell(tmp_path, monkeypatch)
    _seed_project(
        tmp_path,
        "api_key: fictional-secret-value\nstderr: fictional acceptance failed\nexit 3\n",
        {"status": "fail", "exit_code": 3, "note": "keep-fictional"},
        "fictional log\n",
    )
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

        status, body = _live_post(port)
        assert status == 500
        assert body["status"] == "failed"
        assert body["success"] is False
        assert body["exit_code"] == 3
        assert "fictional-secret-value" not in body["stdout"]
        assert "api_key: [REDACTED]" in body["stdout"]
        assert "fictional acceptance failed" in body["stderr"]
        history = tmp_path / "REPORTS" / "acceptance_history"
        assert list(history.glob("*_fail_3.json"))
        assert list(history.glob("*_fail_3.log"))
        _assert_no_temp_files(tmp_path)

        _seed_project(
            tmp_path,
            "exit 0\n",
            {"status": "pass", "exit_code": 0},
            "fictional ok log\n",
        )
        ok_status, ok_body = _live_post(port)
        assert ok_status == 200
        assert ok_body["status"] == "completed"
        assert ok_body["success"] is True
        assert ok_body["exit_code"] == 0
        assert list(history.glob("*_pass_0.log"))
        _assert_no_temp_files(tmp_path)
    finally:
        server.should_exit = True
        thread.join(5)
