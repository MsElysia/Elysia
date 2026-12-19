"""POST /control/run-acceptance must not copy a log that resolves outside REPORTS/."""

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
SECRET = "FICTIONAL_OUTSIDE_SECRET_do_not_copy"
INSIDE_LABEL = "fictional-inside-acceptance-log"
SIBLING_LABEL = "fictional-sibling-acceptance-log"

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


def _install_powershell(tmp_path, monkeypatch):
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "powershell"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ.get("PATH", ""))
    return stub_dir


def _retarget(log: Path, target: Path) -> None:
    if log.is_symlink() or log.exists():
        log.unlink()
    log.symlink_to(target)


def _history_texts(history: Path):
    if not history.exists():
        return []
    texts = []
    for path in sorted(history.iterdir()):
        if path.is_file() or path.is_symlink():
            try:
                texts.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                texts.append("")
    return texts


def _assert_secret_absent(history: Path):
    for text in _history_texts(history):
        assert SECRET not in text
        assert "fictional-secret.txt" not in text
        assert "locked-secret.txt" not in text


def _assert_completed(response):
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "completed"
    assert body["success"] is True
    assert body["exit_code"] == 0
    assert SECRET not in response.text
    return body


def _latest_history_json(history: Path):
    files = sorted(history.glob("*_pass_0.json"))
    assert files
    return json.loads(files[-1].read_text(encoding="utf-8"))


def test_run_acceptance_skips_a_log_outside_reports(tmp_path, monkeypatch):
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
    in_repo = notes / "fictional.txt"
    in_repo.write_text(SECRET + "\n", encoding="utf-8")
    scripts = project / "scripts"
    reports = project / "REPORTS"
    scripts.mkdir()
    reports.mkdir()
    (scripts / "acceptance.ps1").write_text("exit 0\n", encoding="utf-8")
    (reports / "acceptance_last.json").write_text(
        json.dumps({"status": "pass", "exit_code": 0, "note": "keep-fictional"}),
        encoding="utf-8",
    )
    sibling = reports / "sibling.log"
    sibling.write_text(SIBLING_LABEL + "\n", encoding="utf-8")
    hop = reports / "hop.log"
    hop.symlink_to(secret)
    log = reports / "acceptance_last.log"
    log.write_text(INSIDE_LABEL + "\n", encoding="utf-8")
    os.chmod(locked, 0)
    original_root = module.project_root
    monkeypatch.setattr(module, "project_root", project)
    stub_dir = _install_powershell(tmp_path, monkeypatch)
    client = TestClient(
        app,
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )
    history = reports / "acceptance_history"
    try:
        outside_targets = (
            secret,
            locked,
            outside,
            outside / "missing-secret.txt",
            in_repo,
            project,
            hop,
        )
        for target in outside_targets:
            if history.exists():
                for path in history.iterdir():
                    path.unlink()
            _retarget(log, target)
            _assert_completed(client.post("/control/run-acceptance"))
            _assert_secret_absent(history)
            assert list(history.glob("*.log")) == []
            assert list(history.glob("*.tmp")) == []
            saved = _latest_history_json(history)
            assert saved["note"] == "keep-fictional"
            assert saved.get("log_copied") is not True
            assert secret.read_text(encoding="utf-8") == SECRET + "\n"

        _retarget(log, log)
        _assert_completed(client.post("/control/run-acceptance"))
        _assert_secret_absent(history)
        assert list(history.glob("*.log")) == []

        if log.is_symlink() or log.exists():
            log.unlink()
        _assert_completed(client.post("/control/run-acceptance"))
        saved = _latest_history_json(history)
        assert saved.get("log_copied") is not True
        assert list(history.glob("*_pass_0.log")) == []

        log.write_text(INSIDE_LABEL + "\n", encoding="utf-8")
        _assert_completed(client.post("/control/run-acceptance"))
        copied = list(history.glob("*_pass_0.log"))
        assert copied
        assert INSIDE_LABEL in copied[-1].read_text(encoding="utf-8")
        assert SECRET not in copied[-1].read_text(encoding="utf-8")
        saved = _latest_history_json(history)
        assert saved["log_copied"] is True
        assert list(history.glob("*.tmp")) == []

        _retarget(log, sibling)
        _assert_completed(client.post("/control/run-acceptance"))
        copied = [
            path
            for path in history.glob("*_pass_0.log")
            if SIBLING_LABEL in path.read_text(encoding="utf-8")
        ]
        assert copied
        saved = _latest_history_json(history)
        assert saved["log_copied"] is True
        invocation = (stub_dir / "invocations.txt").read_text(encoding="utf-8")
        assert "acceptance.ps1" in invocation
    finally:
        os.chmod(locked, 0o644)
        module.project_root = original_root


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


def test_live_http_skips_a_log_outside_reports(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    secret = outside / "fictional-secret.txt"
    secret.write_text(SECRET + "\n", encoding="utf-8")
    scripts = project / "scripts"
    reports = project / "REPORTS"
    scripts.mkdir()
    reports.mkdir()
    (scripts / "acceptance.ps1").write_text("exit 0\n", encoding="utf-8")
    (reports / "acceptance_last.json").write_text(
        json.dumps({"status": "pass", "exit_code": 0, "note": "keep-fictional"}),
        encoding="utf-8",
    )
    log = reports / "acceptance_last.log"
    log.symlink_to(secret)
    original_root = module.project_root
    monkeypatch.setattr(module, "project_root", project)
    _install_powershell(tmp_path, monkeypatch)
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
        history = reports / "acceptance_history"

        status, body = _live_post(port)
        assert status == 200
        assert body["status"] == "completed"
        assert body["success"] is True
        assert body["exit_code"] == 0
        assert SECRET not in json.dumps(body)
        _assert_secret_absent(history)
        assert list(history.glob("*.log")) == []
        assert list(history.glob("*.tmp")) == []
        saved = _latest_history_json(history)
        assert saved["note"] == "keep-fictional"
        assert saved.get("log_copied") is not True

        if log.is_symlink() or log.exists():
            log.unlink()
        log.write_text(INSIDE_LABEL + "\n", encoding="utf-8")
        ok_status, ok_body = _live_post(port)
        assert ok_status == 200
        assert ok_body["status"] == "completed"
        assert ok_body["success"] is True
        copied = [
            path
            for path in history.glob("*_pass_0.log")
            if INSIDE_LABEL in path.read_text(encoding="utf-8")
        ]
        assert copied
        saved = _latest_history_json(history)
        assert saved["log_copied"] is True
        assert list(history.glob("*.tmp")) == []
    finally:
        server.should_exit = True
        thread.join(5)
        module.project_root = original_root
