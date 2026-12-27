"""Offline contained telemetry boundary, using only in-process synthetic state."""
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from test_control_panel_restricted_runtime import _auth, _panel, _rendered_navigation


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
    assert "(!HTTP_ONLY_DASHBOARD && typeof io" in script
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
const {script, status, scenario, identity, token, expectedLifecycle, recovery, snapshots, expectedCounts, securityNavigation} = JSON.parse(fs.readFileSync(0, 'utf8'));
const elements = {}, listeners = {}, requests = [], timers = new Map();
const fetchCalls = [];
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
    fetchCalls.push({url, method: options?.method || 'GET'});
    assert.ok(url.startsWith('/'), 'same origin only');
    if (url !== '/api/status') return Promise.resolve({ok: true, json: async () => ({configured:false})});
    assert.equal(options.method, 'GET');
    if (scenario === 'credentialed-legacy-poll') {
        assert.equal(options.headers['X-Elysia-Identity'], undefined);
        assert.equal(options.headers['X-Elysia-Token'], undefined);
    } else {
        assert.equal(options.headers['X-Elysia-Identity'], identity);
        assert.equal(options.headers['X-Elysia-Token'], token);
    }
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
    assert.equal(element('status-text').textContent, 'Running (reported)');
    assert.equal(element('uptime').textContent, uptime+'s');
}
const window = {location:{href:'http://localhost/'}};
const context = vm.createContext({
    window, document, fetch, AbortController, performance: {now:()=>now},
    localStorage:{getItem:()=>null}, console, setTimeout:(f,d)=>schedule(f,d),
    clearTimeout:clear, setInterval:(f,d)=>schedule(f,d,true), clearInterval:clear,
});
let socketCalls = 0;
if (scenario.startsWith('credentialed-')) {
    // Even if a Socket.IO global already exists, credentialed pages must not
    // instantiate it. No actual socket or network transport is available.
    context.io = () => { socketCalls++; return {on(){}, connected:false}; };
}
vm.runInContext(script, context);
vm.runInContext('let statusRenderCalls = 0; const originalUpdateDashboard = updateDashboard; ' +
    'updateDashboard = function(data) { statusRenderCalls++; return originalUpdateDashboard(data); };', context);
const renderCalls = () => vm.runInContext('statusRenderCalls', context);
window.refreshDocumentLibrary = () => {};
window.refreshConversations = () => {};
async function main() {
    if (scenario.startsWith('credentialed-')) {
        assert.equal(socketCalls, 0, 'credential-bearing page attempted Socket.IO');
        assert.equal(vm.runInContext('restrictedReady()', context), true);
        assert.equal(vm.runInContext('restrictedHeaders()["X-Elysia-Token"]', context) === token, true);
        listeners.DOMContentLoaded();
        await advance(100);
        assert.equal(requests.length, 1);
        await success(0, status);
        const expected = scenario === 'credentialed-contained-poll' ? 'Running (reported)' : 'Running';
        assert.equal(element('status-text').textContent, expected);
        assert.equal(element('queue-size').textContent, status.loop.queue_size);
        await advance(2000);
        assert.equal(requests.length, 2);
        await success(1, recovery);
        assert.equal(element('status-text').textContent, expected);
        assert.equal(element('queue-size').textContent, recovery.loop.queue_size);
        assert.equal(socketCalls, 0);
        return;
    }
    if (scenario === 'legacy-security') {
        context.legacySnapshot = status;
        vm.runInContext('updateDashboard(legacySnapshot)', context);
        for (const id of ['violations','pending-reviews','policy-loaded'])
            assert.equal(element(id).textContent, 'Unknown');
        assert.equal(element('security-summary-status').textContent, 'Legacy security summary unavailable — unverified');
        context.legacySnapshot = {...status, security:{recent_violations:9, pending_reviews:4, policy_loaded:false}};
        vm.runInContext('updateDashboard(legacySnapshot)', context);
        for (const id of ['violations','pending-reviews','policy-loaded'])
            assert.equal(element(id).textContent, 'Unknown');
        return;
    }
    if (scenario === 'legacy-count') {
        context.legacySnapshot = status;
        vm.runInContext('updateDashboard(legacySnapshot)', context);
        assert.equal(element('active-tasks').textContent, 19);
        return;
    }
    if (scenario === 'legacy-lifecycle') {
        context.legacySnapshot = status;
        vm.runInContext('updateDashboard(legacySnapshot)', context);
        assert.equal(element('status-indicator').className, 'status-indicator status-initialized');
        assert.equal(element('status-text').textContent, 'Initialized');
        assert.equal(element('loop-status').textContent, 'stopped');
        return;
    }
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
    if (scenario === 'security-sequence') {
        for (let i = 0; i < snapshots.length; i++) {
            if (i) await advance(2000);
            await success(i, snapshots[i]);
            assert.equal(element('status-text').textContent, 'Running (reported)');
            assert.equal(element('active-tasks').textContent, 4);
            for (const [j, id] of ['violations','pending-reviews','policy-loaded'].entries())
                assert.equal(element(id).textContent, expectedCounts[i][j], id);
            const available = expectedCounts[i].filter(value => value !== 'Unknown').length;
            assert.equal(element('security-summary-status').textContent,
                'Latest accepted authenticated status — ' + available + ' of 3 metrics reported');
        }
        return;
    }
    if (scenario.startsWith('security-poll-')) {
        // Seed navigation elements from the real rendered markup. Execute the
        // Activity button's actual handler while the existing poll owns data.
        const nav = securityNavigation.nav;
        const navElement = attrs => {
            const el = element(attrs.id), classes = new Set((attrs.class || '').split(' '));
            Object.assign(el, {attrs:{...attrs}, textContent:attrs.label || '',
                classList:{add:v=>classes.add(v), remove:v=>classes.delete(v), contains:v=>classes.has(v)},
                getAttribute(name){return this.attrs[name] ?? null;},
                setAttribute(name,value){this.attrs[name]=value;},
                removeAttribute(name){delete this.attrs[name];}});
            return el;
        };
        const buttons = nav.buttons.map(navElement), panels = nav.panels.map(navElement);
        element('advanced-navigation').contains = target => Boolean(target.attrs.advanced);
        document.querySelectorAll = selector => selector === '.tab' ? buttons :
            selector === '.tab-content' ? panels : [];
        context.showTab = window.showTab;
        function check(values, accepted) {
            for (const [j,id] of ['violations','pending-reviews','policy-loaded'].entries())
                assert.equal(element(id).textContent, values[j], id);
            const available = values.filter(value => value !== 'Unknown').length;
            assert.equal(element('security-summary-status').textContent, accepted ?
                'Latest accepted authenticated status — ' + available + ' of 3 metrics reported' :
                'Security status unavailable — metrics unknown');
        }
        await success(0, snapshots[0]);
        check(expectedCounts[0], true);
        window.showTab('dashboard');
        await flush();
        const calls = fetchCalls.length, timerCount = timers.size;
        vm.runInContext(securityNavigation.onclick, context);
        await flush();
        assert.deepEqual(panels.filter(p=>p.classList.contains('active')).map(p=>p.attrs.id), ['security']);
        assert.deepEqual(buttons.filter(b=>b.getAttribute('aria-current') === 'page').map(b=>b.attrs.id), ['security-tab']);
        assert.equal(fetchCalls.length, calls, 'Security navigation must not fetch');
        assert.equal(timers.size, timerCount, 'Security navigation must not start polling');
        check(expectedCounts[0], true);
        await advance(2000);
        assert.equal(requests.length, 2);
        const failure = scenario.slice('security-poll-'.length);
        if (failure === 'denied') { headers(1, 403); await flush(); }
        else if (failure === 'unauthorized') { headers(1, 401); await flush(); }
        else if (failure === 'minimal') await success(1, snapshots[1]);
        else if (failure === 'malformed') await success(1, {security: snapshots[0].security});
        else if (failure === 'json') { headers(1); requests[1].body.reject(new SyntaxError('bad JSON')); await flush(); }
        else if (failure === 'transport') await reject(1);
        else if (failure === 'server-error') await success(1, {...snapshots[0], error:'synthetic'});
        else if (failure === 'deadline') {
            headers(1); await flush(); now += 5001;
            requests[1].body.resolve(snapshots[0]); await flush();
        } else if (failure === 'late') { headers(1); await flush(); await advance(5000); }
        else throw new Error(failure);
        check(['Unknown','Unknown','Unknown'], false);
        assert.equal(requests[1].signal.aborted, true);
        await advance(2000);
        await success(2, snapshots[2]);
        check(expectedCounts[2], true);
        if (failure === 'late') {
            requests[1].body.resolve(snapshots[0]); await flush();
            check(expectedCounts[2], true);
        }
        assert.equal(requests.length, 3);
        assert.equal(renderCalls(), 2);
        return;
    }
    if (scenario === 'count-sequence') {
        for (let i = 0; i < snapshots.length; i++) {
            if (i) await advance(2000);
            await success(i, snapshots[i]);
            if (expectedCounts[i] === null) {
                neutral();
                assert.equal(element('active-tasks').textContent, '-');
            } else {
                assert.equal(element('status-text').textContent, 'Running (reported)');
                assert.equal(element('active-tasks').textContent, expectedCounts[i]);
            }
        }
        return;
    }
    if (scenario === 'count-timeout') {
        await success(0, snapshots[0]);
        assert.equal(element('active-tasks').textContent, expectedCounts[0]);
        await advance(2000);
        headers(1);
        await flush();
        await advance(5000);
        neutral();
        assert.equal(element('active-tasks').textContent, '-');
        await advance(2000);
        await success(2, snapshots[2]);
        assert.equal(element('active-tasks').textContent, expectedCounts[2]);
        requests[1].body.resolve(snapshots[1]);
        await flush();
        assert.equal(element('active-tasks').textContent, expectedCounts[2]);
        return;
    }
    if (scenario.startsWith('lifecycle-')) {
        await success(0, status);
        if (expectedLifecycle === null) {
            neutral();
            assert.equal(renderCalls(), 0);
            assert.equal(element('status-text').textContent, 'Status unavailable — metrics unknown');
            assert.equal(element('loop-status').textContent, '-');
        } else {
            assert.equal(renderCalls(), 1);
            assert.equal(element('status-indicator').className, 'status-indicator status-' + expectedLifecycle[0]);
            assert.equal(element('status-text').textContent, expectedLifecycle[1]);
            assert.equal(element('loop-status').textContent, expectedLifecycle[2]);
        }
        await advance(2000);
        await success(1, recovery);
        assert.equal(element('status-indicator').className, 'status-indicator status-running');
        assert.equal(element('status-text').textContent, 'Running (reported)');
        assert.equal(element('loop-status').textContent, 'running');
        return;
    }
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
        assert.equal(element('status-indicator').className, 'status-indicator status-stopped');
        assert.equal(element('status-text').textContent, scenario === 'actual-empty' ?
            'Stopped — not initialized (reported)' : 'Stopped — initialized (reported)');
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
                          'vector-enabled'])
            assert.equal(element(id).textContent, '-', id);
        for (const id of ['violations','pending-reviews','policy-loaded'])
            assert.equal(element(id).textContent, 'Unknown', id);
        assert.equal(element('security-summary-status').textContent, 'Security status unavailable — metrics unknown');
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
        assert.equal(element('status-text').textContent, 'Paused (reported)');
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
    assert.equal(element('status-text').textContent, 'Paused (reported)');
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
    panel.orchestrator._initialized = scenario == "actual-optional"
    panel.orchestrator._running = False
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



# Test actual authenticated route independently of the rendered poll. The
# expected flags below are observations of our synthetic host, never inferred
# from retained data, elapsed uptime or the presence of core components.
_LIFECYCLE_CASES = [
    # name, host flags (initialized, running), loop flags, memory, uptime,
    # expected header state (class, text, loop label); None = unavailable
    ("stopped-loaded", (True, False), (False, False), "loaded", True,
     ("stopped", "Stopped — initialized (reported)", "stopped")),
    ("uninitialized-present", (False, False), (False, False), "present", False,
     ("stopped", "Stopped — not initialized (reported)", "stopped")),
    ("stopped-unloaded", (True, False), (False, True), "unloaded", True,
     ("stopped", "Stopped — initialized (reported)", "stopped")),
    ("empty", (False, False), None, "absent", False,
     ("stopped", "Stopped — not initialized (reported)", "stopped")),
    ("core-idle", (True, True), (False, False), "loaded", True,
     ("initialized", "System running — loop idle (reported)", "stopped")),
    ("core-idle-no-loop", (True, True), None, "absent", False,
     ("initialized", "System running — loop idle (reported)", "stopped")),
    ("core-idle-stale-pause", (True, True), (False, True), "present", True,
     ("initialized", "System running — loop idle (reported)", "stopped")),
    ("running", (True, True), (True, False), "unloaded", False,
     ("running", "Running (reported)", "running")),
    ("paused", (True, True), (True, True), "loaded", True,
     ("paused", "Paused (reported)", "paused")),
    ("contradict-host", (False, True), (False, False), "loaded", True, None),
    ("contradict-loop", (True, False), (True, False), "loaded", True, None),
    ("missing-host", (True, None), (False, False), "loaded", True, None),
    ("invalid-host", (True, "false"), (False, False), "loaded", True, None),
    ("invalid-init", (1, False), (False, False), "present", False, None),
    ("host-read-error", (True, "raise"), (False, False), "loaded", True, None),
    ("missing-loop", (True, True), (None, False), "loaded", True, None),
    ("invalid-loop", (True, True), ("false", False), "loaded", True, None),
    ("invalid-paused", (True, True), (True, 1), "loaded", True, None),
    ("loop-read-error", (True, True), ("raise", False), "loaded", True, None),
    ("loop-object-read-error", (True, True), "raise", "loaded", True, None),
    ("loop-descriptor-read-error", (True, True), "raise", "loaded", True, None),
    ("falsey-loop-running", (True, True), (True, False), "absent", False,
     ("running", "Running (reported)", "running")),
]
_LIFECYCLE_IDS = [case[0] for case in _LIFECYCLE_CASES]


def _lifecycle_fixture(case):
    from datetime import datetime, timedelta
    name, host_flags, loop_flags, memory_mode, historical, expected = case
    reads = []

    class Memory:
        def get_memory_state(self, *, load_if_needed):
            assert load_if_needed is False
            reads.append(load_if_needed)
            return {"memory_loaded": memory_mode == "loaded",
                    "memory_count": 7 if memory_mode == "loaded" else None}

    class Host(SimpleNamespace):
        def __getattribute__(self, attr):
            if (attr == "_running" and name == "host-read-error"
                    or attr == "elysia_loop" and name == "loop-object-read-error"):
                raise RuntimeError("synthetic unavailable lifecycle source")
            return super().__getattribute__(attr)

    class DescriptorHost(Host):
        @property
        def elysia_loop(self):
            raise AttributeError("synthetic unreadable descriptor")

    class Loop(SimpleNamespace):
        def __bool__(self):
            return name != "falsey-loop-running"
        def __getattribute__(self, attr):
            if attr == "running" and name == "loop-read-error":
                raise RuntimeError("synthetic unavailable loop flag")
            return super().__getattribute__(attr)

    def forbidden(*args, **kwargs):
        pytest.fail("status read attempted lifecycle mutation")

    memory = None if memory_mode == "absent" else (
        SimpleNamespace() if memory_mode == "present" else Memory())
    panel = _panel(memory, config={"contained_startup": True})
    host_type = DescriptorHost if name == "loop-descriptor-read-error" else Host
    host = host_type(config={"contained_startup": True}, memory=memory,
                start=forbidden, stop=forbidden, pause=forbidden, resume=forbidden)
    for key, value in zip(("_initialized", "_running"), host_flags):
        if value is not None and value != "raise":
            setattr(host, key, value)
    if historical:
        host.start_time = datetime.now() - timedelta(seconds=120)
    if isinstance(loop_flags, tuple):
        loop = Loop(queue_size=4, start=forbidden, stop=forbidden,
                    pause=forbidden, resume=forbidden)
        for key, value in zip(("running", "paused"), loop_flags):
            if value is not None and value != "raise":
                setattr(loop, key, value)
        host.elysia_loop = loop
    panel.orchestrator = host
    return panel, reads


@pytest.mark.parametrize("case", _LIFECYCLE_CASES, ids=_LIFECYCLE_IDS)
def test_contained_lifecycle_projection(case):
    name, host_flags, loop_flags, memory_mode, historical, expected = case
    panel, reads = _lifecycle_fixture(case)
    client = panel.app.test_client()
    response = client.get("/api/status", headers=_auth(panel))
    assert response.status_code == 200
    body = response.get_json()
    observed = tuple(body["system"][key] for key in ("initialized", "running"))
    expected_flags = tuple(flag if type(flag) is bool else None for flag in host_flags)
    assert observed == expected_flags, body
    assert all(value is expected_value for value, expected_value in zip(observed, expected_flags)), body
    if name != "host-read-error":
        anonymous = client.get("/api/status").get_json()
        assert anonymous["detail_level"] == "minimal"
        assert anonymous["system"] == dict(zip(("initialized", "running"),
                                               (flag is True for flag in host_flags)))
    if loop_flags == "raise":
        expected_loop = (None, None)
    elif loop_flags is None:
        expected_loop = (False, False)
    else:
        expected_loop = tuple(flag if type(flag) is bool else None for flag in loop_flags)
    actual_loop = (body["loop"]["running"], body["loop"]["paused"])
    assert all(value is expected_value for value, expected_value in zip(actual_loop, expected_loop)), body
    assert ("error" in body["system"] or "error" in body["loop"]) is (expected is None), body
    if historical:
        assert body["system"]["uptime"] >= 120
    else:
        assert body["system"]["uptime"] == 0
    assert body["loop"]["queue_size"] == (4 if isinstance(loop_flags, tuple) else 0)
    assert len(reads) == (1 if memory_mode in {"loaded", "unloaded"} else 0)
    if memory_mode == "loaded":
        assert body["memory"]["total_entries"] == 7
    elif memory_mode == "unloaded":
        assert body["memory"]["total_entries"] == 0


@pytest.mark.parametrize("case", _LIFECYCLE_CASES, ids=_LIFECYCLE_IDS)
def test_rendered_contained_lifecycle_route(case):
    import json
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to exercise rendered lifecycle polling")
    panel, _ = _lifecycle_fixture(case)
    client = panel.app.test_client()
    auth = _auth(panel)
    html = client.get("/", headers=auth).get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    status = client.get("/api/status", headers=auth)
    assert status.status_code == 200
    recovery_panel, _ = _lifecycle_fixture(next(c for c in _LIFECYCLE_CASES if c[0] == "running"))
    recovery = recovery_panel.app.test_client().get("/api/status", headers=_auth(recovery_panel)).get_json()
    result = subprocess.run([node, "-e", _STATUS_POLL_HARNESS], input=json.dumps({
        "script": script, "status": status.get_json(), "scenario": "lifecycle-" + case[0],
        "identity": auth["X-Elysia-Identity"], "token": auth["X-Elysia-Token"],
        "expectedLifecycle": case[-1], "recovery": recovery,
    }), capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr

@pytest.mark.parametrize("name", ["contradict-host", "contradict-loop"])
def test_rendered_lifecycle_conflicting_flags_without_server_error(name):
    """Independent frontend guard, even if an invalid server forgets its error."""
    import json
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to exercise rendered lifecycle polling")
    case = next(c for c in _LIFECYCLE_CASES if c[0] == name)
    panel, _ = _lifecycle_fixture(case)
    client = panel.app.test_client()
    auth = _auth(panel)
    html = client.get("/", headers=auth).get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    status = client.get("/api/status", headers=auth).get_json()
    status["system"].pop("error", None)
    status["loop"].pop("error", None)
    recovery_panel, _ = _lifecycle_fixture(next(c for c in _LIFECYCLE_CASES if c[0] == "running"))
    recovery = recovery_panel.app.test_client().get("/api/status", headers=_auth(recovery_panel)).get_json()
    result = subprocess.run([node, "-e", _STATUS_POLL_HARNESS], input=json.dumps({
        "script": script, "status": status, "scenario": "lifecycle-" + name,
        "identity": auth["X-Elysia-Identity"], "token": auth["X-Elysia-Token"],
        "expectedLifecycle": None, "recovery": recovery,
    }), capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr

def test_noncontained_legacy_lifecycle_projection_and_renderer_unchanged():
    import json
    node = shutil.which("node")
    panel, reads = _lifecycle_fixture(_LIFECYCLE_CASES[0])
    panel.orchestrator.config = {}
    client = panel.app.test_client()
    status = client.get("/api/status").get_json()
    assert status["system"]["running"] is True
    assert status["system"]["initialized"] is True
    assert status["loop"]["running"] is False
    assert status["memory"]["total_entries"] == 7
    assert reads == [False, False]
    if not node:
        pytest.skip("Node required to exercise rendered legacy status")
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    result = subprocess.run([node, "-e", _STATUS_POLL_HARNESS], input=json.dumps({
        "script": script, "status": status, "scenario": "legacy-lifecycle",
        "identity": "", "token": "",
    }), capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr

def _count_panel(tmp_path):
    from project_guardian.tasks import TaskEngine
    from test_control_panel_restricted_runtime import _memory
    memory = _memory(tmp_path / "count-memory.json")
    panel = _panel(memory, config={"contained_startup": True})
    host = panel.orchestrator
    host._initialized = host._running = True
    host.elysia_loop = SimpleNamespace(running=True, paused=False, queue_size=8)
    host.operational_stats = {"total_tasks_processed": 19}
    host.tasks = TaskEngine(memory)
    return panel


def _count_status(panel):
    response = panel.app.test_client().get("/api/status", headers=_auth(panel))
    assert response.status_code == 200
    body = response.get_json()
    assert body["system"]["running"] is True
    assert "error" not in body["system"]
    return body


def _count_render(panel, snapshots, expected, scenario="count-sequence"):
    import json
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for rendered count")
    auth = _auth(panel)
    html = panel.app.test_client().get("/", headers=auth).get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    security_navigation = None
    if scenario.startswith("security-poll-"):
        handler = re.search(r"""<button id="activity-security-link"[^>]*onclick="([^"]+)" """.strip(), html)
        assert handler
        security_navigation = {"nav": _rendered_navigation(html), "onclick": handler.group(1)}
    result = subprocess.run([node, "-e", _STATUS_POLL_HARNESS], input=json.dumps({
        "securityNavigation": security_navigation,
        "script": script, "status": snapshots[0], "scenario": scenario,
        "snapshots": snapshots, "expectedCounts": expected,
        "identity": auth["X-Elysia-Identity"], "token": auth["X-Elysia-Token"],
    }), capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr


def _real_count_snapshots(panel):
    engine = panel.orchestrator.tasks
    # Actual TaskEngine lifecycle with disposable local memory. Retain completed
    # history and one completed record in the current collection.
    finished = engine.create_task("synthetic private name", "synthetic private description")
    assert engine.complete_task(finished["id"])
    engine.tasks.append(finished.copy())
    zero = _count_status(panel)
    first = engine.create_task("synthetic marker A", "synthetic private detail")
    second = engine.create_task("synthetic marker B", "synthetic private detail")
    positive = _count_status(panel)
    assert engine.complete_task(first["id"])
    one = _count_status(panel)
    assert engine.complete_task(second["id"])
    back_to_zero = _count_status(panel)
    del panel.orchestrator.tasks
    unavailable = _count_status(panel)
    panel.orchestrator.tasks = engine
    recovered = _count_status(panel)
    assert len(engine.task_history) == 3
    return [zero, positive, one, back_to_zero, unavailable, recovered]


def test_active_count_real_task_engine_route(tmp_path):
    panel = _count_panel(tmp_path)
    snapshots = _real_count_snapshots(panel)
    for snapshot, count in zip(snapshots, (0, 2, 1, 0, None, 0)):
        system = snapshot["system"]
        assert system["operational_stats"]["total_tasks_processed"] == 19
        if count is None:
            assert "tasks" not in system
        else:
            assert system["tasks"] == {"active_tasks": count}
            assert type(system["tasks"]["active_tasks"]) is int


def test_active_count_real_task_engine_render(tmp_path):
    panel = _count_panel(tmp_path)
    snapshots = _real_count_snapshots(panel)
    _count_render(panel, snapshots, [0, 2, 1, 0, "-", 0])


@pytest.mark.parametrize("mode", ["missing", "none", "no-method", "raising", "attribute-error",
    "mapping", "tuple", "generator", "null", "string", "numeric", "bad-row", "missing-flag",
    "wrong-flag", "completed-row", "mixed", "duplicate-reference", "falsey-positive", "falsey-zero"])
def test_active_count_source_admission(tmp_path, mode):
    panel = _count_panel(tmp_path)
    host = panel.orchestrator
    active = {"completed": False, "name": "synthetic private source"}
    class Source:
        def __bool__(self):
            return False
        def get_active_tasks(self):
            if mode == "raising":
                raise RuntimeError("synthetic private exception")
            return {"mapping": {}, "tuple": (active,), "generator": iter([active]),
                    "null": None, "string": "abc", "numeric": 7, "bad-row": [1],
                    "missing-flag": [{}], "wrong-flag": [{"completed": 0}],
                    "completed-row": [{"completed": True}], "mixed": [active, {}],
                    "duplicate-reference": [active, active], "falsey-positive": [active],
                    "falsey-zero": []}.get(mode)
    if mode == "missing":
        del host.tasks
    elif mode == "none":
        host.tasks = None
    elif mode == "no-method":
        host.tasks = object()
    elif mode == "attribute-error":
        class Host(SimpleNamespace):
            @property
            def tasks(self):
                raise AttributeError("synthetic private descriptor")
        panel.orchestrator = Host(**{k: v for k, v in vars(host).items() if k != "tasks"})
    else:
        host.tasks = Source()
    snapshot = _count_status(panel)
    expected = {"falsey-positive": 1, "falsey-zero": 0}.get(mode)
    if expected is None:
        assert "tasks" not in snapshot["system"]
    else:
        assert snapshot["system"]["tasks"] == {"active_tasks": expected}
    assert "synthetic private" not in str(snapshot)


@pytest.mark.parametrize("history", [19, 0, None])
def test_active_count_missing_source_render(tmp_path, history):
    panel = _count_panel(tmp_path)
    known = _count_status(panel)
    if history is None:
        panel.orchestrator.operational_stats = {}
    else:
        panel.orchestrator.operational_stats = {"total_tasks_processed": history}
    del panel.orchestrator.tasks
    unavailable = _count_status(panel)
    _count_render(panel, [known, unavailable, known], [0, "-", 0])


@pytest.mark.parametrize("value", [-1, 1.5, 2**53, True, False, "4", None])
def test_active_count_invalid_injected_render(tmp_path, value):
    panel = _count_panel(tmp_path)
    known = _count_status(panel)
    known["system"]["tasks"] = {"active_tasks": 3}
    invalid = _count_status(panel)
    invalid["system"]["tasks"] = {"active_tasks": value}
    _count_render(panel, [known, invalid, known], [3, None, 3])


def test_active_count_timeout_and_late_snapshot(tmp_path):
    panel = _count_panel(tmp_path)
    snapshots = _real_count_snapshots(panel)
    _count_render(panel, [snapshots[1], snapshots[2], snapshots[3]], [2, 1, 0], "count-timeout")


def test_active_count_legacy_and_denials_do_not_read_source(tmp_path):
    panel = _count_panel(tmp_path)
    host = panel.orchestrator
    class Trap:
        def get_active_tasks(self):
            pytest.fail("unauthorized or legacy status read task source")
    host.tasks = Trap()
    client = panel.app.test_client()
    assert client.get("/api/status").get_json()["detail_level"] == "minimal"
    auth = _auth(panel)
    assert client.get("/api/status", headers={**auth, "X-Elysia-Token": "wrong"}).status_code in (401, 403)
    assert client.get("/api/status", headers=auth, environ_overrides={"REMOTE_ADDR": "192.0.2.8"}).status_code == 403
    host.config = {}
    response = client.get("/api/status")
    assert "tasks" not in response.get_json()["system"]
    _count_render(panel, [response.get_json()], [19], "legacy-count")

def _security_panel(tmp_path):
    from project_guardian.trust_audit_log import TrustAuditLog
    from project_guardian.trust_escalation_handler import TrustEscalationHandler
    from project_guardian.trust_policy_manager import TrustPolicyManager
    panel = _panel(None, config={"contained_startup": True})
    host = panel.orchestrator
    host._initialized = host._running = True
    host.elysia_loop = SimpleNamespace(running=True, paused=False, queue_size=2)
    host.safety = object()
    host.tasks = SimpleNamespace(get_active_tasks=lambda: [{"completed": False} for _ in range(4)])
    host.trust_audit = TrustAuditLog(str(tmp_path / "audit.json"))
    host.trust_escalation = TrustEscalationHandler(host.trust_audit, str(tmp_path / "reviews.json"),
                                                  auto_expire=True)
    host.trust_policy = TrustPolicyManager(str(tmp_path / "policy.json"))
    return panel


def _security_entries(panel, count, nonviolations=0):
    from datetime import datetime
    from project_guardian.trust_audit_log import AuditEntry, AuditEventType, AuditSeverity
    panel.orchestrator.trust_audit.entries = [
        AuditEntry(str(i), AuditEventType.POLICY_VIOLATION if i < count else AuditEventType.ACTION_ALLOWED,
                   AuditSeverity.INFO, datetime.now(), "synthetic private audit text")
        for i in range(count + nonviolations)
    ]


def _security_reviews(panel):
    from datetime import datetime, timedelta
    from project_guardian.trust_escalation_handler import EscalationRequest, EscalationPriority, EscalationStatus
    handler = panel.orchestrator.trust_escalation
    for i, status in enumerate([EscalationStatus.PENDING, EscalationStatus.PENDING,
                                EscalationStatus.APPROVED, EscalationStatus.UNDER_REVIEW]):
        key = str(i)
        handler.escalations[key] = EscalationRequest(
            key, {"private": "synthetic review detail"}, {}, None, "low", EscalationPriority.LOW,
            "synthetic actor", datetime.now(), status=status,
            expiration_time=datetime.now() - timedelta(days=1))
    handler.stats["pending"] = 999  # deliberately stale accumulated statistic


def _security_status(panel):
    response = panel.app.test_client().get("/api/status", headers=_auth(panel))
    assert response.status_code == 200
    body = response.get_json()
    assert body["system"]["running"] is True
    assert "error" not in body["system"]
    assert "synthetic private" not in str(body) and "synthetic review detail" not in str(body)
    return body


def _security_snapshots(panel):
    host = panel.orchestrator
    _security_entries(panel, 3, 2)
    _security_reviews(panel)
    host.trust_audit.stats["violations"] = 999
    positive = _security_status(panel)
    _security_entries(panel, 0, 2)
    host.trust_escalation.escalations.clear()
    host.trust_policy.policies.clear()
    zero = _security_status(panel)
    _security_entries(panel, 101, 0)
    capped = _security_status(panel)
    audit, reviews, policy = host.trust_audit, host.trust_escalation, host.trust_policy
    del host.trust_audit, host.trust_escalation, host.trust_policy
    unknown = _security_status(panel)
    host.trust_audit, host.trust_escalation, host.trust_policy = audit, reviews, policy
    return [positive, zero, capped, unknown, _security_status(panel)]


def test_security_truth_real_route(tmp_path):
    panel = _security_panel(tmp_path)
    snapshots = _security_snapshots(panel)
    assert [s["security"] for s in snapshots] == [
        {"recent_violations": 3, "pending_reviews": 2, "policy_loaded": True},
        {"recent_violations": 0, "pending_reviews": 0, "policy_loaded": False},
        {"recent_violations": 100, "pending_reviews": 0, "policy_loaded": False},
        {},
        {"recent_violations": 100, "pending_reviews": 0, "policy_loaded": False},
    ]


@pytest.mark.parametrize("contained", [True, False])
def test_security_summary_single_destination(tmp_path, contained):
    panel = _security_panel(tmp_path)
    status = _security_snapshots(panel)[0]
    assert status["security"] == {"recent_violations": 3, "pending_reviews": 2, "policy_loaded": True}
    panel.orchestrator.config["contained_startup"] = contained
    html = panel.app.test_client().get("/", headers=_auth(panel)).get_data(as_text=True)
    activity = re.search(r'<div id="dashboard" class="tab-content">(.*?)<!-- Tasks Tab -->', html, re.S)
    security = re.search(r'<div id="security" class="tab-content">(.*?)<!-- Capabilities Tab -->', html, re.S)
    assert activity and security
    for metric in ("violations", "pending-reviews", "policy-loaded"):
        marker = f'id="{metric}"'
        assert marker not in activity.group(1), "BASELINE_RED: security metrics remain in Activity"
        assert html.count(marker) == 1 and marker in security.group(1)
        assert f'{marker}>Unknown</span>' in security.group(1)
    assert """id="activity-security-link" type="button" onclick="showTab('security')">""" in activity.group(1)
    assert "No event feed is connected" in security.group(1)
    assert 'id="security-summary-status"' in security.group(1)
    assert "10,000" in security.group(1) and "not proof of enforcement" in security.group(1)
    assert ("Awaiting authenticated status" if contained else "Legacy security summary unavailable") in security.group(1)



def test_security_truth_real_render(tmp_path):
    panel = _security_panel(tmp_path)
    snapshots = _security_snapshots(panel)
    _count_render(panel, snapshots, [[3, 2, "Yes"], [0, 0, "No"], [100, 0, "No"],
                                     ["Unknown", "Unknown", "Unknown"], [100, 0, "No"]],
                  "security-sequence")


@pytest.mark.parametrize("failure", ["denied", "unauthorized", "minimal", "malformed", "json",
                                      "transport", "server-error", "deadline", "late"])
def test_security_status_navigation_failure_recovery(tmp_path, failure):
    panel = _security_panel(tmp_path)
    positive, zero, *_ = _security_snapshots(panel)
    minimal = panel.app.test_client().get("/api/status").get_json()
    assert minimal["detail_level"] == "minimal" and "security" not in minimal
    _count_render(panel, [positive, minimal, zero], [[3, 2, "Yes"], None, [0, 0, "No"]],
                  "security-poll-" + failure)


def test_security_truth_expired_pending_read_only(tmp_path, monkeypatch):
    from copy import deepcopy
    panel = _security_panel(tmp_path)
    host = panel.orchestrator
    _security_reviews(panel)
    _security_entries(panel, 1)
    # A status read cannot call any API that mutates, loads or returns raw records.
    def forbidden(*args, **kwargs):
        pytest.fail("status attempted expiry, mutation, load or record query")
    for obj, names in [(host.trust_audit, ("load", "save", "query_entries", "get_recent_violations", "_cleanup_old_entries")),
                       (host.trust_escalation, ("load", "save", "get_pending_reviews", "_expire_old_requests")),
                       (host.trust_policy, ("load", "save", "list_policies", "get_current_policy_summary"))]:
        for name in names:
            monkeypatch.setattr(obj, name, forbidden)
    before = deepcopy((host.trust_audit.entries, host.trust_audit.stats,
                       host.trust_escalation.escalations, host.trust_escalation.stats,
                       host.trust_policy.policies))
    files = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert _security_status(panel)["security"] == {"recent_violations": 1, "pending_reviews": 2, "policy_loaded": True}
    assert before == (host.trust_audit.entries, host.trust_audit.stats,
                      host.trust_escalation.escalations, host.trust_escalation.stats,
                      host.trust_policy.policies)
    assert files == {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


@pytest.mark.parametrize("source,field", [("trust_audit", "recent_violations"),
    ("trust_escalation", "pending_reviews"), ("trust_policy", "policy_loaded")])
@pytest.mark.parametrize("mode", ["missing", "none", "malformed", "busy", "bad-return", "raising"])
def test_security_truth_optional_sources(tmp_path, source, field, mode):
    panel = _security_panel(tmp_path)
    host = panel.orchestrator
    obj = getattr(host, source)
    storage = {"trust_audit": "entries", "trust_escalation": "escalations", "trust_policy": "policies"}[source]
    method = {"trust_audit": "get_dashboard_violation_count", "trust_escalation": "get_dashboard_pending_count",
              "trust_policy": "get_dashboard_policy_loaded"}[source]
    if mode == "missing":
        delattr(host, source)
    elif mode == "none":
        setattr(host, source, None)
    elif mode == "malformed":
        setattr(obj, storage, [object()] if source == "trust_audit" else {"x": object()})
    elif mode == "busy":
        assert obj._lock.acquire(blocking=False)
    elif mode == "bad-return":
        setattr(obj, method, lambda: "invalid")
    else:
        def fail():
            raise RuntimeError("synthetic private exception")
        setattr(obj, method, fail)
    try:
        snapshot = _security_status(panel)["security"]
        assert field not in snapshot
        assert len(snapshot) == 2
    finally:
        if mode == "busy":
            obj._lock.release()


@pytest.mark.parametrize("value", [None, "7", True, -1, 1.5, 2**53, 101])
def test_security_truth_injected_violation_is_individual_unknown(tmp_path, value):
    panel = _security_panel(tmp_path)
    initial = _security_status(panel)
    initial["security"] = {"recent_violations": 2, "pending_reviews": 1, "policy_loaded": True}
    invalid = _security_status(panel)
    invalid["security"] = dict(initial["security"], recent_violations=value)
    _count_render(panel, [initial, invalid, initial], [[2, 1, "Yes"], ["Unknown", 1, "Yes"], [2, 1, "Yes"]],
                  "security-sequence")


@pytest.mark.parametrize("value", [None, "7", True, -1, 1.5, 10001])
def test_security_truth_injected_pending_is_individual_unknown(tmp_path, value):
    panel = _security_panel(tmp_path)
    initial = _security_status(panel)
    initial["security"] = {"recent_violations": 2, "pending_reviews": 1, "policy_loaded": True}
    invalid = _security_status(panel)
    invalid["security"] = dict(initial["security"], pending_reviews=value)
    _count_render(panel, [initial, invalid], [[2, 1, "Yes"], [2, "Unknown", "Yes"]], "security-sequence")


@pytest.mark.parametrize("value", [None, "false", 0, 1])
def test_security_truth_injected_policy_is_individual_unknown(tmp_path, value):
    panel = _security_panel(tmp_path)
    initial = _security_status(panel)
    initial["security"] = {"recent_violations": 2, "pending_reviews": 1, "policy_loaded": False}
    invalid = _security_status(panel)
    invalid["security"] = dict(initial["security"], policy_loaded=value)
    _count_render(panel, [initial, invalid], [[2, 1, "No"], [2, 1, "Unknown"]], "security-sequence")


def test_security_truth_malformed_section_and_recovery(tmp_path):
    panel = _security_panel(tmp_path)
    initial = _security_status(panel)
    initial["security"] = {"recent_violations": 2, "pending_reviews": 1, "policy_loaded": True}
    absent = dict(initial)
    del absent["security"]
    snapshots = [initial, absent, dict(initial, security=[]), dict(initial, security=None),
                 dict(initial, security={"error": "synthetic", **initial["security"]}), initial]
    _count_render(panel, snapshots, [[2, 1, "Yes"]] + [["Unknown"]*3]*4 + [[2, 1, "Yes"]],
                  "security-sequence")


def test_security_truth_legacy_denial_no_source_read(tmp_path):
    panel = _security_panel(tmp_path)
    host = panel.orchestrator
    class Trap:
        def __getattribute__(self, name):
            pytest.fail("unauthorized or legacy access to security source")
    host.trust_audit = host.trust_escalation = host.trust_policy = Trap()
    client = panel.app.test_client()
    assert "security" not in client.get("/api/status").get_json()
    auth = _auth(panel)
    assert client.get("/api/status", headers={**auth, "X-Elysia-Token": "wrong"}).status_code in (401, 403)
    assert client.get("/api/status", headers=auth, environ_overrides={"REMOTE_ADDR": "192.0.2.5"}).status_code == 403
    host.config = {}
    doc = client.get("/api/status").get_json()
    assert doc["security"] == {"recent_violations": 0, "pending_reviews": 0, "policy_loaded": True}
    _count_render(panel, [doc], [], "legacy-security")


def test_security_truth_audit_sample_bound_not_lifetime(tmp_path):
    panel = _security_panel(tmp_path)
    _security_entries(panel, 4, 100)
    del panel.orchestrator.safety
    assert _security_status(panel)["security"]["recent_violations"] == 0
    _security_entries(panel, 99, 1)
    assert _security_status(panel)["security"]["recent_violations"] == 99
    html = panel.app.test_client().get("/", headers=_auth(panel)).get_data(as_text=True)
    assert "Violations (last 100 retained audit records)" in html
    assert "Pending Reviews (stored state)" in html
    assert "Policy Rules Loaded (in memory)" in html


def test_security_truth_oversize_collections_are_unknown_not_partial(tmp_path):
    panel = _security_panel(tmp_path)
    host = panel.orchestrator
    host.trust_escalation.escalations = dict.fromkeys(map(str, range(10001)), object())
    host.trust_policy.policies = dict.fromkeys(map(str, range(10001)), object())
    assert _security_status(panel)["security"] == {"recent_violations": 0}


def test_security_truth_malformed_record_fields_are_unknown(tmp_path):
    panel = _security_panel(tmp_path)
    host = panel.orchestrator
    _security_entries(panel, 2)
    _security_reviews(panel)
    host.trust_audit.entries[1].event_type = "policy_violation"
    host.trust_escalation.escalations["1"].status = "pending"
    next(iter(host.trust_policy.policies.values())).enabled = 1
    assert _security_status(panel)["security"] == {}


def test_security_truth_policy_presence_not_enforcement(tmp_path):
    panel = _security_panel(tmp_path)
    for policy in panel.orchestrator.trust_policy.policies.values():
        policy.enabled = False
    assert _security_status(panel)["security"]["policy_loaded"] is True

# Actual HTML resource declarations, not source-condition assertions. Explicit
# user-clickable external documentation anchors are not automatic loads.
def _automatic_external_resources(html):
    from html.parser import HTMLParser
    from urllib.parse import urlsplit

    def external(value):
        value = value.strip()
        return bool(urlsplit(value).netloc or urlsplit(value).scheme in {"http", "https"})

    class Parser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.resources = []

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            for key in ("src", "srcset", "poster", "data", "background"):
                if key in a and a[key]:
                    values = a[key].split(",") if key == "srcset" else [a[key]]
                    for value in values:
                        url = value.strip().split()[0] if value.strip() else ""
                        if external(url):
                            self.resources.append((tag, key, url))
            if tag in {"link", "base"} and external(a.get("href") or ""):
                self.resources.append((tag, "href", a["href"]))
            if tag == "meta" and (a.get("http-equiv") or "").lower() == "refresh":
                self.resources.append((tag, "refresh", "automatic-navigation"))

    parser = Parser()
    parser.feed(html)
    # Styles, not inline code strings or user-clickable links.
    for css in re.findall(r"<style[^>]*>(.*?)</style>", html, re.S | re.I):
        for url in re.findall(r"url\(\s*['\"]?([^)'\" ]+)", css, re.I):
            if external(url):
                parser.resources.append(("style", "url", url))
        assert not re.search(r"@import\b", css, re.I)
    return parser.resources


@pytest.mark.parametrize("contained", [False, True])
@pytest.mark.parametrize("bind,peer,host", [
    ("127.0.0.1", "127.0.0.1", "127.0.0.1:5000"),
    ("::1", "::1", "[::1]:5000"),
    ("localhost", "127.0.0.1", "localhost"),
    ("127.0.0.1", "::ffff:127.0.0.1", "LOCALHOST:5000"),
    ("::1", "::1", "[::1]"),
])
def test_credentialed_dashboard_no_automatic_external_resources(monkeypatch, contained, bind, peer, host):
    monkeypatch.setenv("ELYSIA_DASHBOARD_OPERATOR_TOKEN", "synthetic-test-dashboard-credential")
    panel = _panel(None, host=bind, config={"contained_startup": contained})
    page = panel.app.test_client().get("/", headers={"Host": host}, environ_overrides={"REMOTE_ADDR":peer})
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    html = page.get_data(as_text=True)
    assert ("synthetic-test-dashboard-credential" in html) is True
    assert ("dashboard-operator" in html) is True
    assert _automatic_external_resources(html) == []


@pytest.mark.parametrize("contained", [False, True])
@pytest.mark.parametrize("peer,host", [
    ("192.0.2.9", "localhost"), ("127.0.0.1", "example.invalid"),
    ("2001:db8::1", "[::1]"), ("127.0.0.1", "192.0.2.9"),
])
def test_credentialed_dashboard_denied_requests_no_provision(monkeypatch, contained, peer, host, caplog):
    monkeypatch.setenv("ELYSIA_DASHBOARD_OPERATOR_TOKEN", "synthetic-test-dashboard-credential")
    panel = _panel(None, config={"contained_startup": contained})
    page = panel.app.test_client().get("/", headers={"Host":host, "X-Forwarded-For":"127.0.0.1"},
                                       environ_overrides={"REMOTE_ADDR":peer})
    assert page.status_code == 403
    assert ("synthetic-test-dashboard-credential" in page.get_data(as_text=True)) is False
    assert panel._dashboard_operator_token_value is None
    assert ("synthetic-test-dashboard-credential" in caplog.text) is False


@pytest.mark.parametrize("contained", [False, True])
def test_credential_free_nonlocal_bind_unchanged(monkeypatch, contained):
    monkeypatch.setenv("ELYSIA_DASHBOARD_OPERATOR_TOKEN", "synthetic-test-dashboard-credential")
    panel = _panel(None, host="0.0.0.0", config={"contained_startup":contained})
    page = panel.app.test_client().get("/", headers={"Host":"example.invalid"},
                                       environ_overrides={"REMOTE_ADDR":"192.0.2.9"})
    assert page.status_code == (403 if contained else 200)
    assert ("synthetic-test-dashboard-credential" in page.get_data(as_text=True)) is False
    assert panel._dashboard_operator_token_value is None
    if not contained:
        assert page.headers["Cache-Control"] == "no-store"
        assert len(_automatic_external_resources(page.get_data(as_text=True))) == 2


@pytest.mark.parametrize("contained", [False, True])
def test_credentialed_dashboard_real_http_poll_without_socket(monkeypatch, contained, caplog):
    import json
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for rendered dashboard polling")
    monkeypatch.setenv("ELYSIA_DASHBOARD_OPERATOR_TOKEN", "synthetic-test-dashboard-credential")
    panel = _panel(None, config={"contained_startup":contained})
    panel.orchestrator._initialized = panel.orchestrator._running = True
    panel.orchestrator.elysia_loop = SimpleNamespace(running=True, paused=False, queue_size=3)
    client = panel.app.test_client()
    auth = _auth(panel)
    page = client.get("/")
    html = page.get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    # Use the route's real response shape, including the contained credential
    # requirement and legacy uncredentialed HTTP status behavior.
    headers = auth if contained else {}
    status = client.get("/api/status", headers=headers).get_json()
    panel.orchestrator.elysia_loop.queue_size = 7
    recovery = client.get("/api/status", headers=headers).get_json()
    result = subprocess.run([node, "-e", _STATUS_POLL_HARNESS], input=json.dumps({
        "script":script, "status":status, "recovery":recovery,
        "scenario":"credentialed-contained-poll" if contained else "credentialed-legacy-poll",
        "identity":auth["X-Elysia-Identity"], "token":auth["X-Elysia-Token"],
    }), capture_output=True, text=True, encoding="utf-8", timeout=15)
    # Never emit the credential even on an unexpected diagnostic.
    assert (auth["X-Elysia-Token"] in result.stdout + result.stderr + caplog.text) is False
    assert result.returncode == 0, result.stderr.replace(auth["X-Elysia-Token"], "[redacted]")
