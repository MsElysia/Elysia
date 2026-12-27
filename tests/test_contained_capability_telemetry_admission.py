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


def test_rendered_dashboard_admission(tmp_path, monkeypatch):
    """Exercise the rendered status and capability handlers through inert transport."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for rendered dashboard JavaScript")
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-primary:1b")
    monkeypatch.setenv("ELYSIA_LOCAL_REVIEW_MODEL", "fixture-review:1b")
    monkeypatch.setattr(chat.LocalOllama, "installed_models",
                        lambda self: ["fixture-primary:1b", "fixture-review:1b"])

    def forbidden(*args, **kwargs):
        pytest.fail("telemetry must not generate or contact a model")

    monkeypatch.setattr(chat.LocalOllama, "generate", forbidden)
    monkeypatch.setattr(chat.LocalOllama, "_request", forbidden)
    panel = _panel(None, config={"contained_startup": True})
    client = panel.app.test_client()
    markup = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", markup, re.S).group(1)
    auth = _auth(panel)
    # Send only a synthetic token to the subprocess, never the session token.
    assert auth["X-Elysia-Token"] in script
    script = script.replace(auth["X-Elysia-Token"], "fixture-token")

    def packet(response):
        return {"status": response.status_code, "body": response.get_json()}

    responses = {
        "ready": packet(client.get(STATUS, headers=auth)),
        "unauthorized": packet(client.get(STATUS, headers={**auth, "X-Elysia-Token": "wrong"})),
        "forbidden": packet(client.get(STATUS, headers=auth, environ_overrides={"REMOTE_ADDR": "192.0.2.5"})),
        "minimal": packet(client.get(STATUS)),
    }
    assert responses["ready"]["status"] == 200
    assert responses["ready"]["body"]["review_model"] == "fixture-review:1b"
    assert responses["unauthorized"]["status"] == 401
    assert responses["forbidden"]["status"] == 403
    assert responses["minimal"]["body"]["detail_level"] == "minimal"
    path = tmp_path / "dashboard.js"
    path.write_text(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm');
const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
const statusPath = '/api/local-model/status', capsPath = '/api/local-model/capabilities';
const identity = 'dashboard-operator', token = 'fixture-token';
const elements = {}, calls = [], helperCalls = [], packets = [];
const window = {location: {href: 'http://localhost/'}};
for (const id of ['home-model-status', 'refresh-local-model-status', 'local-coordination',
    'local-coordination-detail', 'local-coordination-mode', 'capabilities-panel',
    'capabilities-summary', 'capabilities-next', 'capabilities-status'])
    elements[id] = {textContent: '', value: '', style: {}};
const document = {
    body: {setAttribute() {}},
    getElementById(id) { return elements[id] || null; },
    querySelectorAll: () => [],
    addEventListener() {}
};
const context = vm.createContext({
    window, document, localStorage: {getItem: () => null},
    setTimeout() {}, setInterval() {}, console: {log() {}, error() {}},
    fetch(url, opts = {}) {
        // Record every raw transport attempt, including unexpected fallbacks.
        calls.push({url, opts});
        const response = packets.shift();
        if (!response || response.transportError) return Promise.reject(new Error('synthetic transport failure'));
        return Promise.resolve({status: response.status, ok: response.status >= 200 && response.status < 300,
            json: async () => {
                if (response.invalidJson) throw new SyntaxError('synthetic invalid JSON');
                return response.body;
            }});
    }
});
vm.runInContext(fixture.script, context);
assert.equal(calls.length, 0, 'loading the script must not dispatch telemetry');
assert.equal(context.CONTAINED_DASHBOARD, true);
assert.equal(context.RESTRICTED_IDENTITY, identity);
assert.equal(context.RESTRICTED_TOKEN, token);
// Observe actual helper routing without replacing its real auth/options logic.
// Even a raw fetch with correct headers must fail the helper-path assertion.
const actualTelemetryFetch = context.dashboardTelemetryFetch;
assert.equal(typeof actualTelemetryFetch, 'function');
context.dashboardTelemetryFetch = function(url, opts) {
    helperCalls.push(url);
    return actualTelemetryFetch(url, opts);
};
const status = document.getElementById('home-model-status');
const button = document.getElementById('refresh-local-model-status');
const review = document.getElementById('local-coordination');
const summary = document.getElementById('capabilities-summary');
const next = document.getElementById('capabilities-next');
const capStatus = document.getElementById('capabilities-status');
const tick = () => new Promise(setImmediate);

function assertRequest(path, start) {
    assert.deepEqual(helperCalls.slice(start.helpers), [path], 'must use the telemetry helper exactly once');
    assert.equal(calls.length, start.calls + 1, 'no extra, missing or fallback transport');
    const call = calls[start.calls];
    assert.equal(call.url, path);
    assert.equal(call.opts.headers['X-Elysia-Identity'], identity);
    assert.equal(call.opts.headers['X-Elysia-Token'], token);
    if (path === statusPath) {
        assert.equal(call.opts.method, 'GET');
        assert.equal(call.opts.cache, 'no-store');
    } else {
        // Fetch defaults to GET for the established capability read.
        assert.equal(call.opts.method || 'GET', 'GET');
    }
    assert.equal(packets.length, 0, 'exactly one supplied response consumed');
}
function counts() { return {calls: calls.length, helpers: helperCalls.length}; }
function assertSettled() {
    assert.equal(window._localModelStatusPending, false);
    assert.equal(button.disabled, false);
}
async function checkStatus(response, expected, available) {
    const start = counts();
    packets.push(response);
    await window.refreshLocalModelStatus();
    await tick();
    assertRequest(statusPath, start);
    assert.match(status.textContent, expected);
    assert.equal(window._localReviewAvailable, available);
    assert.equal(review.hidden, !available);
    assertSettled();
}
const capability = {status: 200, body: {ok: true, capabilities: [], policy_note: 'read only',
    local_model: {model: 'fixture-primary:1b', installed: true},
    safe_next_actions: [{action: 'Synthetic next step'}]}};
async function checkCapabilities() {
    const start = counts();
    packets.push(capability);
    window.refreshCapabilities();
    await tick();
    assertRequest(capsPath, start);
    assert.equal(capStatus.textContent, 'read only');
    assert.match(summary.textContent, /fixture-primary:1b/);
    assert.match(next.textContent, /Synthetic next step/);
}

(async () => {
    const ready = fixture.responses.ready;
    const readyStatus = /Local model ready at last check.*no cloud fallback/;
    await checkStatus(ready, readyStatus, true);
    await checkCapabilities();
    // Each failure must clear the previously ready status and review state.
    // Real denied/public-minimal Flask envelopes plus malformed/error transport.
    for (const [response, expected] of [
        [fixture.responses.unauthorized, /operator authentication denied/],
        [fixture.responses.forbidden, /operator authentication denied/],
        [fixture.responses.minimal, /response is invalid/],
        [{status: 200, body: {...ready.body, cloud_fallback: true}}, /response is invalid/],
        [{status: 200, invalidJson: true}, /response is invalid/],
        [{status: 500, body: {}}, /status check failed/],
        [{transportError: true}, /connection unavailable/],
    ]) {
        await checkStatus(response, expected, false);
        await checkStatus(ready, readyStatus, true);
    }
    // Both credentials are required, independently; stale capabilities must
    // clear even after a previously successful explicit capability read.
    for (const missing of ['RESTRICTED_IDENTITY', 'RESTRICTED_TOKEN']) {
        await checkCapabilities();
        const original = context[missing];
        context[missing] = '';
        const start = counts();
        await window.refreshLocalModelStatus();
        await tick();
        assert.equal(calls.length, start.calls, 'missing credential must not dispatch');
        assert.equal(helperCalls.length, start.helpers, 'status must stop before the helper');
        assert.match(status.textContent, /operator authentication required/);
        assert.equal(window._localReviewAvailable, false);
        assert.equal(review.hidden, true);
        assertSettled();
        // Retain independent helper denial and the existing capability UI clears.
        await assert.rejects(context.dashboardTelemetryFetch(statusPath), /authentication required/);
        window.refreshCapabilities();
        await tick();
        assert.deepEqual(helperCalls.slice(start.helpers), [statusPath, capsPath]);
        assert.equal(calls.length, start.calls, 'helper/capability must not fall back to raw fetch');
        assert.equal(summary.textContent, '');
        assert.equal(next.textContent, '');
        assert.equal(capStatus.textContent, '');
        context[missing] = original;
        await checkStatus(ready, readyStatus, true);
    }
    assert.equal(packets.length, 0);
})().catch(err => {console.error(err); process.exitCode = 1;});
""", encoding="utf-8")
    result = subprocess.run([node, str(path)], input=json.dumps({"script": script, "responses": responses}),
                            text=True, encoding="utf-8", capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr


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
