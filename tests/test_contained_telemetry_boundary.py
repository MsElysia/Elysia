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
    assert script.count("dashboardTelemetryFetch('/api/status'") == 3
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


# The full rendered script runs against controlled time/fetch, not a copied poll.
_STATUS_POLL_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm');
const {script, status, scenario, identity, token} = JSON.parse(fs.readFileSync(0, 'utf8'));
const elements = {}, listeners = {}, requests = [], timers = new Map();
let now = 0, nextId = 0;
function element(id) {
    return elements[id] ||= {
        textContent: '-', className: '', style: {}, addEventListener() {},
        appendChild() {}, removeChild() {}, classList: {add(){}, remove(){}, toggle(){}}
    };
}
element('status-text').textContent = 'Initializing...';
element('status-indicator').className = 'status-indicator';
const document = {
    getElementById: element, body: {setAttribute() {}}, querySelectorAll: () => [],
    addEventListener(name, fn) { listeners[name] = fn; },
    createElement: () => element('synthetic-log')
};
function schedule(fn, delay, interval = false) {
    const id = ++nextId;
    timers.set(id, {fn, at: now + delay, interval: interval ? delay : 0});
    return id;
}
function clear(id) { timers.delete(id); }
const flush = () => new Promise(setImmediate);
async function advance(ms) {
    const end = now + ms;
    for (;;) {
        const due = [...timers].filter(([, t]) => t.at <= end).sort((a,b) => a[1].at-b[1].at || a[0]-b[0])[0];
        if (!due) break;
        const [id, t] = due;
        now = Math.max(now, t.at);
        if (t.interval) t.at += t.interval;
        else timers.delete(id);
        t.fn();
        await flush();
    }
    now = end;
    await flush();
}
function deferred() {
    let resolve, reject;
    const promise = new Promise((a,b) => {resolve=a; reject=b;});
    return {promise, resolve, reject};
}
function fetch(url, options) {
    assert.ok(url.startsWith('/'), 'same origin only');
    if (url !== '/api/status') return Promise.resolve({ok: true, json: async () => ({configured:false})});
    assert.equal(options.method, 'GET');
    assert.equal(options.headers['X-Elysia-Identity'], identity);
    assert.equal(options.headers['X-Elysia-Token'], token);
    assert.ok(options.signal);
    if (scenario === 'startup-timeout') assert.equal(options.cache, 'no-store');
    const response = deferred(), body = deferred();
    requests.push({response, body, signal: options.signal, bodyReads:0});
    // Intentionally permit late settlements after abort to test ownership.
    return response.promise;
}
function payload(uptime, running=true, paused=false) {
    const value = JSON.parse(JSON.stringify(status));
    Object.assign(value.system, {running, initialized:running, uptime});
    Object.assign(value.loop, {running, paused, queue_size:uptime});
    return value;
}
function headers(i, code=200) {
    requests[i].response.resolve({ok:code===200, status:code, statusText:'synthetic', json:()=>{ requests[i].bodyReads++; return requests[i].body.promise; }});
}
async function success(i, value) { headers(i); requests[i].body.resolve(value); await flush(); }
async function reject(i) { requests[i].response.reject(new Error('synthetic transport failure')); await flush(); }
function neutral() {
    assert.equal(element('status-indicator').className, 'status-indicator');
    assert.match(element('status-text').textContent, /unavailable|stale|Waiting|Connecting/i);
}
function running(uptime) {
    assert.equal(element('status-indicator').className, 'status-indicator status-running');
    assert.equal(element('status-text').textContent, 'Running');
    assert.equal(element('uptime').textContent, uptime+'s');
}
const window = {location:{href:'http://localhost/'}};
const context = vm.createContext({
    window, document, fetch, AbortController, performance: {now:()=>now},
    localStorage:{getItem:()=>null}, console, setTimeout:(f,d)=>schedule(f,d),
    clearTimeout:clear, setInterval:(f,d)=>schedule(f,d,true), clearInterval:clear,
});
vm.runInContext(script, context);
vm.runInContext('let statusRenderCalls = 0; const originalUpdateDashboard = updateDashboard; ' +
    'updateDashboard = function(data) { statusRenderCalls++; return originalUpdateDashboard(data); };', context);
const renderCalls = () => vm.runInContext('statusRenderCalls', context);
window.refreshDocumentLibrary = () => {};
window.refreshConversations = () => {};
async function main() {
    if (scenario === 'delayed-dom') {
        await advance(2000);
        assert.equal(requests.length, 1);
        await success(0, payload(8));
        running(8);
        listeners.DOMContentLoaded();
        running(8);
        await advance(100);
        assert.equal(requests.length, 1);
        return;
    }
    if (scenario === 'missing-auth') {
        vm.runInContext("RESTRICTED_TOKEN = ''", context);
        listeners.DOMContentLoaded();
        await advance(100);
        neutral();
        assert.equal(requests.length, 0);
        vm.runInContext("RESTRICTED_TOKEN = " + JSON.stringify(token), context);
        await advance(2000);
        await success(0, payload(9));
        running(9);
        return;
    }
    listeners.DOMContentLoaded();
    if (scenario === 'startup') neutral();
    await advance(100);
    assert.equal(requests.length, 1);
    if (scenario === 'startup') {
        await advance(2000);
        neutral();
        assert.equal(requests.length, 1);
        await success(0, payload(7));
        running(7);
        return;
    }
    if (scenario.startsWith('reorder')) {
        await advance(2000);
        // BASE overlaps; HEAD instead expires the old request before rescheduling.
        if (requests.length === 1) {
            await advance(3000);
            neutral();
            assert.equal(requests[0].signal.aborted, true);
            await advance(2000);
        }
        assert.equal(requests.length, 2);
        if (scenario === 'reorder-failure') {
            await reject(1);
            await success(0, payload(11));
            neutral();
            assert.notEqual(element('uptime').textContent, '11s');
        } else {
            await success(1, payload(22));
            if (scenario === 'reorder-success') await success(0, payload(11));
            else await reject(0);
            running(22);
        }
        return;
    }
    if (scenario === 'startup-timeout') {
        await advance(5000);
        neutral();
        assert.equal(requests[0].signal.aborted, true);
        await advance(2000);
        await success(1, payload(30));
        running(30);
        return;
    }
    if (scenario === 'delayed-deadline') {
        headers(0);
        await flush();
        // Simulate a timer callback delayed by event-loop suspension: body
        // settles after the monotonic deadline before the timer is dispatched.
        now += 5001;
        requests[0].body.resolve(payload(99));
        await flush();
        neutral();
        assert.equal(requests[0].signal.aborted, true);
        assert.notEqual(element('uptime').textContent, '99s');
        await advance(2000);
        await success(1, payload(34));
        running(34);
        return;
    }
    if (scenario === 'body-timeout') {
        headers(0);
        await flush();
        await advance(5000);
        assert.equal(requests[0].signal.aborted, true, 'deadline covers body');
        neutral();
        await advance(2000);
        await success(1, payload(33));
        requests[0].body.resolve(payload(11));
        await flush();
        running(33);
        return;
    }
    if (scenario === 'actual-empty' || scenario === 'actual-optional') {
        await success(0, status);
        assert.equal(renderCalls(), 1);
        assert.equal(element('status-indicator').className, scenario === 'actual-empty' ?
            'status-indicator status-connected' : 'status-indicator status-initialized');
        assert.equal(element('uptime').textContent, '0s');
        assert.equal(element('queue-size').textContent, 0);
        assert.equal(element('loop-status').textContent, 'stopped');
        return;
    }
    if (scenario === 'fresh-late-body-rejection' || scenario === 'fresh-delayed-headers') {
        if (scenario === 'fresh-late-body-rejection') { headers(0); await flush(); }
        await advance(5000);
        neutral();
        assert.equal(requests[0].signal.aborted, true);
        assert.equal(renderCalls(), 0);
        await advance(2000);
        await success(1, payload(51));
        if (scenario === 'fresh-late-body-rejection') requests[0].body.reject(new Error('late body'));
        else headers(0);
        await flush();
        assert.equal(requests[0].bodyReads, scenario === 'fresh-late-body-rejection' ? 1 : 0);
        assert.equal(renderCalls(), 1);
        running(51);
        return;
    }
    await success(0, payload(10));
    running(10);
    await advance(2000);
    assert.equal(requests.length, 2);
    if (scenario.startsWith('fresh-invalid-')) {
        const value = payload(99);
        switch (scenario.slice('fresh-invalid-'.length)) {
        case 'missing-uptime': delete value.system.uptime; break;
        case 'missing-queue': delete value.loop.queue_size; break;
        case 'sparse-missing-both':
            delete value.system.uptime; delete value.loop.queue_size;
            value.memory = {}; value.security = {}; break;
        case 'loop-error': value.loop.error = 'synthetic loop fault'; break;
        case 'string-success': value.success = 'false'; break;
        case 'uptime-null': value.system.uptime = null; break;
        case 'uptime-string': value.system.uptime = '99'; break;
        case 'uptime-negative': value.system.uptime = -1; break;
        case 'uptime-nan': value.system.uptime = NaN; break;
        case 'queue-null': value.loop.queue_size = null; break;
        case 'queue-string': value.loop.queue_size = '99'; break;
        case 'queue-boolean': value.loop.queue_size = true; break;
        case 'queue-negative': value.loop.queue_size = -1; break;
        case 'queue-fraction': value.loop.queue_size = 1.5; break;
        case 'queue-infinity': value.loop.queue_size = Infinity; break;
        case 'top-error': value.error = 'synthetic error'; break;
        case 'system-error': value.system.error = ''; break;
        case 'loop-error-null': value.loop.error = null; break;
        case 'top-timeout': value.timeout = true; break;
        case 'loop-timeout': value.loop.timeout = true; break;
        case 'loop-timeout-string': value.loop.timeout = 'false'; break;
        case 'system-timeout-null': value.system.timeout = null; break;
        case 'ok-string': value.ok = 'true'; break;
        case 'ok-null': value.ok = null; break;
        case 'success-number': value.success = 1; break;
        case 'contradictory-flags': value.ok = true; value.success = false; break;
        case 'system-failed-flag': value.system.success = false; break;
        case 'loop-malformed-flag': value.loop.ok = 'true'; break;
        default: throw new Error(scenario);
        }
        await success(1, value);
        neutral();
        assert.equal(renderCalls(), 1, 'invalid response must never reach renderer');
        assert.equal(element('status-text').textContent, 'Status unavailable — metrics unknown');
        for (const id of ['uptime','active-tasks','loop-status','queue-size','total-memories',
                          'vector-enabled','violations','pending-reviews','policy-loaded'])
            assert.equal(element(id).textContent, '-', id);
        assert.equal(requests[1].signal.aborted, true);
        await advance(2000);
        const recovered = payload(0);
        recovered.system.uptime = 0.75;
        recovered.ok = true; recovered.success = true; recovered.timeout = false;
        recovered.system.timeout = false; recovered.loop.timeout = false;
        recovered.memory = {}; recovered.security = {};
        delete recovered.system.operational_stats; delete recovered.system.tasks;
        await success(2, recovered);
        running(0);
        assert.equal(element('queue-size').textContent, 0);
        assert.equal(renderCalls(), 2);
        await advance(2000);
        await success(3, payload(1, true, true));
        assert.equal(element('status-text').textContent, 'Paused');
        await advance(2000);
        await success(4, payload(0, false, false));
        assert.equal(element('loop-status').textContent, 'stopped');
        assert.equal(element('uptime').textContent, '0s');
        assert.equal(renderCalls(), 4);
        return;
    }
    if (scenario === 'periodic-error') await reject(1);
    else if (scenario === 'auth-error') { headers(1, 401); await flush(); }
    else if (scenario === 'malformed-json') { headers(1); requests[1].body.reject(new SyntaxError('bad JSON')); await flush(); }
    else if (scenario === 'invalid-object') await success(1, {});
    else if (scenario === 'invalid-array') await success(1, []);
    else if (scenario === 'invalid-null') await success(1, null);
    else if (scenario === 'invalid-nested') {
        const value = payload(99);
        value.loop.running = 'false';
        await success(1, value);
    } else if (scenario === 'invalid-metric') {
        const value = payload(99);
        value.memory.total_entries = 'unknown';
        await success(1, value);
    } else if (scenario === 'nonfinite-metric') {
        const value = payload(99);
        value.system.uptime = Infinity;
        await success(1, value);
    } else if (scenario === 'error-envelope') {
        const value = payload(99);
        value.success = false;
        await success(1, value);
    } else if (scenario === 'server-timeout') {
        const value = payload(99);
        value.system.timeout = true;
        await success(1, value);
    }
    else if (scenario === 'server-error') {
        const value = payload(99);
        value.system.error = 'synthetic server fault';
        await success(1, value);
    } else if (scenario === 'minimal') await success(1, {ok:true, detail_level:'minimal', system:{initialized:true,running:true}});
    else if (scenario === 'repeated-timeouts') {
        vm.runInContext('startUpdates(); startUpdates();', context);
        for (let i=1;i<=4;i++) {
            await advance(5000);
            assert.equal(requests[i].signal.aborted, true);
            neutral();
            await advance(2000);
            assert.equal(requests.length, i+2);
        }
        await success(5, payload(45));
        running(45);
        for (let i=1;i<=4;i++) await success(i, payload(88));
        running(45);
        // One perpetual document refresh plus one status scheduling timer at rest.
        assert.equal(timers.size, 2);
        return;
    } else throw new Error(scenario);
    neutral();
    assert.ok(['-', '10s'].includes(element('uptime').textContent));
    assert.notEqual(element('uptime').textContent, '99s');
    assert.equal(element('loop-status').textContent, '-');
    await advance(2000);
    await success(2, payload(40, true, true));
    assert.equal(element('status-text').textContent, 'Paused');
    assert.equal(element('status-indicator').className, 'status-indicator status-paused');
    await advance(2000);
    await success(3, payload(41, false));
    assert.equal(element('loop-status').textContent, 'stopped');
    await advance(2000);
    await success(4, payload(42));
    running(42);
}
main().catch(err => { console.error(err, 'requests:', requests.length, 'time:',now,
    'status:',element('status-text').textContent, 'indicator:',element('status-indicator').className,
    'uptime:',element('uptime').textContent); process.exitCode=1; });
"""


@pytest.mark.parametrize("scenario", [
    "startup", "reorder-failure", "reorder-success", "reorder-rejection",
    "body-timeout", "periodic-error", "auth-error", "malformed-json",
    "invalid-object", "invalid-array", "server-error", "minimal", "repeated-timeouts",
    "startup-timeout", "delayed-deadline", "delayed-dom", "missing-auth",
    "invalid-null", "invalid-nested", "error-envelope", "server-timeout",
    "invalid-metric", "nonfinite-metric",
    "fresh-invalid-missing-uptime", "fresh-invalid-missing-queue",
    "fresh-invalid-sparse-missing-both", "fresh-invalid-loop-error",
    "fresh-invalid-string-success", "fresh-late-body-rejection", "fresh-delayed-headers",
    "fresh-invalid-uptime-null", "fresh-invalid-uptime-string", "fresh-invalid-uptime-negative",
    "fresh-invalid-uptime-nan", "fresh-invalid-queue-null", "fresh-invalid-queue-string",
    "fresh-invalid-queue-boolean", "fresh-invalid-queue-negative", "fresh-invalid-queue-fraction",
    "fresh-invalid-queue-infinity", "fresh-invalid-top-error", "fresh-invalid-system-error",
    "fresh-invalid-loop-error-null", "fresh-invalid-top-timeout", "fresh-invalid-loop-timeout",
    "fresh-invalid-loop-timeout-string", "fresh-invalid-system-timeout-null",
    "fresh-invalid-ok-string", "fresh-invalid-ok-null", "fresh-invalid-success-number",
    "fresh-invalid-contradictory-flags", "fresh-invalid-system-failed-flag",
    "fresh-invalid-loop-malformed-flag", "actual-empty", "actual-optional",
])
def test_rendered_contained_status_poll_freshness(scenario):
    import json
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to exercise rendered status polling")
    panel = _panel(SimpleNamespace() if scenario == "actual-optional" else None,
                   config={"contained_startup": True})
    client = panel.app.test_client()
    auth = _auth(panel)
    html = client.get("/", headers=auth).get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    response = client.get("/api/status", headers=auth)
    assert response.status_code == 200
    status = response.get_json()
    assert "uptime" in status["system"] and "queue_size" in status["loop"]
    if scenario == "actual-optional":
        assert status["memory"] == status["security"] == {}
    result = subprocess.run(
        [node, "-e", _STATUS_POLL_HARNESS], input=json.dumps({
            "script": script, "status": status, "scenario": scenario,
            "identity": auth["X-Elysia-Identity"], "token": auth["X-Elysia-Token"],
        }), capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr
