"""POST /tasks/create writes a READ_ONLY_ANALYSIS contract the runtime parser accepts."""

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
TEMPLATE = ROOT / "project_guardian" / "ui" / "templates" / "task_builder.html"
REPO_CONTRACT = """TASK_TYPE: READ_ONLY_ANALYSIS
ANALYSIS_KIND: REPO_SUMMARY
INPUTS:
  - type: repo
    value: .
OUTPUT_REPORT: REPORTS/fictional-summary.json
"""
FILE_CONTRACT = """TASK_TYPE: READ_ONLY_ANALYSIS
ANALYSIS_KIND: FILE_SET
INPUTS:
  - type: file
    value: docs/fictional.txt
  - type: file
    value: notes/fictional.md
OUTPUT_REPORT: REPORTS/fictional-files.json
"""


def _load_dashboard_app():
    """Load the real FastAPI app without importing GuardianCore.

    ``project_guardian/__init__.py`` imports GuardianCore, which imports the
    missing ``project_guardian.module_activity``. Creating a task file does
    not need that module.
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


def _load_contract(tasks_dir: Path, task_id: str) -> dict:
    """Run GuardianCore.load_task_contract from its source.

    Importing ``project_guardian.core`` fails before that method is defined:
    it imports ``log_autonomy_exploration_routine``, which
    ``planner_readiness`` does not define, and ``module_activity`` is absent.
    Those modules belong to other lanes. This executes the method body from
    ``core.py`` and does not substitute a parser.
    """
    import ast
    import hashlib
    from typing import Any, Dict

    source_path = ROOT / "project_guardian" / "core.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    func = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "GuardianCore":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "load_task_contract":
                    func = item
                    break
    if func is None:
        raise AssertionError("load_task_contract is missing from core.py")
    module = ast.Module(body=[func], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"hashlib": hashlib, "Dict": Dict, "Any": Any}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["load_task_contract"](types.SimpleNamespace(tasks_dir=tasks_dir), task_id)


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    (tmp_path / "TASKS").mkdir()
    (tmp_path / "CONTROL.md").write_text("CURRENT_TASK: NONE\n", encoding="utf-8")
    monkeypatch.setattr(module, "project_root", tmp_path)
    return app, tmp_path


def _client(app):
    return TestClient(app, client=("127.0.0.1", 50000))


def _data(task_id, task_type, **extra):
    data = {"task_id": task_id, "task_type": task_type}
    data.update(extra)
    return data


def _pairs(task_id, task_type, **extra):
    pairs = [("task_id", task_id), ("task_type", task_type)]
    for key, value in extra.items():
        if isinstance(value, list):
            pairs.extend((key, item) for item in value)
        else:
            pairs.append((key, value))
    return pairs


def test_template_offers_read_only_analysis():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert 'value="READ_ONLY_ANALYSIS"' in text
    assert 'name="analysis_kind"' in text
    assert 'name="output_report"' in text
    assert 'name="input_type"' in text
    assert 'name="input_value"' in text


def test_create_read_only_analysis_contract(dashboard):
    app, root = dashboard
    client = _client(app)
    control_before = (root / "CONTROL.md").read_text(encoding="utf-8")

    missing = client.post(
        "/tasks/create",
        data=_data("TASK-FICTIONAL-ROA", "READ_ONLY_ANALYSIS", activate_now="true"),
    )
    assert missing.status_code == 400
    assert "ANALYSIS_KIND" in missing.json()["detail"]
    assert not (root / "TASKS" / "TASK-FICTIONAL-ROA.md").exists()
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    bad_report = client.post(
        "/tasks/create",
        data=_data(
            "TASK-FICTIONAL-ROA",
            "READ_ONLY_ANALYSIS",
            analysis_kind="REPO_SUMMARY",
            output_report="REPORTS/../fictional.json",
            input_type=["repo"],
            input_value=["."],
            activate_now="true",
        ),
    )
    assert bad_report.status_code == 400
    assert "OUTPUT_REPORT" in bad_report.json()["detail"]
    assert not (root / "TASKS" / "TASK-FICTIONAL-ROA.md").exists()
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before

    mismatched = client.post(
        "/tasks/create",
        data=_data(
            "TASK-FICTIONAL-URL",
            "READ_ONLY_ANALYSIS",
            analysis_kind="URL_RESEARCH",
            output_report="REPORTS/fictional-url.json",
            input_type=["file"],
            input_value=["docs/fictional.txt"],
        ),
    )
    assert mismatched.status_code == 400
    assert mismatched.json()["detail"] == "INPUTS type must be url for URL_RESEARCH"
    assert not (root / "TASKS" / "TASK-FICTIONAL-URL.md").exists()

    created = client.post(
        "/tasks/create",
        data=_data(
            "TASK-FICTIONAL-ROA",
            "READ_ONLY_ANALYSIS",
            analysis_kind="REPO_SUMMARY",
            output_report="REPORTS/fictional-summary.json",
            input_type=["repo"],
            input_value=["."],
        ),
    )
    assert created.status_code == 200
    assert created.json()["status"] == "created"
    assert created.json()["task_id"] == "TASK-FICTIONAL-ROA"
    task_file = root / "TASKS" / "TASK-FICTIONAL-ROA.md"
    assert task_file.read_text(encoding="utf-8") == REPO_CONTRACT
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == control_before
    loaded = _load_contract(root / "TASKS", "TASK-FICTIONAL-ROA")
    assert loaded["status"] == "ready"
    assert loaded["task_type"] == "READ_ONLY_ANALYSIS"
    assert loaded["directives"]["ANALYSIS_KIND"] == "REPO_SUMMARY"
    assert loaded["directives"]["OUTPUT_REPORT"] == "REPORTS/fictional-summary.json"
    assert loaded["directives"]["INPUTS"] == [{"type": "repo", "value": "."}]

    files = client.post(
        "/tasks/create",
        data=_data(
            "TASK-FICTIONAL-FILES",
            "READ_ONLY_ANALYSIS",
            analysis_kind="FILE_SET",
            output_report="REPORTS/fictional-files.json",
            input_type=["file", "file"],
            input_value=["docs/fictional.txt", "notes/fictional.md"],
            activate_now="true",
        ),
    )
    assert files.status_code == 200
    assert (root / "TASKS" / "TASK-FICTIONAL-FILES.md").read_text(encoding="utf-8") == FILE_CONTRACT
    assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: TASK-FICTIONAL-FILES\n"
    file_loaded = _load_contract(root / "TASKS", "TASK-FICTIONAL-FILES")
    assert file_loaded["status"] == "ready"
    assert file_loaded["directives"]["INPUTS"] == [
        {"type": "file", "value": "docs/fictional.txt"},
        {"type": "file", "value": "notes/fictional.md"},
    ]

    acceptance = client.post("/tasks/create", data=_data("TASK-FICTIONAL-ACC", "RUN_ACCEPTANCE"))
    assert acceptance.status_code == 200
    assert (root / "TASKS" / "TASK-FICTIONAL-ACC.md").read_text(encoding="utf-8") == "TASK_TYPE: RUN_ACCEPTANCE\n"

    unknown = client.post("/tasks/create", data=_data("TASK-FICTIONAL-BAD", "FICTIONAL_KIND"))
    assert unknown.status_code == 400
    assert unknown.json()["detail"] == "Invalid task_type: FICTIONAL_KIND"
    assert not (root / "TASKS" / "TASK-FICTIONAL-BAD.md").exists()


def _multipart(fields):
    boundary = "----elysia-task-create-analysis"
    chunks = []
    for key, value in fields:
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{value}\r\n"
        )
    chunks.append(f"--{boundary}--\r\n")
    body = "".join(chunks).encode("utf-8")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    return body, headers


def _live_post(port, fields):
    body, headers = _multipart(fields)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/tasks/create",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_http_creates_read_only_analysis(dashboard):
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
            _pairs(
                "TASK-FICTIONAL-LIVE",
                "READ_ONLY_ANALYSIS",
                analysis_kind="URL_RESEARCH",
                output_report="not-a-report",
                input_type=["url"],
                input_value=["https://example.invalid/fictional"],
                activate_now="true",
            ),
        )
        assert status == 400
        assert "OUTPUT_REPORT" in body["detail"]
        assert not (root / "TASKS" / "TASK-FICTIONAL-LIVE.md").exists()
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: NONE\n"

        created_status, created = _live_post(
            port,
            _pairs(
                "TASK-FICTIONAL-LIVE",
                "READ_ONLY_ANALYSIS",
                analysis_kind="URL_RESEARCH",
                output_report="REPORTS/fictional-url.json",
                input_type=["url"],
                input_value=["https://example.invalid/fictional"],
                activate_now="true",
            ),
        )
        assert created_status == 200
        assert created["status"] == "created"
        assert created["task_id"] == "TASK-FICTIONAL-LIVE"
        text = (root / "TASKS" / "TASK-FICTIONAL-LIVE.md").read_text(encoding="utf-8")
        assert "TASK_TYPE: READ_ONLY_ANALYSIS" in text
        assert "ANALYSIS_KIND: URL_RESEARCH" in text
        assert "value: https://example.invalid/fictional" in text
        assert "OUTPUT_REPORT: REPORTS/fictional-url.json" in text
        assert (root / "CONTROL.md").read_text(encoding="utf-8") == "CURRENT_TASK: TASK-FICTIONAL-LIVE\n"
        loaded = _load_contract(root / "TASKS", "TASK-FICTIONAL-LIVE")
        assert loaded["status"] == "ready"
        assert loaded["directives"]["INPUTS"] == [
            {"type": "url", "value": "https://example.invalid/fictional"}
        ]
    finally:
        server.should_exit = True
        thread.join(5)
