"""Contained capability/status admission without any real model or listener."""
import importlib.util
import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import capability_awareness as caps
from project_guardian import local_memory_chat as chat

CAPS = "/api/local-model/capabilities"
STATUS = "/api/local-model/status"


def test_anonymous_metadata_and_readiness(tmp_path, monkeypatch):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "synthetic:1b")
    calls = []
    def catalog(self):
        calls.append("catalog")
        return ["synthetic:1b"]
    monkeypatch.setattr(chat.LocalOllama, "installed_models", catalog)
    client = panel.app.test_client()
    result = client.get(CAPS)
    assert result.status_code == 401
    assert not calls
    status = client.get(STATUS)
    assert status.status_code == 200
    assert status.get_json() == {"ok": True, "contained": True, "detail_level": "minimal"}
    assert not calls
    assert client.get("/api/ping").get_json()["ok"] is True


@pytest.mark.parametrize("path", [CAPS, STATUS])
@pytest.mark.parametrize("host,peer,credential,code", [
    ("127.0.0.1", "127.0.0.1", "missing", None),
    ("127.0.0.1", "127.0.0.1", "wrong", 401),
    ("127.0.0.1", "127.0.0.1", "identity", 401),
    ("127.0.0.1", "127.0.0.1", "empty", 401),
    ("127.0.0.1", "192.0.2.5", "valid", 403),
    ("0.0.0.0", "127.0.0.1", "valid", 403),
])
def test_denial_or_minimal_before_probe_or_adapter(monkeypatch, path, host, peer, credential, code):
    panel = _panel(None, host=host, config={"contained_startup": True})
    def forbidden(*args, **kwargs):
        pytest.fail("metadata request touched a model, adapter or capability evidence")
    monkeypatch.setattr(panel, "_restricted_adapter", forbidden)
    monkeypatch.setattr(chat, "configured_local_model_name", forbidden)
    monkeypatch.setattr(chat.LocalOllama, "installed_models", forbidden)
    monkeypatch.setattr(caps, "discover_capabilities", forbidden)
    headers = {} if credential == "missing" else _auth(panel)
    if credential == "wrong":
        headers["X-Elysia-Token"] = "wrong"
    if credential == "identity":
        headers["X-Elysia-Identity"] = "wrong"
    if credential == "empty":
        headers = {"X-Elysia-Identity": ""}
    headers["X-Forwarded-For"] = "127.0.0.1"
    response = panel.app.test_client().get(path, headers=headers, environ_overrides={"REMOTE_ADDR": peer})
    if code is None:
        code = 401 if path == CAPS else 200
    assert response.status_code == code
    body = response.get_json()
    assert not {"execution_evidence", "process_id", "local_model", "capabilities", "model", "endpoint"} & body.keys()
    assert "no-store" in response.headers["Cache-Control"]


def test_authorized_inspection_preserves_evidence_and_request_scopes(tmp_path, monkeypatch):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "synthetic:1b")
    monkeypatch.setattr(chat.LocalOllama, "installed_models", lambda self: ["synthetic:1b"])
    store = caps.ExecutionEvidenceStore()
    monkeypatch.setattr(caps, "_EVIDENCE_STORE", store)
    store.record_success("memory.retrieve", verification_method="synthetic")
    before = store.public_records()
    client = panel.app.test_client()
    headers = _auth(panel)
    result = client.get(CAPS, headers=headers)
    assert result.status_code == 200
    body = result.get_json()
    assert body["ok"] and body["read_only"] and not body["activates_tools"]
    assert body["execution_evidence"] == before
    rows = {cap["id"]: cap for cap in body["capabilities"]}
    assert rows["memory.retrieve"]["authorized"] is True
    assert rows["tools.calculator.labor"]["authorized"] is False
    assert rows["tools.calculator.labor"]["permission_mode"] == "per_request"
    assert rows["tools.local.documents.search"]["authorized"] is False
    status = client.get(STATUS, headers=headers)
    assert status.status_code == 200
    assert status.get_json()["configured"] and status.get_json()["available"]
    assert status.get_json()["model"] == "synthetic:1b"
    assert "no-store" in status.headers["Cache-Control"] and "no-store" in result.headers["Cache-Control"]
    assert store.public_records() == before
    assert client.get(CAPS).status_code == 401
    assert client.head(CAPS).status_code == 401


def test_noncontained_loopback_legacy_status(monkeypatch):
    panel = _panel(None, config={})
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "synthetic:1b")
    monkeypatch.setattr(chat.LocalOllama, "installed_models", lambda self: ["synthetic:1b"])
    client = panel.app.test_client()
    assert client.get(STATUS).get_json()["available"]
    assert client.get(CAPS).get_json()["ok"]


def test_rendered_dashboard_admission(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for rendered dashboard JavaScript")
    panel = _panel(None, config={"contained_startup": True})
    markup = panel.app.test_client().get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", markup, re.S).group(1)
    assert "dashboardTelemetryFetch('/api/local-model/status')" in script
    assert "fetch('/api/local-model/status')" not in script
    fn = []
    for name in ("restrictedHeaders", "restrictedReady", "dashboardTelemetryFetch"):
        fn.append(re.search(r"        function " + name + r"\(.*?\n        \}", script, re.S).group())
    fn.append(re.search(r"        window\.refreshCapabilities = function\(.*?\n        \};", script, re.S).group())
    path = tmp_path / "dashboard.js"
    path.write_text("""
const assert = require('node:assert/strict');
let CONTAINED_DASHBOARD = true, RESTRICTED_IDENTITY = 'fixture-principal', RESTRICTED_TOKEN = 'fixture-token';
const elements = {};
const document = {getElementById(id) {return elements[id] ||= {};}};
const calls = [], window = {};
function fetch(url, opts) {
    calls.push({url, opts});
    return Promise.resolve({status:200, json: () => Promise.resolve({ok:true, capabilities:[], policy_note:'read only'})});
}
""" + "\n".join(fn) + """
(async () => {
    await dashboardTelemetryFetch('/api/local-model/status');
    window.refreshCapabilities();
    await new Promise(setImmediate);
    assert.equal(calls.length, 2);
    for (const call of calls) {
        assert.equal(call.opts.headers['X-Elysia-Identity'], 'fixture-principal');
        assert.equal(call.opts.headers['X-Elysia-Token'], 'fixture-token');
    }
    assert.equal(calls[1].url, '/api/local-model/capabilities');
    assert.equal(elements['capabilities-status'].textContent, 'read only');
    RESTRICTED_TOKEN = '';
    await assert.rejects(dashboardTelemetryFetch('/api/local-model/status'));
    window.refreshCapabilities();
    await new Promise(setImmediate);
    assert.equal(calls.length,2);
    assert.equal(elements['capabilities-summary'].textContent,'');
    assert.equal(elements['capabilities-next'].textContent,'');
})().catch(err => {console.error(err); process.exitCode=1;});
""", encoding="utf-8")
    subprocess.run([node, str(path)], check=True)


@pytest.mark.parametrize("filename,helper,endpoint", [
    ("accept_capability_awareness_windows.py", "http_json", CAPS),
    ("accept_execution_evidence_windows.py", "http_json", CAPS),
    ("accept_conversation_continuity_windows.py", "_http", STATUS),
    ("accept_operator_task_control_windows.py", "_http", STATUS),
    ("accept_dashboard_plan_progress_windows.py", "http", STATUS),
    ("accept_memory_write_verification_windows.py", "http_json", CAPS),
    ("accept_windows_release_candidate_e2e.py", "http", CAPS),
    ("accept_windows_release_candidate_e2e.py", "http", STATUS),
])
def test_acceptance_http_helpers_use_session_identity(monkeypatch, filename, helper, endpoint):
    import urllib.request
    import urllib.error
    from urllib.parse import urlsplit

    panel = _panel(None, config={"contained_startup": True})
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "synthetic:1b")
    monkeypatch.setattr(chat.LocalOllama, "installed_models", lambda self: ["synthetic:1b"])
    spec = importlib.util.spec_from_file_location("accept_fixture", Path(__file__).parents[1] / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.TOKEN = panel._dashboard_operator_token()
    calls = []
    class Reply(io.BytesIO):
        status = 200
    def urlopen(req, timeout=None):
        url = urlsplit(req.full_url)
        assert url.hostname == "127.0.0.1"
        headers = dict(req.header_items())
        calls.append((url.path, {k.lower(): v for k, v in headers.items()}))
        resp = panel.app.test_client().open(url.path, method=req.method, headers=headers, data=req.data)
        if resp.status_code != 200:
            raise urllib.error.HTTPError(req.full_url, resp.status_code, "fixture", {}, io.BytesIO(resp.data))
        return Reply(resp.data)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    opts = {}
    if filename == "accept_memory_write_verification_windows.py":
        opts["headers"] = _auth(panel)
    elif filename == "accept_windows_release_candidate_e2e.py":
        opts["headers"] = module.restricted()
    code, body = getattr(module, helper)("GET", endpoint, **opts)
    assert code == 200 and body["ok"]
    assert calls[0][1]["x-elysia-identity"] == "dashboard-operator"
    assert calls[0][1]["x-elysia-token"] == module.TOKEN
    # Public readiness must not receive credentials from these helpers.
    code, body = getattr(module, helper)("GET", "/api/ping")
    assert code == 200 and body["ok"]
    assert "x-elysia-token" not in calls[1][1]


@pytest.mark.parametrize("filename", [
    "accept_capability_awareness_windows.py",
    "accept_execution_evidence_windows.py",
    "accept_memory_write_verification_windows.py",
    "accept_local_intel_windows.py",
])
def test_launcher_readiness_is_public_connectivity_only(monkeypatch, filename):
    from types import SimpleNamespace
    spec = importlib.util.spec_from_file_location("accept_ready_fixture", Path(__file__).parents[1] / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    def http(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return 200, {"ok": True}
    monkeypatch.setattr(module, "http_json", http)
    module.wait_ready(SimpleNamespace(poll=lambda: None), seconds=1)
    assert len(calls) == 1
    assert calls[0][0:2] == ("GET", "/api/ping")
    assert "headers" not in calls[0][2]
