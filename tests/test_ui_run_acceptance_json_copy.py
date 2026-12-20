"""POST /control/run-acceptance must not copy JSON that resolves outside REPORTS/."""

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
SECRET = "FICTIONAL_OUTSIDE_JSON_do_not_copy"
INSIDE_NOTE = "fictional-inside-acceptance-json"
SIBLING_NOTE = "fictional-sibling-acceptance-json"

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


def _retarget(path: Path, target: Path) -> None:
    if path.is_symlink() or path.exists():
        path.unlink()
    path.symlink_to(target)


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
        assert "fictional-outside.json" not in text
        assert "locked-outside.json" not in text


def _assert_completed(response):
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "completed"
    assert body["success"] is True
    assert body["exit_code"] == 0
    assert SECRET not in response.text
    return body


def _write_json(path: Path, note: str) -> None:
    path.write_text(
        json.dumps({"status": "pass", "exit_code": 0, "note": note}),
        encoding="utf-8",
    )


def test_run_acceptance_skips_json_outside_reports(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    secret = outside / "fictional-outside.json"
    _write_json(secret, SECRET)
    locked = outside / "locked-outside.json"
    _write_json(locked, SECRET)
    notes = project / "notes"
    notes.mkdir()
    in_repo = notes / "fictional.json"
    _write_json(in_repo, SECRET)
    scripts = project / "scripts"
    reports = project / "REPORTS"
    scripts.mkdir()
    reports.mkdir()
    (scripts / "acceptance.ps1").write_text("exit 0\n", encoding="utf-8")
    sibling = reports / "sibling.json"
    _write_json(sibling, SIBLING_NOTE)
    hop = reports / "hop.json"
    hop.symlink_to(secret)
    artifact = reports / "acceptance_last.json"
    _write_json(artifact, INSIDE_NOTE)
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
            outside / "missing-outside.json",
            in_repo,
            project,
            hop,
        )
        for target in outside_targets:
            if history.exists():
                for path in history.iterdir():
                    path.unlink()
            _retarget(artifact, target)
            _assert_completed(client.post("/control/run-acceptance"))
            _assert_secret_absent(history)
            assert list(history.glob("*.json")) == []
            assert list(history.glob("*.tmp")) == []
            assert SECRET in secret.read_text(encoding="utf-8")

        _retarget(artifact, artifact)
        _assert_completed(client.post("/control/run-acceptance"))
        _assert_secret_absent(history)
        assert list(history.glob("*.json")) == []

        if artifact.is_symlink() or artifact.exists():
            artifact.unlink()
        _assert_completed(client.post("/control/run-acceptance"))
        assert list(history.glob("*.json")) == []

        _write_json(artifact, INSIDE_NOTE)
        _assert_completed(client.post("/control/run-acceptance"))
        copied = list(history.glob("*_pass_0.json"))
        assert copied
        saved = json.loads(copied[-1].read_text(encoding="utf-8"))
        assert saved["note"] == INSIDE_NOTE
        assert SECRET not in copied[-1].read_text(encoding="utf-8")
        assert list(history.glob("*.tmp")) == []

        _retarget(artifact, sibling)
        _assert_completed(client.post("/control/run-acceptance"))
        copied = [
            path
            for path in history.glob("*_pass_0.json")
            if SIBLING_NOTE in path.read_text(encoding="utf-8")
        ]
        assert copied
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


def test_live_http_skips_json_outside_reports(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    secret = outside / "fictional-outside.json"
    _write_json(secret, SECRET)
    scripts = project / "scripts"
    reports = project / "REPORTS"
    scripts.mkdir()
    reports.mkdir()
    (scripts / "acceptance.ps1").write_text("exit 0\n", encoding="utf-8")
    artifact = reports / "acceptance_last.json"
    artifact.symlink_to(secret)
    original_root = module.project_root
    monkeypatch.setattr(module, "project_root", project)
    stub_dir = _install_powershell(tmp_path, monkeypatch)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    history = reports / "acceptance_history"
    try:
        for _ in range(50):
            if server.started:
                break
            thread.join(0.1)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        status, body = _live_post(port)
        assert status == 200
        assert body["status"] == "completed"
        assert body["success"] is True
        assert SECRET not in json.dumps(body)
        _assert_secret_absent(history)
        assert list(history.glob("*.json")) == []
        assert SECRET in secret.read_text(encoding="utf-8")

        if artifact.is_symlink() or artifact.exists():
            artifact.unlink()
        _write_json(artifact, INSIDE_NOTE)
        status, body = _live_post(port)
        assert status == 200
        assert body["status"] == "completed"
        copied = list(history.glob("*_pass_0.json"))
        assert copied
        saved = json.loads(copied[-1].read_text(encoding="utf-8"))
        assert saved["note"] == INSIDE_NOTE
        invocation = (stub_dir / "invocations.txt").read_text(encoding="utf-8")
        assert "acceptance.ps1" in invocation
    finally:
        server.should_exit = True
        thread.join(5)
        module.project_root = original_root
