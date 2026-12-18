"""Offline contained telemetry boundary, using only in-process synthetic state."""
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from test_control_panel_restricted_runtime import _auth, _panel


PRIVATE = [
    "/api/autonomy", "/api/debug", "/api/memory/stats", "/api/modules/list",
    "/api/gaps/list", "/api/tasks/list",
    *("/api/introspection/" + name for name in
      ("comprehensive", "debug", "identity", "behavior", "health", "focus", "correlations", "patterns")),
]
UNAVAILABLE = [
    "/api/next-action", "/api/prompts/stats", "/api/income-status",
    "/api/wallet/accounts", "/api/learning/summary", "/api/learning/settings",
    "/api/learning/linked-accounts",
]


def test_stale_enabled_is_not_effective_and_private_status():
    panel = _panel(None, config={"contained_startup": True})
    panel.orchestrator._load_autonomy_config = lambda: {
        "enabled": True, "allowed_actions": ["synthetic"], "max_actions_per_hour": 6}
    panel.orchestrator._last_autonomy_result = {"action": "historical-synthetic"}
    panel.orchestrator.operational_stats = {"private": "synthetic-private"}
    panel.orchestrator._initialized = panel.orchestrator._running = True
    client = panel.app.test_client()
    response = client.get("/api/autonomy", headers=_auth(panel))
    body = response.get_json()
    assert response.status_code == 200
    assert body["enabled"] is False and body["configured_enabled"] is True
    assert body["allowed_actions"] == [] and body["max_actions_per_hour"] == 0
    assert body["available"] is False
    assert client.get("/api/autonomy").status_code == 401
    anonymous = client.get("/api/status")
    assert anonymous.status_code == 200 and anonymous.get_json()["detail_level"] == "minimal"
    assert "synthetic-private" not in anonymous.get_data(as_text=True)
    assert anonymous.get_json()["system"] == {"initialized": True, "running": True}
    full = client.get("/api/status", headers=_auth(panel))
    assert full.status_code == 200 and full.get_json()["system"]["operational_stats"]["private"] == "synthetic-private"
    assert full.get_json()["loop"]["running"] is False
    # Explicitly supplied empty headers must not fall back to public readiness.
    assert client.get("/api/status", headers={"X-Elysia-Identity": ""}).status_code == 401
    assert client.head("/api/tasks/list").status_code == 401


@pytest.mark.parametrize("path", PRIVATE + ["/api/status"])
@pytest.mark.parametrize("bind,peer,identity,expected", [
    ("127.0.0.1", "127.0.0.1", "missing", 401),
    ("127.0.0.1", "127.0.0.1", "wrong", 401),
    ("127.0.0.1", "192.0.2.3", "valid", 403),
    ("0.0.0.0", "127.0.0.1", "valid", 403),
])
def test_no_denied_telemetry_access(path, bind, peer, identity, expected):
    panel = _panel(None, host=bind, config={"contained_startup": True})
    headers = {} if identity == "missing" else _auth(panel)
    if identity == "wrong":
        headers["X-Elysia-Identity"] = "wrong"
    class Trap:
        config = {"contained_startup": True}
        _initialized = False
        _running = False
        def __getattr__(self, name):
            pytest.fail("unauthenticated telemetry touched " + name)
    panel.orchestrator = Trap()
    response = panel.app.test_client().get(path, headers=headers,
        environ_overrides={"REMOTE_ADDR": peer})
    if path == "/api/status" and identity == "missing":
        assert response.status_code == 200
        assert response.get_json()["detail_level"] == "minimal"
    else:
        assert response.status_code == expected


@pytest.mark.parametrize("path", UNAVAILABLE)
@pytest.mark.parametrize("authenticated", [False, True])
def test_unavailable_telemetry_does_not_touch_legacy_modules(path, authenticated):
    panel = _panel(None, config={"contained_startup": True})
    headers = _auth(panel) if authenticated else {}
    class Trap:
        config = {"contained_startup": True}
        def __getattr__(self, name):
            pytest.fail("unavailable legacy telemetry touched " + name)
    panel.orchestrator = Trap()
    response = panel.app.test_client().get(path, headers=headers)
    assert response.status_code == 403
    assert response.get_json()["error"] == "contained_unavailable"


def test_authorized_detail_and_public_ping():
    panel = _panel(None, config={"contained_startup": True})
    panel.orchestrator._last_introspection_result = {"synthetic": "private"}
    panel.orchestrator.tasks = SimpleNamespace(get_active_tasks=lambda: [{"name": "synthetic task"}])
    client = panel.app.test_client()
    auth = _auth(panel)
    assert client.get("/api/introspection/debug", headers=auth).get_json()["debug"]["synthetic"] == "private"
    assert client.get("/api/tasks/list", headers=auth).get_json()["tasks"][0]["name"] == "synthetic task"
    assert client.get("/api/ping").get_json()["ok"]
    assert client.get("/favicon.ico").status_code == 204


@pytest.mark.parametrize("contained", [False, True])
def test_socket_connection_policy(contained):
    panel = _panel(None, config={"contained_startup": contained})
    client = panel.socketio.test_client(panel.app)
    assert client.is_connected() is not contained
    if client.is_connected():
        assert client.get_received()[0]["name"] == "status_update"
        client.disconnect()


def test_noncontained_status_unchanged():
    panel = _panel(None, config={})
    panel.orchestrator._load_autonomy_config = lambda: {"enabled": True}
    body = panel.app.test_client().get("/api/autonomy").get_json()
    assert body["enabled"] is True


def test_rendered_telemetry_uses_existing_credentials_and_effective_status(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to exercise rendered telemetry JavaScript")
    panel = _panel(None, config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    assert 'src="https://cdn.socket.io' not in html
    assert 'src="https://cdn.jsdelivr.net' not in html
    assert re.search(r'<button[^>]*onclick="suggestNextAction\(\)"[^>]*disabled', html)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    assert "(!CONTAINED_DASHBOARD && typeof io" in script
    assert script.count("dashboardTelemetryFetch('/api/status'") == 2
    assert "fetch('/api/status'" not in script
    functions = []
    for name in ("restrictedHeaders", "restrictedReady", "dashboardTelemetryFetch", "containedLegacyUnavailable"):
        functions.append(re.search(r"        function " + name + r"\(.*?\n        \}", script, re.S).group())
    for name in ("refreshAutonomyStatus", "suggestNextAction", "refreshWalletAccounts", "refreshIncomeStatus",
                 "getLearningSummary", "refreshLearningSettings", "refreshLinkedAccounts"):
        functions.append(re.search(r"        window\." + name + r" = function\(.*?\n        \};", script, re.S).group())
    source = tmp_path / "telemetry.js"
    source.write_text("""
const assert = require('node:assert/strict');
const window = {};
let CONTAINED_DASHBOARD = true, RESTRICTED_IDENTITY='synthetic', RESTRICTED_TOKEN='synthetic';
const calls = [], elements = {};
const document = {getElementById(id) { return elements[id] ||= {style:{}}; }};
function addLog() {}
function fetch(url, options) {
    calls.push({url, options});
    return Promise.resolve({json: () => Promise.resolve({enabled: true, configured_enabled: true})});
}
""" + "\n".join(functions) + """
(async () => {
    const signal = {};
    await dashboardTelemetryFetch('/api/status', {signal,headers:{'Custom':'preserved'}});
    assert.equal(calls[0].options.headers['X-Elysia-Identity'], 'synthetic');
    assert.equal(calls[0].options.headers['X-Elysia-Token'], 'synthetic');
    assert.equal(calls[0].options.headers.Custom, 'preserved');
    assert.equal(calls[0].options.signal, signal);
    window.refreshAutonomyStatus();
    await new Promise(setImmediate);
    assert.equal(elements['autonomy-enabled'].checked, false);
    assert.equal(elements['autonomy-enabled'].disabled, true);
    assert.match(elements['autonomy-status'].textContent, /configured enabled, blocked/);
    for (const name of ['suggestNextAction','refreshWalletAccounts','refreshIncomeStatus',
        'getLearningSummary','refreshLearningSettings','refreshLinkedAccounts']) window[name]();
    assert.equal(calls.length, 2);
    RESTRICTED_TOKEN = '';
    await assert.rejects(dashboardTelemetryFetch('/api/status'));
    assert.equal(calls.length, 2);
    CONTAINED_DASHBOARD = false;
    await dashboardTelemetryFetch('/api/status', {headers:{Accept:'application/json'}});
    assert.equal(calls[2].options.headers['X-Elysia-Token'], undefined);
})().catch(err => { console.error(err); process.exitCode = 1; });
""", encoding="utf-8")
    subprocess.run([node, str(source)], check=True)
