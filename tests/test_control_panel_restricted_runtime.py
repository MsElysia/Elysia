# Live panel routes for the restricted runtime adapter.
# Uses the Flask test client. Does not bind a public port or call a provider.

import json
import re
import shutil
import subprocess
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _ensure_guardian_submodules():
    """Import panel modules without executing project_guardian/__init__.py."""
    if "project_guardian.memory" in sys.modules and "project_guardian.ui_control_panel" in sys.modules:
        return
    if "project_guardian" not in sys.modules:
        package = types.ModuleType("project_guardian")
        package.__path__ = [str(_ROOT / "project_guardian")]
        package.__package__ = "project_guardian"
        sys.modules["project_guardian"] = package


_ensure_guardian_submodules()

from project_guardian.memory import MemoryCore
from project_guardian.ui_control_panel import UIControlPanel

ORIGINAL = "The harbor city of the fictional country Veridia is Lumenport."
CORRECTED = "The harbor city of the fictional country Veridia is Glasshaven."
OTHER_WORDING = "Which harbor city is in the country Veridia?"


class _Orchestrator:
    def __init__(self, memory, config=None):
        self.memory = memory
        self.config = config if config is not None else {}


class _JsonMemoryHolder:
    def __init__(self, memory):
        self.json_memory = memory


def _memory(path: Path) -> MemoryCore:
    return MemoryCore(
        filepath=str(path),
        timeline_memory=None,
        enable_timeline_logging=False,
        enable_vector_search=False,
    )


def _panel(memory, host="127.0.0.1", config=None) -> UIControlPanel:
    return UIControlPanel(
        orchestrator=_Orchestrator(memory, config=config),
        host=host,
        port=5000,
    )


def _auth(panel: UIControlPanel):
    return {
        "X-Elysia-Identity": "dashboard-operator",
        "X-Elysia-Token": panel._dashboard_operator_token(),
    }


def _rendered_navigation(html):
    """Parse the actual rendered navigation buttons and panel identities."""
    from html.parser import HTMLParser

    markup = re.search(r'<(?:nav|div) class="tabs"[^>]*>.*?(?=\s*<div id="documents" class="tab-content">)',
                       html, re.S)
    assert markup, "primary navigation not found"
    panels = [{"id": name, "class": classes} for name, classes in re.findall(
        r'<div id="([^"]+)" class="(tab-content(?: active)?)">', html)]

    class Parser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.buttons = []
            self.details = None
            self.summary = None
            self.in_details = False
            self.button = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "details":
                self.details = attrs
                self.in_details = True
            elif tag == "summary":
                self.summary = attrs
            elif tag == "button":
                self.button = {**attrs, "advanced": self.in_details, "label": ""}
                self.buttons.append(self.button)

        def handle_data(self, data):
            if self.button is not None:
                self.button["label"] += data

        def handle_endtag(self, tag):
            if tag == "button":
                self.button = None
            elif tag == "details":
                self.in_details = False

    parsed = Parser()
    parsed.feed(markup.group())
    return {"buttons": parsed.buttons, "details": parsed.details,
            "summary": parsed.summary, "panels": panels, "markup": markup.group()}


@pytest.mark.parametrize("contained", [True, False])
def test_primary_navigation_rendered_layout(tmp_path, contained):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": contained})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    nav = _rendered_navigation(html)
    direct = {"chat", "documents", "memory", "dashboard", "tasks", "security"}
    advanced = {"learning", "capabilities", "introspection", "control", "logs"}
    assert nav["details"] is not None, "BASELINE_RED: eleven peer destinations instead of Advanced disclosure"
    assert nav["markup"].startswith('<nav class="tabs" aria-label="Main navigation">')
    assert nav["details"]["id"] == "advanced-navigation" and "open" not in nav["details"]
    assert nav["summary"]["id"] == "advanced-navigation-summary"
    assert "onclick" not in nav["details"] and "ontoggle" not in nav["details"]
    assert "onclick" not in nav["summary"] and "tabindex" not in nav["summary"]
    assert 'Advanced<span id="advanced-current-section"></span>' in nav["markup"]
    assert len(nav["buttons"]) == len(nav["panels"]) == 11
    assert {b["aria-controls"] for b in nav["buttons"] if not b["advanced"]} == direct
    assert {b["aria-controls"] for b in nav["buttons"] if b["advanced"]} == advanced
    assert all(b["id"] == b["aria-controls"] + "-tab" and b["type"] == "button" for b in nav["buttons"])
    assert all("tabindex" not in b for b in nav["buttons"])
    assert all(html.count(f'id="{b["id"]}"') == 1 for b in nav["buttons"])
    # Moving the navigation does not change contained-mode disabled controls.
    for action in ("testRedditLearning()", "resumeLoop()", "triggerDreamCycle()"):
        control = re.search(r'<button\b[^>]*onclick="' + re.escape(action) + r'"[^>]*>', html)
        assert control
        if contained:
            assert "disabled" in control.group()

    assert {p["id"] for p in nav["panels"]} == direct | advanced
    assert [p["id"] for p in nav["panels"] if "active" in p["class"].split()] == ["chat"]
    assert [b["id"] for b in nav["buttons"] if "active" in b["class"].split()] == ["chat-tab"]
    assert [b["id"] for b in nav["buttons"] if b.get("aria-current") == "page"] == ["chat-tab"]
    assert 'id="chat-optional-tools"' in html and 'id="chat-document-drop-zone"' in html


@pytest.mark.parametrize("contained", [True, False])
def test_primary_navigation_rendered_handlers(tmp_path, contained):
    """Run actual rendered showTab and inline button handlers, using inert DOM/callbacks."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise rendered navigation")
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": contained})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    nav = _rendered_navigation(html)
    handler = re.search(r"^        window\.showTab = function\(.*?^        \};", html, re.M | re.S)
    assert handler
    # Send only the selected actual handler and non-secret navigation markup,
    # not the dashboard's session credential.
    fixture = json.dumps({"nav": nav, "handler": handler.group(0), "contained": contained})
    harness = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
const nav = fixture.nav, elements = new Map(), calls = [];
function element(attrs) {
    const state = new Set((attrs.class || '').split(' ').filter(Boolean));
    const el = {attrs: {...attrs}, textContent: attrs.label || '',
        classList: {add: value => state.add(value), remove: value => state.delete(value),
                    contains: value => state.has(value)},
        getAttribute(name) { return this.attrs[name] ?? null; },
        setAttribute(name, value) { this.attrs[name] = value; },
        removeAttribute(name) { delete this.attrs[name]; }};
    if (attrs.id) elements.set(attrs.id, el);
    return el;
}
const buttons = nav.buttons.map(element), panels = nav.panels.map(element);
const targets = new Map(buttons.map(b => [b.attrs['aria-controls'] ||
    b.attrs.onclick.match(/showTab\('([^']+)'/)[1], b]));
const details = nav.details && element(nav.details);
if (details) {
    details.open = false;
    details.contains = node => buttons.includes(node) && node.attrs.advanced;
    element(nav.summary);
    element({id: 'advanced-current-section'});
}
for (const id of ['link-fb-status', 'link-twitter-status', 'learning-results']) element({id});
const doc = {getElementById: id => elements.get(id) || null,
    querySelectorAll: selector => selector === '.tab' ? buttons : selector === '.tab-content' ? panels : []};
const window = {};
for (const fn of ['refreshDocumentLibrary', 'refreshIntrospectionDebug', 'refreshLinkedAccounts',
    'refreshLearningSettings', 'suggestNextAction', 'refreshAutonomyStatus', 'refreshTaskQueue',
    'refreshRestrictedMemoryStore', 'refreshCapabilities'])
    window[fn] = () => calls.push(fn);
const context = vm.createContext({window, document: doc, CONTAINED_DASHBOARD: fixture.contained});
vm.runInContext(fixture.handler, context);
context.showTab = window.showTab;
context.refreshDocumentLibrary = window.refreshDocumentLibrary;
const expected = {
    chat: [], documents: ['refreshDocumentLibrary'], dashboard: ['suggestNextAction',
        'refreshAutonomyStatus', 'refreshDocumentLibrary'], tasks: ['refreshTaskQueue'],
    security: [], memory: ['refreshRestrictedMemoryStore'],
    learning: fixture.contained ? [] : ['refreshLinkedAccounts', 'refreshLearningSettings'],
    capabilities: ['refreshCapabilities'], introspection: ['refreshIntrospectionDebug'],
    control: [], logs: [],
};
function verify(target) {
    assert.deepEqual(panels.filter(p => p.classList.contains('active')).map(p => p.attrs.id), [target]);
    assert.deepEqual(buttons.filter(b => b.classList.contains('active')), [targets.get(target)],
        'BASELINE_RED: panel identity does not match selected navigation button for ' + target);
    assert.deepEqual(buttons.filter(b => b.getAttribute('aria-current') === 'page'), [targets.get(target)]);
    const label = elements.get('advanced-current-section').textContent;
    assert.equal(label, targets.get(target).attrs.advanced ? ' — ' + targets.get(target).textContent.trim() : '');
}
function invoke(target, click = false) {
    calls.length = 0;
    if (click) {
        // Native buttons synthesize click for keyboard activation. Execute
        // actual rendered onclick; this does not claim browser key dispatch.
        context.clicked = targets.get(target);
        vm.runInContext('(function(){' + context.clicked.attrs.onclick + '}).call(clicked)', context);
    } else window.showTab(target);
    verify(target);
    assert.deepEqual(calls, expected[target], 'incorrect refreshes for ' + target);
}
invoke('documents'); // BASE has a label heuristic (Add to Memory never matches Documents).
for (const target of Object.keys(expected)) invoke(target);
for (const target of Object.keys(expected)) invoke(target, true);
assert.equal(details.open, false, 'programmatic selection must not open Advanced');
calls.length = 0;
details.open = true;
verify('logs');
details.open = false;
verify('logs');
assert.deepEqual(calls, [], 'disclosure toggle caused refresh');
window.showTab('not-a-panel', targets.get('chat'));
verify('logs');
assert.deepEqual(calls, [], 'invalid target disturbed existing section');
calls.length = 0;
window.showTab('control', targets.get('chat'));
verify('control');
assert.deepEqual(calls, [], 'mismatched button changed target');
invoke('chat');
if (fixture.contained) {
    for (const id of ['link-fb-status', 'link-twitter-status', 'learning-results'])
        assert.equal(elements.get(id).textContent, 'Unavailable in this contained session');
} else assert.equal(elements.get('learning-results').textContent, '');
"""
    result = subprocess.run([node, "-e", harness], input=fixture, capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_chat_keyboard_and_request_scoped_tool_grants(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the rendered dashboard JavaScript")
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, flags=re.S)
    assert script, "expected the rendered dashboard script"
    # Actual Flask-rendered structure: a native, initially closed disclosure
    # contains only optional per-question tool controls, not ordinary Chat.
    details = re.search(r'<details\b([^>]*\bid="chat-optional-tools"[^>]*)>(.*?)</details>', html, re.S)
    assert details, "BASELINE_RED: optional tools are exposed directly instead of in a disclosure"
    assert not re.search(r'\bopen(?:\s|=|$)', details.group(1))
    assert '<summary id="chat-optional-tools-summary">Optional tools for this question</summary>' in details.group(2)
    for control in ('allow-labor-calculator', 'allow-documents-search', 'documents-search-folder'):
        assert f'id="{control}"' in details.group(2)
        assert html.count(f'id="{control}"') == 1
    for visible in ('api-chat-message', 'local-coordination-mode', 'conversation-select', 'saved-facts-lookup'):
        assert f'id="{visible}"' not in details.group(2)
    assert 'runLocalDocumentsSearch()' in details.group(2)
    assert 'openDocumentIntakeFromChat()' not in details.group(2)
    harness = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const listeners = {};
const message = {value: '', addEventListener(name, fn) { listeners[name] = fn; }};
const calculator = {checked: true};
const documents = {checked: true};
const disclosure = {addEventListener(name, fn) { listeners['details:' + name] = fn; }};
let disclosureOpen = false, disclosureObserver;
Object.defineProperty(disclosure, 'open', {
    get() { return disclosureOpen; },
    set(value) {
        if (value !== disclosureOpen && disclosureObserver) {
            disclosureObserver.records.push({oldValue: disclosureOpen ? '' : null});
        }
        disclosureOpen = value;
    }
});
class MutationObserver {
    constructor(callback) { this.callback = callback; this.records = []; }
    observe(target, options) {
        assert.equal(target, disclosure);
        assert.equal(options.attributeFilter[0], 'open');
        assert.equal(options.attributeOldValue, true);
        disclosureObserver = this;
    }
    takeRecords() { return this.records.splice(0); }
    deliver() { this.callback(this.takeRecords()); }
}
const summary = {addEventListener(name, fn) { listeners['summary:' + name] = fn; }};
const elements = {
    'chat-optional-tools': disclosure, 'chat-optional-tools-summary': summary,
    'api-chat-result': {textContent: ''},
    'api-chat-message': message,
    'allow-labor-calculator': calculator,
    'allow-documents-search': documents,
    'documents-search-folder': {value: 'fixture'},
    'document-drop-zone': {addEventListener() {}},
    'learning-status': {style: {}},
};
const document = {
    body: {setAttribute() {}},
    getElementById: id => elements[id] || null,
    addEventListener(name, fn) { listeners[name] = fn; },
    querySelectorAll: () => [],
};
const window = {location: {href: 'http://localhost/'}};
const requests = [];
let failNext = false;
let fetchCount = 0;
function fetch(url, options) {
    fetchCount++;
    if (options && options.method === 'POST') {
        requests.push({url, headers: options.headers, body: JSON.parse(options.body)});
        if (failNext) {
            failNext = false;
            return Promise.reject(new Error('synthetic connection failure'));
        }
    }
    return Promise.resolve({status: 200, json: async () => ({success: true})});
}
vm.runInNewContext(fs.readFileSync(0, 'utf8'), {
    window, document, fetch, MutationObserver, localStorage: {getItem: () => null},
    setTimeout() {}, setInterval() {},
});
window.refreshDocumentLibrary = () => {};
window.refreshConversations = () => {};
listeners.DOMContentLoaded();

function pressEnter(options = {}) {
    let handled = false;
    listeners.keydown({key: 'Enter', ...options, preventDefault() { handled = true; }});
    return handled;
}
const nextTurn = () => new Promise(setImmediate);
function activateSummary({deliverToggle = true} = {}) {
    // Native mouse/keyboard activation invokes click, then changes open;
    // toggle is queued asynchronously by the browser.
    listeners['summary:click']();
    disclosure.open = !disclosure.open;
    if (deliverToggle) {
        disclosureObserver.deliver();
        listeners['details:toggle']();
    }
}
async function check() {
    assert.equal(disclosure.open, false);
    assert.equal(calculator.checked || documents.checked, false);
    pressEnter();
    assert.equal(requests.length, 0);
    message.value = 'Synthetic question';
    assert.equal(pressEnter({isComposing: true}), false);
    assert.equal(pressEnter({repeat: true}), false);
    assert.equal(pressEnter({key: 'a'}), false);
    assert.equal(requests.length, 0);

    const startFetchCount = fetchCount;
    // Native opening, grant, closing, and reopening before queued toggle:
    // closing immediately clears both, and reopening cannot resurrect them.
    activateSummary();
    assert.equal(disclosure.open, true);
    calculator.checked = documents.checked = true;
    activateSummary({deliverToggle: false});
    assert.equal(calculator.checked || documents.checked, false);
    activateSummary({deliverToggle: false});
    assert.equal(calculator.checked || documents.checked, false);
    listeners['details:toggle']();
    assert.equal(requests.length, 0);
    assert.equal(fetchCount, startFetchCount);
    assert.equal(elements['documents-search-folder'].value, 'fixture');

    // Even if a checkbox is still checked when details closes before the
    // queued event (e.g. a changed open property), neither send path accepts it.
    calculator.checked = documents.checked = true;
    disclosure.open = false;
    window.runLocalDocumentsSearch();
    assert.equal(requests.length, 0);
    assert.equal(calculator.checked || documents.checked, false);
    calculator.checked = documents.checked = true;
    assert.equal(pressEnter(), true);
    assert.equal(requests[0].url, '/api/chat');
    assert.equal(requests[0].body.allow_calculator, false);
    assert.equal(requests[0].body.allow_documents_search, false);
    assert.equal(requests[0].body.documents_folder, null);
    assert.equal(calculator.checked || documents.checked, false);
    await nextTurn();
    listeners['details:toggle']();
    activateSummary();

    calculator.checked = documents.checked = true;
    failNext = true;
    assert.equal(pressEnter(), true);
    assert.equal(requests[1].url, '/api/chat');
    assert.equal(requests[1].headers['X-Elysia-Identity'], 'dashboard-operator');
    assert.ok(requests[1].headers['X-Elysia-Token']);
    assert.equal(requests[1].body.allow_calculator, true);
    assert.equal(requests[1].body.allow_documents_search, true);
    assert.equal(requests[1].body.documents_folder, 'fixture');
    assert.equal(calculator.checked || documents.checked, false);
    // Busy does not dispatch, and collapse clears newly checked undispatched
    // grants without mutating the already dispatched request.
    calculator.checked = documents.checked = true;
    window.sendHomeChat();
    window.runLocalDocumentsSearch();
    assert.equal(requests.length, 2);
    activateSummary();
    assert.equal(calculator.checked || documents.checked, false);
    assert.equal(requests[1].body.allow_documents_search, true);
    await nextTurn();
    activateSummary();
    window.sendHomeChat();
    assert.equal(requests[2].body.allow_calculator, false);
    assert.equal(requests[2].body.allow_documents_search, false);
    assert.equal(requests[2].body.documents_folder, null);
    await nextTurn();

    // Bad/empty input does not send or consume an explicit grant. A failed
    // actually dispatched request consumes it and requires fresh consent.
    calculator.checked = documents.checked = true;
    elements['documents-search-folder'].value = '';
    window.runLocalDocumentsSearch();
    assert.equal(requests.length, 3);
    assert.equal(documents.checked, true);
    elements['documents-search-folder'].value = 'fixture';
    failNext = true;
    window.runLocalDocumentsSearch();
    assert.equal(requests[3].url, '/api/local-documents/search');
    assert.equal(requests[3].headers['X-Elysia-Identity'], 'dashboard-operator');
    assert.ok(requests[3].headers['X-Elysia-Token']);
    assert.equal(requests[3].body.authorize_search, true);
    assert.equal(documents.checked, false);
    assert.equal(calculator.checked, true);
    await nextTurn();
    window.runLocalDocumentsSearch();
    assert.equal(requests.length, 4);
    documents.checked = true;
    window.runLocalDocumentsSearch();
    assert.equal(requests[4].body.authorize_search, true);
    await nextTurn();
    // Closed state also fails closed if toggle arrives before a send.
    calculator.checked = documents.checked = true;
    disclosure.open = false;
    listeners['details:toggle']();
    assert.equal(calculator.checked || documents.checked, false);
    assert.equal(elements['documents-search-folder'].value, 'fixture');
    // Coalesced non-click state changes must not resurrect prior consent,
    // including a send before either MutationObserver or toggle is delivered.
    disclosure.open = true;
    disclosureObserver.deliver();
    calculator.checked = documents.checked = true;
    disclosure.open = false;
    disclosure.open = true;
    window.sendHomeChat();
    assert.equal(requests[5].body.allow_calculator, false);
    assert.equal(requests[5].body.allow_documents_search, false);
    assert.equal(requests[5].body.documents_folder, null);
    await nextTurn();
    calculator.checked = documents.checked = true;
    disclosure.open = false;
    disclosure.open = true;
    disclosureObserver.deliver();
    assert.equal(calculator.checked || documents.checked, false);
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", harness], input=script.group(1), capture_output=True,
        text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("scenario", [
    "completed", "pending", "aba_success", "aba_network_error",
    "aba_body_success", "aba_body_error", "overlap", "current_errors",
])
def test_document_library_search_query_edit_invalidation(tmp_path, scenario):
    """Drive the actual rendered Search and input handlers with deferred replies."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the rendered dashboard JavaScript")
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, flags=re.S).group(1)
    query_tag = re.search(r'<input\b[^>]*\bid="document-query"[^>]*>', html).group()
    edit_handler = re.search(r'\boninput="([^"]*)"', query_tag)
    search_handler = re.search(r'<button\s+onclick="([^"]*)">Search</button>', html).group(1)
    start = script.index("window.searchImportedDocuments = function()")
    end = script.index("window.invalidateChatDocumentLookup = function()", start)
    # Include the adjacent library edit helper whether placed before or after Search.
    helper_start = script.find("window.invalidateImportedDocumentSearch = function()")
    if 0 <= helper_start < start:
        start = helper_start
    headers_start = script.index("function restrictedHeaders()")
    headers_end = script.index("function dashboardTelemetryFetch(", headers_start)
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const {createHash} = require('node:crypto');
const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
const fields = {
    'document-query': {value: 'A'}, 'document-search-results': {textContent: ''},
    'chat-saved-document-results': {textContent: 'chat sentinel', hidden: false},
    'document-library': {textContent: 'library sentinel'}
};
const query = fields['document-query'], result = fields['document-search-results'];
const calls = [];
const env = {
    document: {getElementById(id) {assert.ok(fields[id], id); return fields[id];}},
    CONTAINED_DASHBOARD: true, RESTRICTED_IDENTITY: 'fixture-identity',
    RESTRICTED_TOKEN: 'fixture-token',
    fetch(url, opts) {
        assert.equal(url, '/api/documents/search');
        assert.equal(opts.method, 'POST');
        assert.equal(opts.headers['X-Elysia-Identity'], 'fixture-identity');
        assert.equal(opts.headers['X-Elysia-Token'], 'fixture-token');
        assert.deepEqual(JSON.parse(opts.body), {query: query.value});
        return new Promise((resolve, reject) => calls.push({resolve, reject}));
    }
};
env.window = env;
const ctx = vm.createContext(env);
vm.runInContext(fixture.script, ctx);
function search() { return vm.runInContext(fixture.search, ctx); }
function edit(value) {
    const count = calls.length;
    query.value = value;
    // No handler on the old rendered input means the native edit is a no-op.
    if (fixture.edit) vm.runInContext(fixture.edit, ctx);
    assert.equal(calls.length, count, 'editing must not fetch');
    assert.equal(query.value, value);
    assert.equal(fields['chat-saved-document-results'].textContent, 'chat sentinel');
    assert.equal(fields['chat-saved-document-results'].hidden, false);
    assert.equal(fields['document-library'].textContent, 'library sentinel');
}
const hash = value => createHash('sha256').update(value).digest('hex');
function data(label) {
    const text = '<fixture-' + label + '>';
    const source = 'doc_' + hash(text);
    return {success:true, complete:true, matches:[{
        source_id:source, chunk_id:source + ':document-v1:0', chunk_number:0,
        processing_version:'document-v1', trust:'untrusted_document',
        content_sha256:hash(text), filename:label + '.txt', page:1,
        start:0, end:text.length, text
    }]};
}
function reply(call, label) {
    call.resolve({ok:true, status:200, json:async()=>data(label)});
}
function neutral() {
    assert.doesNotMatch(result.textContent, /fixture-|Searching|connection failed|invalid or ambiguous response/);
}
function rendered(label) {
    assert.ok(result.textContent.includes('<fixture-' + label + '>'), result.textContent);
    assert.match(result.textContent, /untrusted document excerpts/);
    assert.ok(result.textContent.includes(data(label).matches[0].chunk_id));
    assert.equal(result.innerHTML, undefined);
}
async function check() {
    const kind = fixture.scenario;
    const first = search();
    assert.equal(calls.length, 1);
    assert.match(result.textContent, /Searching/);
    if (kind === 'completed') {
        reply(calls[0], 'A'); await first; rendered('A');
        edit('B'); neutral();
    } else if (kind === 'pending') {
        edit('B'); neutral();
        const status = result.textContent;
        reply(calls[0], 'A'); await first;
        assert.equal(result.textContent, status);
    } else if (kind.startsWith('aba_')) {
        let bodyResolve, bodyReject;
        if (kind.includes('body')) {
            calls[0].resolve({ok:true,status:200,json:()=>new Promise((yes,no)=>{
                bodyResolve=yes; bodyReject=no;
            })});
            await new Promise(setImmediate);
            assert.equal(typeof bodyResolve, 'function');
        }
        edit('B'); edit('A');
        const status = result.textContent;
        if (kind === 'aba_success') reply(calls[0], 'abandoned');
        if (kind === 'aba_network_error') calls[0].reject(Error('fixture network'));
        if (kind === 'aba_body_success') bodyResolve(data('abandoned'));
        if (kind === 'aba_body_error') bodyReject(Error('fixture body'));
        await first;
        assert.equal(result.textContent, status, 'abandoned A settled after A-B-A');
        neutral();
    } else if (kind === 'overlap') {
        const newer = search();
        reply(calls[1], 'newer'); await newer;
        reply(calls[0], 'older'); await first;
        rendered('newer');
        const status = result.textContent;
        assert.doesNotMatch(status, /fixture-older/);
        edit('B'); neutral();
    } else {
        calls[0].reject(Error('fixture network')); await first;
        assert.match(result.textContent, /connection failed/);
        const next = search();
        calls[1].resolve({ok:false,status:500}); await next;
        assert.match(result.textContent, /request failed/);
        const body = search();
        calls[2].resolve({ok:true,status:200,json:async()=>{throw Error('fixture body');}});
        await body;
        assert.match(result.textContent, /invalid or ambiguous response/);
        edit('B'); neutral();
    }
    const count = calls.length;
    const fresh = search();
    assert.equal(calls.length, count + 1);
    reply(calls[count], 'fresh'); await fresh;
    rendered('fresh');
    assert.equal(fields['chat-saved-document-results'].textContent, 'chat sentinel');
    assert.equal(fields['document-library'].textContent, 'library sentinel');
}
check().catch(error => {console.error(error); process.exitCode = 1;});
"""
    fixture = {"script": script[start:end] + script[headers_start:headers_end],
               "edit": edit_handler.group(1) if edit_handler else "",
               "search": search_handler, "scenario": scenario}
    result = subprocess.run([node, "-e", harness], input=json.dumps(fixture),
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("scenario", [
    "selected", "older_success", "older_error", "body_success", "body_error",
    "aba_success", "aba_error", "missing_active", "missing_other", "missing_no_active",
    "current_error", "navigation", "start", "resume", "new",
    "malformed_title_no_active", "malformed_revision_no_active",
    "malformed_title_active", "malformed_revision_active",
    "malformed_title_type", "malformed_revision_type", "malformed_stale",
])
def test_conversation_list_refresh_selection(tmp_path, scenario):
    """Exercise real rendered Refresh/Resume/Start/Send controls with native-like select semantics."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the rendered dashboard JavaScript")
    panel = _panel(_memory(tmp_path / "memory.json"),
                   config={"contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    actual_list = {}
    if scenario.startswith("malformed_"):
        # Actual persisted index and authenticated route; never inject a malformed
        # response into the backend or execute a real chat request.
        headers = _auth(panel)
        ids = []
        for title in ("Synthetic A", "Synthetic B"):
            response = client.post("/api/conversations", json={"title": title}, headers=headers)
            assert response.status_code == 201, response.get_json()
            ids.append(response.get_json()["conversation_id"])
        index_path = tmp_path / "conversations" / "index.json"
        original = index_path.read_bytes()
        valid = client.get("/api/conversations", headers=headers)
        assert valid.status_code == 200
        assert index_path.read_bytes() == original
        parsed = json.loads(original)
        rows = parsed["conversations"]
        malformed = next(row for row in rows if row["conversation_id"] == ids[0])
        key = "checkpoint_revision" if "revision" in scenario else "title"
        if scenario == "malformed_title_type":
            bad = 42
        elif scenario == "malformed_revision_type":
            bad = "7"
        else:
            bad = {"toString": None}
        malformed[key] = bad
        # Cover both failure before any good row and after one has been formatted.
        rows.sort(key=lambda row: row["conversation_id"] != ids[0],
                  reverse=scenario.endswith("_active"))
        index_path.write_text(json.dumps(parsed), encoding="utf-8")
        malformed_bytes = index_path.read_bytes()
        response = client.get("/api/conversations", headers=headers)
        assert response.status_code == 200
        payload = response.get_json()
        assert payload["success"] is True
        assert any(row["conversation_id"] == ids[0] and row[key] == bad
                   for row in payload["conversations"])
        assert index_path.read_bytes() == malformed_bytes
        actual_list = {"actualIds": ids, "invalidData": payload, "validData": valid.get_json()}
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    assert re.search(r'<select id="conversation-select"[^>]*>\s*<option value="">New conversation</option>', html)
    handlers = {}
    for name in ("refreshConversations", "resumeSelectedConversation", "startNewConversation",
                 "saveConversationCheckpoint", "sendHomeChat"):
        match = re.search(r'<button\b[^>]*\bonclick="(' + name + r'\(\))"', html)
        assert match, name
        handlers[name] = match.group(1)

    def section(start, end):
        a = script.index(start)
        return script[a:script.index(end, a)]

    rendered = "\n".join([
        section("window.invalidateDocumentAssociationReviews =", "window.addDocumentAssociationReview ="),
        section("window.loadChatHistory =", "window._taskStateSnapshot ="),
        section("window.lookupSavedFacts =", "window.refreshWalletAccounts ="),
        section("window.sendHomeChat =", "window.refreshDocumentLibrary ="),
        section("function restrictedHeaders()", "function dashboardTelemetryFetch("),
        section("function containedWorkflowFetch(", "function setRestrictedStatus("),
    ])
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
const tick = () => new Promise(setImmediate);
const calls = [], fields = new Map(), listeners = {};
// A native select resets to its first option when old options are removed.
// Programmatic value assignment selects an existing option, even if disabled.
const choice = {
    options: [],
    index: -1,
    get value() { return this.options[this.index]?.value || ''; },
    set value(value) { this.index = this.options.findIndex(o => o.value === value); },
    set innerHTML(markup) {
        assert.equal(markup, '<option value="">New conversation</option>');
        this.options = [{value:'', textContent:'New conversation'}];
        this.index = 0;
    },
    appendChild(option) {
        this.options.push(option);
        if (option.selected || this.index < 0) this.index = this.options.length - 1;
    },
    addEventListener(name, fn) {listeners[name] = fn;}
};
choice.innerHTML = '<option value="">New conversation</option>';
const [A,B] = fixture.actualIds || ['conv_aaaaaaaaaaaaaaaa','conv_bbbbbbbbbbbbbbbb'];
const C = 'conv_cccccccccccccccc';
for (const id of [A, B, C]) choice.appendChild({value:id,textContent:id});
choice.value = A;
fields.set('conversation-select', choice);
function field(id) {
    if (!fields.has(id)) fields.set(id, {value:'',textContent:'',appendChild(){}});
    return fields.get(id);
}
field('api-chat-message').value = 'fixture question';
field('chat-history').textContent = 'history sentinel';
field('conversation-checkpoint-view').textContent = 'checkpoint sentinel';
field('conversation-continuity-status').textContent = 'Active fixture';
field('allow-labor-calculator').checked = true;
field('chat-optional-tools').open = true;
const env = {
    document:{getElementById:field,createElement:()=>({})},
    CONTAINED_DASHBOARD:true, RESTRICTED_IDENTITY:'fixture-identity',
    RESTRICTED_TOKEN:'fixture-token', _activeConversationId:A, _coordinationEpoch:1,
    _savedFactsSelectionGeneration:0, _taskStateLoadGeneration:1,
    addLog(){}, loadTaskStatePanel(){++this._taskStateLoadGeneration;},
    fetch(url, opts={}) {
        assert.equal(opts.headers['X-Elysia-Identity'], 'fixture-identity');
        assert.equal(opts.headers['X-Elysia-Token'], 'fixture-token');
        return new Promise((resolve,reject)=>calls.push({url,opts,resolve,reject}));
    }
};
env.window = env;
const ctx = vm.createContext(env);
vm.runInContext(fixture.script,ctx);
const status = field('conversation-continuity-status');
function click(name) {vm.runInContext(fixture.handlers[name],ctx);}
function select(id) {
    assert.ok(choice.options.some(o=>o.value===id && !o.disabled),id);
    choice.value=id;
    listeners.change();
}
function take(url, method='GET') {
    const call=calls.shift();
    assert.equal(call?.url,url);
    assert.equal(call.opts.method||'GET',method);
    return call;
}
function refresh() {click('refreshConversations');return take('/api/conversations');}
const row=(id,title=id)=>({conversation_id:id,title});
function data(rows) {return {success:true,conversations:rows};}
function reply(call,payload) {call.resolve({ok:true,status:200,json:async()=>payload});}
function list(call,rows) {reply(call,data(rows));}
function snapshot() {return JSON.stringify([choice.options,choice.value,status.textContent]);}
function untouched() {
    assert.equal(env._activeConversationId,A);
    assert.equal(field('chat-history').textContent,'history sentinel');
    assert.equal(field('conversation-checkpoint-view').textContent,'checkpoint sentinel');
    assert.equal(field('allow-labor-calculator').checked,true);
    assert.equal(env._taskStateLoadGeneration,1);
    assert.equal(calls.length,0);
}
async function check() {
    const kind=fixture.scenario;
    if (kind.startsWith('malformed_')) {
        if (kind==='malformed_revision_active') env._activeConversationId=B;
        else if (!kind.endsWith('_active')) env._activeConversationId=null;
        select(B);
        const active=env._activeConversationId, options=JSON.stringify(choice.options);
        if(kind==='malformed_stale') {
            const stale=refresh();
            reply(refresh(),fixture.validData);await tick();
            const state=snapshot();
            reply(stale,fixture.invalidData);await tick();
            assert.equal(snapshot(),state,'stale malformed list must not write options/status');
            assert.equal(calls.length,0);
            return;
        }
        reply(refresh(),fixture.invalidData);await tick();
        assert.equal(choice.value,B,'invalid display metadata must not reset selection');
        assert.equal(JSON.stringify(choice.options),options,'no partial option rebuild');
        assert.match(status.textContent,/Could not load conversations:.*Invalid conversation list/);
        assert.equal(env._activeConversationId,active);
        assert.equal(field('chat-history').textContent,'history sentinel');
        assert.equal(field('conversation-checkpoint-view').textContent,'checkpoint sentinel');
        assert.equal(field('allow-labor-calculator').checked,true);
        assert.equal(calls.length,0);
        if(active!==B) {
            click('sendHomeChat');
            assert.equal(calls.length,0,'invalid current list must not enable a new/active chat');
        }
        // Current errors recover without changing selection, navigation or authority.
        reply(refresh(),fixture.validData);await tick();
        assert.equal(choice.value,B);
        assert.doesNotMatch(status.textContent,/Could not load conversations/);
        assert.equal(env._activeConversationId,active);
        click('sendHomeChat');
        if(active===B) {
            const dispatched=take('/api/chat','POST');
            assert.equal(JSON.parse(dispatched.opts.body).conversation_id,B);
        } else {
            assert.equal(calls.length,0,'no implicit new/active chat from invalid list');
        }
    } else if (kind==='selected') {
        select(B);
        list(refresh(),[row(A),row(B,'<selected B>')]); await tick();
        assert.equal(choice.value,B,'Refresh must preserve explicitly selected B');
        assert.equal(choice.options.find(o=>o.value===B).textContent,'<selected B>');
        untouched();
    } else if (kind.startsWith('older_') || kind.startsWith('body_')) {
        const older=refresh();
        let yes,no;
        if(kind.startsWith('body_')) {
            older.resolve({ok:true,status:200,json:()=>new Promise((a,b)=>{yes=a;no=b;})});
            await tick(); assert.equal(typeof yes,'function');
        }
        const newer=refresh();
        list(newer,[row(A,'latest'),row(C)]); await tick();
        const state=snapshot();
        if(kind==='older_success') list(older,[row(A,'old'),row(B)]);
        if(kind==='older_error') older.reject(Error('old connection'));
        if(kind==='body_success') yes(data([row(A,'old body'),row(B)]));
        if(kind==='body_error') no(Error('old body'));
        await tick();
        assert.equal(snapshot(),state,'older refresh must not replace options/status');
        untouched();
    } else if(kind.startsWith('aba_')) {
        const old=refresh(), state=snapshot();
        select(B);select(A);
        if(kind==='aba_success') list(old,[row(A,'abandoned'),row(C)]);
        else old.reject(Error('abandoned'));
        await tick();
        assert.equal(snapshot(),state,'selection round trip invalidates old refresh');
        untouched();
    } else if(kind.startsWith('missing_')) {
        if(kind==='missing_no_active') env._activeConversationId=null;
        if(kind!=='missing_active') select(B);
        const active=env._activeConversationId;
        list(refresh(),[row(C)]); await tick();
        assert.notEqual(choice.value,'','missing selection must not become New conversation');
        assert.notEqual(choice.value,active,'missing selection must not become active');
        assert.ok(choice.options[choice.index]?.disabled,'missing selection is unavailable, not resumable');
        assert.match(status.textContent,/unavailable/i);
        // Refresh is not navigation, and cannot silently dispatch existing or new chat.
        assert.equal(env._activeConversationId,active);
        assert.equal(field('chat-history').textContent,'history sentinel');
        assert.equal(field('conversation-checkpoint-view').textContent,'checkpoint sentinel');
        assert.equal(field('allow-labor-calculator').checked,true);
        click('sendHomeChat');click('resumeSelectedConversation');click('saveConversationCheckpoint');
        assert.equal(calls.length,0);
        list(refresh(),[row(A),row(B),row(C)]);await tick();
        assert.ok(choice.options[choice.index]?.disabled,'explicit reselect is required');
        select(B);
        click('resumeSelectedConversation');
        reply(take('/api/conversations/'+B+'/resume','POST'),{success:true,conversation_id:B});
        await tick();
        assert.equal(env._activeConversationId,B);
        take('/api/conversations/'+B);
        assert.equal(field('allow-labor-calculator').checked,false);
        click('sendHomeChat');
        const sent=take('/api/chat','POST');
        assert.equal(JSON.parse(sent.opts.body).conversation_id,B);
        assert.equal(JSON.parse(sent.opts.body).allow_calculator,false);
    } else if(kind==='current_error') {
        refresh().reject(Error('current offline'));await tick();
        assert.match(status.textContent,/current offline/);
        list(refresh(),[row(A,'recovered'),row(B)]);await tick();
        assert.doesNotMatch(status.textContent,/current offline|Could not load/);
        assert.equal(choice.value,A);
        assert.equal(choice.options.find(o=>o.value===A).textContent,'recovered');
        untouched();
    } else if(kind==='navigation'||kind==='resume') {
        const old=refresh();
        select(B);click('resumeSelectedConversation');
        if(kind==='navigation') {
            click('refreshConversations');assert.equal(calls.length,1);
        }
        reply(take('/api/conversations/'+B+'/resume','POST'),{success:true,conversation_id:B});
        await tick();
        take('/api/conversations/'+B);
        const state=snapshot();
        old.reject(Error('pre-resume'));await tick();
        assert.equal(snapshot(),state);
        assert.equal(env._activeConversationId,B);
        assert.equal(choice.value,B);
    } else if(kind==='start') {
        click('startNewConversation');
        reply(take('/api/conversations','POST'),{success:true,conversation_id:C});
        await tick();
        take('/api/conversations/'+C);
        list(take('/api/conversations'),[row(A),row(C)]);await tick();
        assert.equal(choice.value,C);
        assert.equal(env._activeConversationId,C);
        assert.match(status.textContent,/Started/);
        assert.equal(field('allow-labor-calculator').checked,false);
    } else if(kind==='new') {
        env._activeConversationId=null;select('');
        list(refresh(),[row(A),row(B)]);await tick();
        assert.equal(choice.value,'');
        assert.equal(env._activeConversationId,null);
        assert.equal(calls.length,0);
        click('sendHomeChat');
        const sent=take('/api/chat','POST');
        assert.equal(JSON.parse(sent.opts.body).conversation_id,undefined);
    }
}
check().catch(error=>{console.error(error);process.exitCode=1;});
"""
    fixture = {"script": rendered, "handlers": handlers, "scenario": scenario, **actual_list}
    result = subprocess.run([node, "-e", harness], input=json.dumps(fixture),
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("scenario", [
    "switch_slow", "switch_error", "switch_mismatch", "switch_malformed",
    "switch_bad_revision", "switch_bad_step", "switch_bad_next", "switch_bad_title",
    "late_a_success", "late_a_error", "same_resume", "failed_resume",
    "same_refresh", "start_new", "direct_switch", "selection_only",
])
def test_task_state_navigation_presentation(tmp_path, scenario):
    """Use authenticated disposable conversations and actual rendered task/navigation handlers."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the rendered dashboard JavaScript")
    panel = _panel(_memory(tmp_path / "memory.json"),
                   config={"contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    fixtures = []
    for label in ("A", "B"):
        created = client.post("/api/conversations", headers=headers,
                              json={"title": "Task " + label, "objective": "Objective " + label})
        assert created.status_code == 201, created.get_json()
        cid = created.get_json()["conversation_id"]
        step = "Fixture work " + label
        saved = client.post(f"/api/conversations/{cid}/task-state", headers=headers,
                            json={"expected_revision": 0, "outstanding_steps": [step],
                                  "next_safe_action": step})
        assert saved.status_code == 200 and saved.get_json()["success"], saved.get_json()
        response = client.get(f"/api/conversations/{cid}", headers=headers)
        assert response.status_code == 200 and response.get_json()["success"]
        fixtures.append(response.get_json())
    html = client.get("/").get_data(as_text=True)
    assert re.search(r'<div id="task-state-panel" style="display: none;', html)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    handlers = {}
    for name in ("resumeSelectedConversation", "startNewConversation", "saveTaskState"):
        match = re.search(r'<button\b[^>]*\bonclick="(' + name + r'\(\))"', html)
        assert match, name
        handlers[name] = match.group(1)

    def section(start, end):
        a = script.index(start)
        return script[a:script.index(end, a)]

    rendered = "\n".join([
        section("window._escapeHtml =", "window.refreshTaskQueue ="),
        section("window.invalidateDocumentAssociationReviews =", "window.addDocumentAssociationReview ="),
        section("window.loadChatHistory =", "window._taskStateSnapshot ="),
        section("window._taskStateSnapshot =", "window.evaluateSelectedPlanStep ="),
        section("function restrictedHeaders()", "function dashboardTelemetryFetch("),
        section("function containedWorkflowFetch(", "function setRestrictedStatus("),
    ])
    harness = r"""
const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs');
const f=JSON.parse(fs.readFileSync(0,'utf8'));
const [a,b]=f.records, A=a.conversation.conversation_id,B=b.conversation.conversation_id;
const tick=()=>new Promise(setImmediate);
const fields=new Map(), calls=[], clipboard=[];
function field(id) {
    if(!fields.has(id)) fields.set(id,{style:{},value:'',textContent:'',innerHTML:'',appendChild(){},addEventListener(){}});
    return fields.get(id);
}
const view=field('task-state-panel'), status=field('task-state-load-status'), saveStatus=field('task-state-save-status');
const select=field('conversation-select'); select.value=A;
view.style.display='none';
const env={document:{getElementById:field,createElement:()=>({})},_activeConversationId:A,
    CONTAINED_DASHBOARD:true,RESTRICTED_IDENTITY:'fixture-identity',RESTRICTED_TOKEN:'fixture-token',
    navigator:{clipboard:{writeText:async text=>{clipboard.push(text);}}},
    fetch(url,opts={}) {
        assert.equal(opts.headers['X-Elysia-Identity'],'fixture-identity');
        assert.equal(opts.headers['X-Elysia-Token'],'fixture-token');
        return new Promise((resolve,reject)=>calls.push({url,opts,resolve,reject}));
    }
};
env.window=env;
const ctx=vm.createContext(env);
vm.runInContext(f.script,ctx);
function click(name){vm.runInContext(f.handlers[name],ctx);}
function take(id,method='GET') {
    const c=calls.shift();assert.equal(c?.url,id);assert.equal(c.opts.method||'GET',method);return c;
}
function reply(call,data){call.resolve({ok:true,status:200,json:async()=>data});}
function load(id){env.loadTaskStatePanel(id);return take('/api/conversations/'+id);}
const draft={schema:'elysia.compose-synthesis.v1', execution_id:'exec_'+'a'.repeat(16),
    draft_sha256:'b'.repeat(64), approved:false,text:'A fixture draft'};
const initial={...a,conversation:{...a.conversation,estimate_draft:draft}};
function shown(record) {
    const conv=record.conversation, snap=env._taskStateSnapshot;
    assert.equal(view.style.display,'block');
    assert.equal(snap.conversationId,conv.conversation_id);
    assert.equal(snap.generation,env._taskStateLoadGeneration);
    assert.equal(snap.revision,conv.checkpoint_revision);
    assert.equal(field('task-state-title').textContent,conv.title);
    assert.equal(field('task-state-outstanding').value,conv.outstanding_steps.join('\n'));
    assert.ok(field('task-steps-list').innerHTML.includes(conv.outstanding_steps[0]));
}
function unavailable() {
    assert.equal(view.style.display,'none','prior task controls remain visible');
    assert.ok(f.statusPresent,'visible status must be outside the hidden task controls');
    assert.equal(env._taskStateSnapshot,null,'prior snapshot remains current');
    assert.match(status.textContent,/task state/i);
    assert.equal(field('estimate-draft-copy').disabled,true);
    assert.equal(env._estimateDraftText,'');
    assert.equal(field('authorize-step-calculator').checked,false);
}
function noSave(){
    click('saveTaskState');assert.equal(calls.length,0,'stale task form dispatched');
}
function resume(id){
    select.value=id;click('resumeSelectedConversation');
    return take('/api/conversations/'+id+'/resume','POST');
}
async function settleResume(req,record) {
    const id=record.conversation.conversation_id;
    reply(req,{success:true,conversation_id:id,continuity_recovered:true});
    await tick();
    reply(take('/api/conversations/'+id),record); // actual history handler
    return take('/api/conversations/'+id);
}
async function check(){
    reply(load(A),initial);await tick();shown(a);
    assert.equal(field('estimate-draft-view').textContent,draft.text);
    field('task-state-outstanding').value='Unsaved A draft';
    field('task-state-next-action').value='Unsaved A next';
    field('authorize-step-calculator').checked=true;
    const kind=f.scenario;
    if(kind==='selection_only'){
        select.value=B;
        assert.equal(view.style.display,'block');
        assert.equal(env._activeConversationId,A);
        assert.equal(field('task-state-outstanding').value,'Unsaved A draft');
        assert.equal(calls.length,0);return;
    }
    if(kind==='same_refresh'){
        const pending=load(A);
        assert.equal(field('task-state-outstanding').value,'Unsaved A draft');
        assert.equal(view.style.display,'block','ordinary refresh should preserve visible draft');
        noSave();
        pending.reject(Error('offline'));await tick();
        unavailable();assert.equal(field('task-state-outstanding').value,'Unsaved A draft');
        assert.match(status.textContent,/could not load|unavailable/i);noSave();
        reply(load(A),a);await tick();shown(a);return;
    }
    let older;
    if(kind.startsWith('late_a')) older=load(A);
    if(kind==='direct_switch'){
        env.setDocumentReviewConversation(B);select.value=B;
        unavailable();assert.equal(calls.length,0);noSave();
        reply(load(B),b);await tick();shown(b);return;
    }
    const target=kind==='same_resume'?a:b;
    let request;
    if(kind==='start_new'){
        click('startNewConversation');request=take('/api/conversations','POST');
    } else request=resume(target.conversation.conversation_id);
    unavailable();assert.equal(field('task-state-outstanding').value,'Unsaved A draft');
    noSave();env.copyEstimateDraft();await tick();assert.equal(clipboard.length,0);
    if(kind==='failed_resume'){
        request.reject(Error('resume offline'));await tick();
        unavailable();assert.equal(env._activeConversationId,A);noSave();
        request=resume(B);unavailable();
    }
    let pending;
    if(kind==='start_new'){
        reply(request,{success:true,conversation_id:B});await tick();
        reply(take('/api/conversations/'+B),b);
        reply(take('/api/conversations'),{success:true,conversations:[{conversation_id:A},{conversation_id:B}]});
        pending=take('/api/conversations/'+B);
    }else pending=await settleResume(request,target);
    unavailable();assert.equal(calls.length,0);noSave();
    if(kind==='switch_error'||kind==='switch_mismatch'||kind==='switch_malformed'||kind.startsWith('switch_bad_')){
        if(kind==='switch_error')pending.reject(Error('offline'));
        else if(kind==='switch_mismatch')reply(pending,a);
        else {
            const invalid = {
                switch_malformed:{task_steps:[{step_id:'step_bad',description:{toString:null}}]},
                switch_bad_revision:{checkpoint_revision:'1'},
                switch_bad_step:{task_steps:['not a step']},
                switch_bad_next:{next_safe_action:['not text']},
                switch_bad_title:{title:{toString:null}}
            }[kind];
            reply(pending,{...b,conversation:{...b.conversation,...invalid}});
        }
        await tick();unavailable();assert.match(status.textContent,/could not load|unavailable/i);noSave();
        // Existing explicit resume is the recovery entry point.
        pending=await settleResume(resume(B),b);
    }
    reply(pending,target);await tick();shown(target);
    assert.equal(field('authorize-step-calculator').checked,false);
    if(older){
        const before=JSON.stringify(env._taskStateSnapshot);
        if(kind==='late_a_success')reply(older,initial);else older.reject(Error('late A'));
        await tick();shown(b);assert.equal(JSON.stringify(env._taskStateSnapshot),before);
    }
    assert.equal(calls.length,0);
}
check().catch(error=>{console.error(error);process.exitCode=1;});
"""
    status_at = html.find('id="task-state-load-status"')
    fixture = {"script": rendered, "handlers": handlers, "scenario": scenario, "records": fixtures,
               "statusPresent": 0 <= status_at < html.index('id="task-state-panel"')}
    result = subprocess.run([node, "-e", harness], input=json.dumps(fixture),
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_optional_documents_only_invalid_folder_and_fresh_grant(tmp_path, monkeypatch):
    """Exercise the real docs-only API shape used by the optional Chat tool."""
    from project_guardian.local_memory_chat import LocalOllama

    folder = tmp_path / "fixture-folder"
    folder.mkdir()
    source = folder / "lantern.txt"
    original = b"The fictional amber lantern is stored in a copper cabinet."
    source.write_bytes(original)
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    client = panel.app.test_client()
    calls = []
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-local:1")

    def generate(model, messages, *, json_mode=False):
        assert json_mode and model.model == "fixture-local:1"
        payload = json.loads(messages[-1]["content"])
        calls.append(payload)
        matches = payload["document_matches"]["matches"]
        assert len(matches) == 1 and matches[0]["filename"] == "lantern.txt"
        assert original.decode() in matches[0]["excerpt"]
        return json.dumps({"answer": original.decode() + " [lantern.txt]"})

    monkeypatch.setattr(LocalOllama, "generate", generate)
    body = {"folder": str(folder), "query": "amber lantern", "authorize_search": True,
            "answer_with_local_model": True}
    route = "/api/local-documents/search"
    assert client.post(route, json=body).status_code == 401
    invalid = client.post(route, headers=_auth(panel), json={**body, "folder": "relative-fixture"})
    assert invalid.status_code == 400 and invalid.get_json()["executed"] is False
    denied = client.post(route, headers=_auth(panel), json={**body, "authorize_search": False})
    assert denied.status_code == 403 and denied.get_json()["executed"] is False
    assert calls == []
    success = client.post(route, headers=_auth(panel), json=body)
    assert success.status_code == 200, success.get_json()
    result = success.get_json()
    assert result["executed"] is True and result["authorization_inherited"] is False
    assert result["match_count"] >= 1 and result["matches"][0]["filename"] == "lantern.txt"
    assert result["answer"] == original.decode() + " [lantern.txt]"
    assert len(calls) == 1 and source.read_bytes() == original
    denied_again = client.post(route, headers=_auth(panel), json={**body, "authorize_search": False})
    assert denied_again.status_code == 403 and len(calls) == 1


class TestLivePanelRestrictedRoutes:
    @pytest.mark.parametrize("has_start_time", [False, True])
    def test_status_timestamp_with_and_without_start_time(self, tmp_path, has_start_time):
        panel = _panel(_memory(tmp_path / "guardian_memory.json"))
        if has_start_time:
            panel.orchestrator.start_time = datetime.now() - timedelta(seconds=60)

        response = panel.app.test_client().get("/api/status")

        assert response.status_code == 200
        body = response.get_json()
        assert "error" not in body["system"]
        datetime.fromisoformat(body["timestamp"])
        if has_start_time:
            assert body["system"]["uptime"] >= 60
        else:
            assert body["system"]["start_time"] is None
            assert body["system"]["uptime"] == 0

    def test_fact_workflow_uses_the_same_memory_core(self, tmp_path):
        path = tmp_path / "guardian_memory.json"
        memory = _memory(path)
        panel = _panel(memory, config={"memory_filepath": str(path)})
        client = panel.app.test_client()
        headers = _auth(panel)

        missing = client.post(
            "/api/restricted/v1/facts",
            json={"statement": ORIGINAL},
        )
        assert missing.status_code == 401
        assert missing.get_json()["error"] == "unauthorized"

        store = client.get("/api/restricted/v1/memory-store", headers=headers)
        assert store.status_code == 200
        body = store.get_json()
        assert body["memory_store"]["module"] == "project_guardian.memory.MemoryCore"
        assert body["memory_store"]["filepath"] == str(path.resolve())
        assert body["memory_store"]["canonical_config_key"] == "memory_filepath"
        assert panel._restricted_adapter().memory is memory

        saved = client.post(
            "/api/restricted/v1/facts",
            json={"statement": ORIGINAL},
            headers=headers,
        )
        assert saved.status_code == 201
        fact = saved.get_json()["fact"]
        fact_id = fact["fact_id"]
        assert fact["revision"] == 1
        assert fact["statement"] == ORIGINAL
        assert panel._dashboard_operator_token() not in path.read_text(encoding="utf-8")

        keyword = client.get(
            "/api/memory/search",
            query_string={"q": OTHER_WORDING},
        )
        assert keyword.status_code == 200
        assert keyword.get_json()["results"] == []

        found = client.post(
            "/api/restricted/v1/facts/retrieve",
            json={"query": OTHER_WORDING},
            headers=headers,
        )
        assert found.status_code == 200
        matches = found.get_json()["matches"]
        assert len(matches) == 1
        assert matches[0]["fact_id"] == fact_id
        assert matches[0]["statement"] == ORIGINAL

        corrected = client.post(
            f"/api/restricted/v1/facts/{fact_id}/corrections",
            json={"statement": CORRECTED},
            headers=headers,
        )
        assert corrected.status_code == 200
        assert corrected.get_json()["fact"]["revision"] == 2
        assert corrected.get_json()["fact"]["previous_statement"] == ORIGINAL

        history = client.get(
            f"/api/restricted/v1/facts/{fact_id}/history",
            headers=headers,
        )
        assert history.status_code == 200
        revisions = history.get_json()["revisions"]
        assert [item["statement"] for item in revisions] == [ORIGINAL, CORRECTED]
        assert [item["current"] for item in revisions] == [False, True]

        rows = json.loads(path.read_text(encoding="utf-8"))
        fact_rows = [
            row for row in rows
            if isinstance(row, dict) and (row.get("metadata") or {}).get("fact_id") == fact_id
        ]
        assert len(fact_rows) == 2

    def test_enhanced_memory_reuses_json_memory(self, tmp_path):
        path = tmp_path / "data" / "guardian_memory.json"
        path.parent.mkdir()
        memory = _memory(path)
        holder = _JsonMemoryHolder(memory)
        panel = UIControlPanel(
            orchestrator=_Orchestrator(
                holder,
                config={"memory_filepath": str(tmp_path / "other" / "guardian_memory.json")},
            ),
            host="127.0.0.1",
            port=5000,
        )
        saved = panel.app.test_client().post(
            "/api/restricted/v1/facts",
            json={"statement": ORIGINAL},
            headers=_auth(panel),
        )
        assert saved.status_code == 201
        assert panel._restricted_adapter().memory is memory
        assert path.exists()
        assert not (tmp_path / "other" / "guardian_memory.json").exists()

    def test_hard_deny_and_loopback_guards(self, tmp_path):
        path = tmp_path / "guardian_memory.json"
        memory = _memory(path)
        panel = _panel(memory)
        client = panel.app.test_client()
        headers = _auth(panel)
        statement = {"statement": ORIGINAL}

        denied = client.post(
            "/api/restricted/v1/autonomy/activate",
            json={"enabled": True},
            headers=headers,
        )
        assert denied.status_code == 403
        assert denied.get_json()["error"] == "forbidden"

        credentials = client.put(
            "/api/restricted/v1/credentials",
            json={"token": "should-not-be-stored"},
            headers=headers,
        )
        assert credentials.status_code == 403

        remote = client.post(
            "/api/restricted/v1/facts",
            json=statement,
            headers=headers,
            environ_overrides={"REMOTE_ADDR": "203.0.113.8"},
        )
        assert remote.status_code == 403
        assert remote.get_json()["detail"] == "restricted runtime is loopback only"
        assert not path.exists()

        slash = client.post(
            "/api/restricted/v1/facts/",
            json=statement,
            headers=headers,
        )
        assert slash.status_code == 400

        queried = client.post(
            "/api/restricted/v1/facts?extra=1",
            json=statement,
            headers=headers,
        )
        assert queried.status_code == 400

        invalid = client.post(
            "/api/restricted/v1/facts",
            data="[",
            headers={**headers, "Content-Type": "application/json"},
        )
        assert invalid.status_code == 400
        assert invalid.get_json()["error"] == "invalid_request"

    def test_routes_are_not_mounted_off_loopback(self, tmp_path):
        path = tmp_path / "guardian_memory.json"
        panel = _panel(_memory(path), host="0.0.0.0")
        client = panel.app.test_client()
        response = client.post(
            "/api/restricted/v1/facts",
            json={"statement": ORIGINAL},
            headers=_auth(panel),
        )
        assert response.status_code == 404
        page = client.get("/")
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert "RESTRICTED_IDENTITY" in html
        assert panel._dashboard_operator_token() not in html
        assert not path.exists()

    def test_page_sends_operator_headers_on_loopback(self, tmp_path):
        panel = _panel(_memory(tmp_path / "guardian_memory.json"))
        html = panel.app.test_client().get("/").get_data(as_text=True)
        assert "Save fact" in html
        assert "X-Elysia-Identity" in html
        assert "X-Elysia-Token" in html
        assert "dashboard-operator" in html
        assert panel._dashboard_operator_token() in html
        assert "searchMemories" in html
        assert "/api/memory/search" in html


def test_saved_fact_lookup_rendered_handler(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the rendered dashboard JavaScript")
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    assert 'id="saved-facts-lookup" onclick="lookupSavedFacts()"' in html
    assert "Look up saved facts (no model)" in html
    other = _panel(_memory(tmp_path / "other.json"))
    assert 'id="saved-facts-lookup"' not in other.app.test_client().get("/").get_data(as_text=True)
    wide = _panel(_memory(tmp_path / "wide.json"), host="0.0.0.0", config={"contained_startup": True})
    assert wide.app.test_client().get("/").status_code == 403
    script = re.search(r"<script>(.*?)</script>", html, flags=re.S).group(1)
    handlers = []
    for name in ("lookupSavedFacts", "clearChatToolGrants", "chatToolsOpen", "sendLocalModelChat", "sendHomeChat"):
        match = re.search(r"^        window\." + name + r" = (?:async )?function\(\) \{.*?^        \};", script, flags=re.S | re.M)
        assert match, name
        handlers.append(match.group(0))
    match = re.search(r"^        window\.savedFactMatchReferences = function\(matches\) \{.*?^        \};", script, flags=re.S | re.M)
    assert match
    handlers.append(match.group(0))
    for name in ("restrictedHeaders", "restrictedReady"):
        match = re.search(r"^        function " + name + r"\(\) \{.*?^        \}", script, flags=re.S | re.M)
        assert match, name
        handlers.append(match.group(0))
    mode = re.search(r"var CONTAINED_DASHBOARD = (true|false);", script).group(0)
    # Use synthetic credentials in the Node harness, never dump the page token.
    mode += "\nvar RESTRICTED_IDENTITY = 'dashboard-operator';\nvar RESTRICTED_TOKEN = 'synthetic-token-only';"
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const result = {textContent: ''};
const message = {value: 'Veridia'};
const calculator = {checked: true};
const documents = {checked: true};
const elements = {'api-chat-message': message, 'api-chat-result': result,
    'chat-optional-tools': {open: true}, 'allow-labor-calculator': calculator, 'allow-documents-search': documents,
    'documents-search-folder': {value: 'not authorized'},
    'conversation-select': {value: 'existing-conversation'}};
const window = {_activeConversationId: 'existing-conversation'};
const requests = [];
let respond, reject;
const context = {window, document: {getElementById: id => elements[id] || null},
    addLog() {}, fetch(url, options) {
        requests.push({url, headers: JSON.parse(JSON.stringify(options.headers)), body: JSON.parse(options.body)});
        return new Promise((resolve, fail) => { respond = resolve; reject = fail; });
    }};
vm.runInNewContext(fs.readFileSync(0, 'utf8'), context);
const tick = () => new Promise(setImmediate);
const reply = (data, status = 200) => respond({ok: status < 400, status, json: async () => data});
async function check() {
    message.value = ' ';
    await window.lookupSavedFacts();
    assert.equal(requests.length, 0);
    assert.equal(calculator.checked && documents.checked, true);
    message.value = 'Veridia';
    context.RESTRICTED_TOKEN = '';
    await window.lookupSavedFacts();
    assert.equal(requests.length, 0);
    assert.equal(calculator.checked && documents.checked, true);
    context.RESTRICTED_TOKEN = 'synthetic-token-only';
    const pending = window.lookupSavedFacts();
    await window.lookupSavedFacts();
    window.sendHomeChat();
    assert.equal(requests.length, 1);
    assert.deepEqual(requests[0], {url: '/api/chat', headers: {Accept: 'application/json', 'Content-Type': 'application/json', 'X-Elysia-Identity': 'dashboard-operator', 'X-Elysia-Token': 'synthetic-token-only'}, body: {
        message: 'Veridia', use_local_model: false, saved_facts_only: true}});
    assert.equal(calculator.checked || documents.checked, false);
    reply({success: true, provider: 'restricted-memory', reply: 'untrusted copy',
        matches: [{fact_id:'fact_0123456789abcdef',revision:2,current:true,statement:'<b>Glasshaven</b>'}]});
    await pending;
    assert.match(result.textContent, /no model.*[\s\S]*fact_0123456789abcdef revision 2: <b>Glasshaven<\/b>/);
    assert.equal(window._activeConversationId, 'existing-conversation');
    assert.equal(window._chatPending, false);
    const absent = window.lookupSavedFacts();
    reply({success: true, provider: 'restricted-memory', reply: 'untrusted copy', matches: []});
    await absent;
    assert.match(result.textContent, /No current durable fact/);
    const failed = window.lookupSavedFacts();
    reply({success: false, error: 'restricted runtime is not attached'}, 503);
    await failed;
    assert.match(result.textContent, /unavailable.*memory not ready/);
    const rejected = window.lookupSavedFacts();
    reject(new Error('synthetic connection failure'));
    await rejected;
    assert.match(result.textContent, /unavailable.*connection failed/);
    const malformed = window.lookupSavedFacts();
    reply(null);
    await malformed;
    assert.match(result.textContent, /unavailable/);
    assert.equal(window._chatPending, false);
    const wrong = window.lookupSavedFacts();
    reply({success: true, provider: 'local-ollama', reply: 'not a saved fact'});
    await wrong;
    assert.match(result.textContent, /unexpected response/);
    assert.equal(window._chatPending, false);
    window.sendHomeChat();
    assert.equal(requests.at(-1).headers["X-Elysia-Identity"], "dashboard-operator");
    assert.equal(requests.at(-1).headers["X-Elysia-Token"], "synthetic-token-only");
    assert.equal(requests.at(-1).body.use_local_model, true);
    assert.equal(requests.at(-1).body.allow_calculator, false);
    assert.equal(requests.at(-1).body.allow_documents_search, false);
    const count = requests.length;
    await window.lookupSavedFacts();
    assert.equal(requests.length, count);
    reply({success: false, error: 'local model unavailable'}, 503);
    await tick();
    assert.equal(window._chatPending, false);
    context.CONTAINED_DASHBOARD = false;
    await window.lookupSavedFacts();
    assert.equal(requests.length, count);
}
const watchdog = setTimeout(() => { console.error('handler test did not settle'); process.exit(1); }, 1000);
check().then(() => { clearTimeout(watchdog); console.log('handler assertions passed'); }, err => { clearTimeout(watchdog); console.error(err); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", harness], input=mode + "\n" + "\n".join(handlers),
                            capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "handler assertions passed" in result.stdout


def test_saved_fact_lookup_normal_route_without_model(tmp_path, monkeypatch):
    from project_guardian.local_memory_chat import LOCAL_MODEL_ENV, LocalOllama

    monkeypatch.delenv(LOCAL_MODEL_ENV, raising=False)
    def forbidden(*args, **kwargs):
        pytest.fail("saved-fact lookup must not call Ollama")
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    monkeypatch.setattr(LocalOllama, "generate", forbidden)
    path = tmp_path / "memory.json"
    panel = _panel(_memory(path), config={"contained_startup": True, "memory_filepath": str(path)})
    client = panel.app.test_client()
    saved = client.post("/api/restricted/v1/facts", headers=_auth(panel), json={"statement": ORIGINAL})
    assert saved.status_code == 201
    fact_id = saved.get_json()["fact"]["fact_id"]
    corrected = client.post(f"/api/restricted/v1/facts/{fact_id}/corrections",
                            headers=_auth(panel), json={"statement": CORRECTED})
    assert corrected.status_code == 200
    before = path.read_bytes()
    model = client.post("/api/chat", headers=_auth(panel), json={"message": OTHER_WORDING, "use_local_model": True})
    assert model.status_code == 503
    lookup = {"message": OTHER_WORDING, "use_local_model": False, "saved_facts_only": True}
    headers = _auth(panel)
    response = client.post("/api/chat", json=lookup, headers=headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body["success"] is True and body["provider"] == "restricted-memory"
    assert [(m["fact_id"], m["revision"], m["statement"]) for m in body["matches"]] == [(fact_id, 2, CORRECTED)]
    assert f"{fact_id} revision 2: {CORRECTED}" in body["reply"]
    assert ORIGINAL not in body["reply"]
    assert not body.get("tools_executed") and not body.get("conversation_id")
    monkeypatch.setattr(panel, "_conversation_store", forbidden)
    conflicting_grants = client.post("/api/chat", headers=headers, json={
        **lookup, "allow_calculator": True, "allow_documents_search": True,
        "documents_folder": "synthetic", "conversation_id": "synthetic",
        "task_update": {"objective": "must not be written"},
    })
    assert conflicting_grants.status_code == 200
    assert conflicting_grants.get_json()["matches"] == body["matches"]
    assert not conflicting_grants.get_json().get("tools_executed")
    assert not conflicting_grants.get_json().get("conversation_id")
    absent = client.post("/api/chat", headers=headers, json={**lookup, "message": "ultraviolet mandolin"})
    assert absent.status_code == 200 and absent.get_json()["matches"] == []
    assert "No current durable fact" in absent.get_json()["reply"]
    # Refusals must precede adapter attachment, not just fail inside it.
    monkeypatch.setattr(panel, "_restricted_adapter", forbidden)
    missing = client.post("/api/chat", json=lookup)
    assert missing.status_code == 401
    wrong = client.post("/api/chat", json=lookup, headers={**headers, "X-Elysia-Token": "wrong"})
    assert wrong.status_code == 401
    wrong_identity = client.post("/api/chat", json=lookup, headers={**headers, "X-Elysia-Identity": "wrong"})
    assert wrong_identity.status_code == 401
    conflict = client.post("/api/chat", json={**lookup, "use_local_model": True}, headers=headers)
    assert conflict.status_code == 400
    remote = client.post("/api/chat", json=lookup, headers=headers, environ_overrides={"REMOTE_ADDR": "192.0.2.1"})
    assert remote.status_code == 403
    wide = _panel(_memory(tmp_path / "wide.json"), host="0.0.0.0", config={"contained_startup": True})
    monkeypatch.setattr(wide, "_restricted_adapter", forbidden)
    wrong_bind = wide.app.test_client().post("/api/chat", json=lookup, headers=_auth(wide),
                                            environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
    assert wrong_bind.status_code == 403
    panel.orchestrator.config["contained_startup"] = False
    panel.orchestrator.ask_ai = forbidden
    stale = client.post("/api/chat", json=lookup, headers=headers)
    assert stale.status_code == 400 and stale.get_json()["provider"] == "none"
    assert path.read_bytes() == before


@pytest.mark.parametrize("contained", [True, False])
def test_single_send_rendered_composer(tmp_path, contained):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": contained})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    assert html.count('onclick="sendHomeChat()"') == 1
    assert 'onclick="sendLocalModelChat()"' not in html, "BASELINE_RED: duplicate model Send"
    assert ('id="refresh-local-model-status"' in html) == contained
    assert ('id="home-model-status"' in html) == contained
    assert ('id="saved-facts-lookup"' in html) == contained
    assert 'onclick="openDocumentIntakeFromChat()"' in html


@pytest.mark.parametrize("contained", [True, False])
def test_single_send_status_recovery_round_trip(tmp_path, monkeypatch, contained):
    """Use rendered JS and actual Flask status bodies; no provider/network calls."""
    from project_guardian.local_memory_chat import LOCAL_MODEL_ENV, LocalOllama, ChatBoundaryError

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for rendered JavaScript")
    monkeypatch.setenv(LOCAL_MODEL_ENV, "fixture-local:1")
    monkeypatch.setenv("ELYSIA_LOCAL_REVIEW_MODEL", "fixture-review:1")
    installed = None
    probes = 0

    def catalog(self):
        nonlocal probes
        probes += 1
        if installed is None:
            raise ChatBoundaryError("synthetic-private-diagnostic")
        return installed

    def forbidden(*args, **kwargs):
        pytest.fail("readiness and saved facts must not generate or contact Ollama")

    monkeypatch.setattr(LocalOllama, "installed_models", catalog)
    monkeypatch.setattr(LocalOllama, "generate", forbidden)
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    path = tmp_path / "memory.json"
    panel = _panel(_memory(path), config={"contained_startup": contained, "memory_filepath": str(path)})
    client = panel.app.test_client()
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    token = panel._dashboard_operator_token()
    if token:
        script = script.replace(token, "synthetic-token-only")
    responses = {}

    def capture(name, response):
        responses[name] = {"status": response.status_code, "body": response.get_json()}

    if contained:
        auth = _auth(panel)
        capture("offline", client.get("/api/local-model/status", headers=auth))
        installed = ["fixture-local:1", "fixture-review:1"]
        capture("ready", client.get("/api/local-model/status", headers=auth))
        installed = ["fixture-local:1"]
        capture("primaryOnly", client.get("/api/local-model/status", headers=auth))
        installed = ["fixture-review:1"]
        capture("missing", client.get("/api/local-model/status", headers=auth))
        monkeypatch.delenv(LOCAL_MODEL_ENV, raising=False)
        capture("unconfigured", client.get("/api/local-model/status", headers=auth))
        capture("denied", client.get("/api/local-model/status", headers={**auth, "X-Elysia-Token": "invalid"}))
        capture("minimal", client.get("/api/local-model/status"))
        assert probes == 4
        assert responses["offline"]["body"]["error"] == "synthetic-private-diagnostic"
        assert responses["ready"]["body"]["review_model"] == "fixture-review:1"
        assert responses["denied"]["status"] in (401, 403)
        assert client.post("/api/restricted/v1/facts", headers=auth, json={"statement": ORIGINAL}).status_code == 201
        capture("facts", client.post("/api/chat", headers=auth, json={
            "message": OTHER_WORDING, "use_local_model": False, "saved_facts_only": True,
        }))
        assert responses["facts"]["status"] == 200
        assert ORIGINAL in responses["facts"]["body"]["reply"]
        capture("noModelChat", client.post("/api/chat", headers=auth, json={
            "message": OTHER_WORDING, "use_local_model": True,
        }))
        assert responses["noModelChat"]["status"] == 503
        assert probes == 4
    fixture = json.dumps({"script": script, "contained": contained, "responses": responses,
                          "question": OTHER_WORDING})
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fixture = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const listeners = {}, calls = [];
const el = (value = '') => ({value, textContent: '', style: {}, addEventListener(name, fn) {
    listeners[name] = fn;
}});
const message = el(), result = el(), history = el(), choice = el(), mode = el();
const status = el(), refresh = el(), review = el(), detail = el();
const calculator = {checked: false}, documents = {checked: false};
const disclosure = {open: true};
const elements = {'api-chat-message': message, 'api-chat-result': result, 'chat-history': history,
    'conversation-select': choice, 'local-coordination-mode': mode,
    'local-coordination': review, 'local-coordination-detail': detail,
    'allow-labor-calculator': calculator, 'allow-documents-search': documents,
    'documents-search-folder': el('fixture-folder'), 'chat-optional-tools': disclosure,
    'learning-status': {style: {}}, 'local-model-chat-controls': el()};
if (fixture.contained) {
    elements['home-model-status'] = status;
    elements['refresh-local-model-status'] = refresh;
}
const document = {body: {setAttribute() {}}, getElementById: id => elements[id] || null,
    querySelectorAll: () => [], addEventListener: (name, fn) => {listeners[name] = fn;}};
const window = {location: {href: 'http://localhost/'}};
const context = {window, document, localStorage: {getItem: () => null},
    setTimeout() {}, setInterval() {}, console: {log() {}, error() {}},
    fetch(url, options = {}) {
        assert.ok(['/api/local-model/status','/api/chat'].includes(url), 'unexpected request: ' + url);
        return new Promise((resolve, reject) => calls.push({url, options, reject,
            reply: (status, body) => resolve({ok: status >= 200 && status < 300, status, json: async () => body}),
            malformed: () => resolve({ok: true, status: 200, json: async () => {throw Error('synthetic-private-diagnostic');}})
        }));
    }};
vm.runInNewContext(fixture.script, context);
window.refreshDocumentLibrary = () => {};
window.refreshConversations = () => {};
listeners.DOMContentLoaded();
const tick = () => new Promise(setImmediate);
function enter() {
    let handled = false;
    listeners.keydown({key: 'Enter', preventDefault() {handled = true;}});
    assert.equal(handled, true);
}
function take(url) {
    const c = calls.shift();
    assert.equal(c?.url, url);
    if (url === '/api/local-model/status') {
        assert.equal(c.options.method, 'GET');
        assert.equal(c.options.cache, 'no-store');
        assert.equal(c.options.headers['X-Elysia-Identity'], 'dashboard-operator');
        assert.equal(c.options.headers['X-Elysia-Token'], 'synthetic-token-only');
        assert.equal(c.options.body, undefined);
    } else assert.equal(c.options.method, 'POST');
    return c;
}
function respond(c, name) {
    const res = fixture.responses[name];
    c.reply(res.status, res.body);
}
function startCheck() {
    window.refreshLocalModelStatus();
    assert.match(status.textContent, /Checking/);
    assert.equal(refresh.disabled, true);
    assert.notEqual(window._localReviewAvailable, true);
    window.refreshLocalModelStatus();
    assert.equal(calls.length, 1, 'overlapping status probe');
    return take('/api/local-model/status');
}
async function checked(c, name, expected) {
    respond(c, name);
    await tick();
    assert.match(status.textContent, expected);
    assert.equal(refresh.disabled, false);
    assert.doesNotMatch(status.textContent + detail.textContent, /synthetic-private-diagnostic|fixture-local:1|fixture-review:1/);
    assert.equal(calls.length, 0, 'status unexpectedly sent another request');
}
(async () => {
    message.value = fixture.question;
    if (!fixture.contained) {
        assert.equal(calls.length, 0);
        window.refreshLocalModelStatus();
        assert.equal(calls.length, 0);
        window.sendHomeChat();
        enter();
        assert.equal(calls.length, 1, 'normal double send while busy');
        const ordinary = take('/api/chat');
        assert.deepEqual(JSON.parse(ordinary.options.body), {message: fixture.question});
        assert.equal(ordinary.options.headers['X-Elysia-Token'], undefined);
        ordinary.reply(200, {success: true, reply: 'normal'});
        await tick();
        enter();
        take('/api/chat').reply(200, {success: true, reply: 'normal again'});
        await tick();
        assert.equal(result.textContent, 'normal again');
        assert.equal(calls.length, 0);
        return;
    }
    assert.equal(calls.length, 1, 'initial contained status check');
    const initial = take('/api/local-model/status');
    window.setDocumentReviewConversation('fixture-A');
    choice.value = 'fixture-A';
    history.textContent = 'existing conversation history';
    result.textContent = 'existing receipt';
    calculator.checked = documents.checked = true;
    const unchanged = () => {
        assert.equal(message.value, fixture.question);
        assert.equal(choice.value, 'fixture-A');
        assert.equal(window._activeConversationId, 'fixture-A');
        assert.equal(history.textContent, 'existing conversation history');
    };
    await checked(initial, 'offline', /disconnected/);
    unchanged();
    assert.equal(result.textContent, 'existing receipt');
    assert.equal(calculator.checked && documents.checked, true);
    assert.equal(review.hidden, true);

    const delayed = startCheck();
    await tick();
    unchanged();
    assert.equal(result.textContent, 'existing receipt');
    assert.equal(calculator.checked && documents.checked, true);
    window.refreshLocalModelStatus();
    assert.equal(calls.length, 0, 'delayed response must not overlap');
    await checked(delayed, 'ready', /ready at last check/);
    assert.equal(review.hidden, false);
    assert.equal(window._localReviewAvailable, true);
    mode.value = 'facts';
    const pending = startCheck();
    assert.equal(review.hidden, false);
    assert.equal(mode.value, 'facts');
    assert.match(detail.textContent, /Selected review is unavailable/);
    window.sendHomeChat();
    enter();
    assert.equal(calls.length, 0, 'selected review must not become ordinary');
    assert.equal(calculator.checked && documents.checked, true);
    await checked(pending, 'primaryOnly', /ready at last check/);
    assert.equal(window._localReviewAvailable, false);
    assert.equal(mode.value, 'facts');
    window.sendHomeChat();
    assert.equal(calls.length, 0);
    await checked(startCheck(), 'missing', /not installed/);
    assert.equal(mode.value, 'facts');
    await checked(startCheck(), 'denied', /authentication denied/);
    assert.equal(mode.value, 'facts');
    await checked(startCheck(), 'minimal', /response is invalid/);
    const invalid = startCheck();
    invalid.malformed();
    await tick();
    assert.match(status.textContent, /response is invalid/);
    const failed = startCheck();
    failed.reject(Error('synthetic-private-diagnostic'));
    await tick();
    assert.match(status.textContent, /connection unavailable/);
    assert.doesNotMatch(status.textContent, /synthetic-private-diagnostic/);
    context.RESTRICTED_TOKEN = '';
    await window.refreshLocalModelStatus();
    assert.match(status.textContent, /authentication required/);
    assert.equal(refresh.disabled, false);
    assert.equal(calls.length, 0);
    context.RESTRICTED_TOKEN = 'synthetic-token-only';
    await checked(startCheck(), 'ready', /ready at last check/);
    assert.equal(mode.value, 'facts');
    unchanged();
    assert.equal(calculator.checked && documents.checked, true);

    window.sendHomeChat();
    assert.equal(calls.length, 0, 'review and grants conflict');
    calculator.checked = documents.checked = false;
    window.sendHomeChat();
    enter();
    assert.equal(calls.length, 1);
    const selected = take('/api/chat');
    assert.equal(JSON.parse(selected.options.body).coordination, 'facts');
    assert.equal(mode.value, '');
    const duringChat = startCheck();
    assert.equal(window._chatPending, true);
    assert.match(result.textContent, /Waiting for the local models/);
    await checked(duringChat, 'unconfigured', /No local model configured/);
    assert.equal(window._chatPending, true);
    assert.match(result.textContent, /Waiting for the local models/);
    selected.reply(200, {success: true, reply: 'review receipt'});
    await tick();
    assert.equal(result.textContent, 'review receipt');
    unchanged();

    // The operator may explicitly switch back to Ordinary chat after loss of
    // a review peer; a status refresh itself must not make that choice.
    await checked(startCheck(), 'ready', /ready at last check/);
    mode.value = 'draft';
    await checked(startCheck(), 'unconfigured', /No local model configured/);
    assert.equal(mode.value, 'draft');
    assert.equal(review.hidden, false);
    mode.value = '';
    window.renderLocalReviewAvailability();
    assert.equal(review.hidden, true);
    assert.equal(detail.textContent, '');

    // Ordinary Send remains backend-authoritative even after a negative check.
    calculator.checked = documents.checked = true;
    enter();
    window.sendHomeChat();
    assert.equal(calls.length, 1);
    const ordinary = take('/api/chat');
    assert.deepEqual(JSON.parse(ordinary.options.body), {
        message: fixture.question, use_local_model: true, allow_calculator: true,
        allow_documents_search: true, documents_folder: 'fixture-folder', conversation_id: 'fixture-A'
    });
    assert.equal(calculator.checked || documents.checked, false);
    respond(ordinary, 'noModelChat');
    await tick();
    assert.equal(calls.length, 0);
    assert.equal(window._chatPending, false);
    const facts = window.lookupSavedFacts();
    const lookup = take('/api/chat');
    assert.deepEqual(JSON.parse(lookup.options.body), {
        message: fixture.question, use_local_model: false, saved_facts_only: true
    });
    respond(lookup, 'facts');
    await facts;
    assert.match(result.textContent, /Saved facts \(no model\):[\s\S]*Lumenport/);
    unchanged();
    assert.equal(calls.length, 0);
})().catch(error => {process.stderr.write(String(error.stack)); process.exitCode = 1;});
"""
    result = subprocess.run([node, "-e", harness], input=fixture, capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_chat_cited_fact_inspection_rendered_controls(tmp_path):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    assert 'id="chat-history-fact-sources" hidden' in html, "BASELINE_RED: saved Chat history has no citation inspection"
    assert 'id="chat-answer-fact-sources" hidden' in html, "BASELINE_RED: current answer has no citation inspection"
    normal = _panel(_memory(tmp_path / "normal.json")).app.test_client().get("/").get_data(as_text=True)
    assert 'id="chat-history-fact-sources"' not in normal
    assert 'id="chat-answer-fact-sources"' not in normal


@pytest.mark.parametrize("handoff", [False, True])
def test_chat_cited_fact_inspection_round_trip(tmp_path, monkeypatch, handoff):
    """Actual Flask answer/history/correction responses consumed by rendered JS."""
    from project_guardian.local_memory_chat import LocalOllama
    from test_ea11a_local_chat_circuit import _save_fact, _link, _citations, FACT_FIELD, PROJECT_QUERY

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for rendered JS")
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-local:1")
    old = "Owner approved acrylic for the surface. <b>literal fixture</b>."
    new = "Owner approved polyurethane for the surface."
    captured = []
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    panel = _panel(_memory(path), config=config)
    client = panel.app.test_client()
    auth = _auth(panel)

    def generate(model, messages, *, json_mode=False):
        assert json_mode
        rows = json.loads(messages[-1]["content"])["context_bundle"]["evidence"]
        captured.append(rows)
        assert len(rows) == 1
        return json.dumps({"answer": rows[0]["highlights"][0]["text"], "citations": _citations(rows)})

    def forbidden(*args, **kwargs):
        pytest.fail("synthetic citation inspection must not reach a model transport")

    monkeypatch.setattr(LocalOllama, "generate", generate)
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    tag = _link("surface_choice", ["sealant"], project="larkspur")
    fact = _save_fact(panel, old, [tag])
    other = _save_fact(panel, "Fictional astronomer logged Saturn in the observatory.")
    route = f"/api/restricted/v1/facts/{fact}/history"
    responses = {}

    def capture(name, response, expected=200):
        assert response.status_code == expected, response.get_json()
        responses[name] = {"status": response.status_code, "body": response.get_json()}
        return response.get_json()

    before = path.read_bytes()
    first = capture("first", client.post("/api/chat", headers=auth, json={
        "message": PROJECT_QUERY, "use_local_model": True,
    }))
    old_cid = first["conversation_id"]
    assert first["reply"] == old and first["answer_sources"][0]["revision"] == 1
    capture("oldHistory", client.get("/api/conversations/" + old_cid, headers=auth))
    initial = capture("currentBefore", client.get(route, headers=auth))
    capture("freshBefore", client.get(route, headers=auth))
    other_matches = capture("otherMatches", client.post("/api/restricted/v1/facts/retrieve",
        headers=auth, json={"query": "Fictional astronomer logged Saturn in the observatory"}))
    assert other_matches["matches"][0]["fact_id"] == other
    capture("store", client.get("/api/restricted/v1/memory-store", headers=auth))
    assert initial["revisions"][0]["statement"] == old and initial["revisions"][0]["current"]
    assert path.read_bytes() == before and len(captured) == 1
    correction_body = {"statement": new, "expected_revision": 1, "expected_statement": old, FACT_FIELD: [tag]}
    capture("correction", client.post(f"/api/restricted/v1/facts/{fact}/corrections",
        headers=auth, json=correction_body))
    corrected_bytes = path.read_bytes()
    capture("conflict", client.post(f"/api/restricted/v1/facts/{fact}/corrections",
        headers=auth, json=correction_body), 409)
    assert path.read_bytes() == corrected_bytes and len(captured) == 1
    # Re-open existing store and conversation through the actual routes.
    restored = _panel(_memory(path), config=config)
    client = restored.app.test_client()
    auth = _auth(restored)
    after = path.read_bytes()
    capture("resume", client.post("/api/conversations/" + old_cid + "/resume", headers=auth))
    old_again = capture("reopenedHistory", client.get("/api/conversations/" + old_cid, headers=auth))
    assert old_again["conversation"]["messages"][-1]["content"] == old
    assert old_again["conversation"]["messages"][-1]["source_references"][0]["revision"] == "1"
    revised = capture("historyAfter", client.get(route, headers=auth))
    assert [x["statement"] for x in revised["revisions"]] == [old, new]
    assert [x["current"] for x in revised["revisions"]] == [False, True]
    assert path.read_bytes() == after and len(captured) == 1
    # A new ordinary question cites the newly current revision, not an old answer.
    second = capture("second", client.post("/api/chat", headers=auth, json={
        "message": PROJECT_QUERY, "use_local_model": True,
    }))
    fresh_cid = second["conversation_id"]
    assert old_cid != fresh_cid and second["reply"] == new
    assert second["answer_sources"][0]["revision"] == 2
    capture("freshHistory", client.get("/api/conversations/" + fresh_cid, headers=auth))
    capture("denied", client.get(route, headers={**auth, "X-Elysia-Token": "invalid"}), 401)
    capture("missing", client.get("/api/restricted/v1/facts/fact_0000000000000000/history", headers=auth), 404)
    assert path.read_bytes() == after and len(captured) == 2
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1).replace(
        restored._dashboard_operator_token(), "synthetic-token-only")
    fixture = json.dumps({"script": script, "responses": responses, "fact": fact, "route": route,
        "old": old, "new": new, "question": PROJECT_QUERY, "oldCid": old_cid, "freshCid": fresh_cid,
        "handoff": handoff, "other": other, "correctionBody": correction_body})
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const f = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const calls = [], listeners = {};
let focused = null;
class Element {
    constructor(tag = 'div') {
        this.tag = tag; this.children = []; this.value = ''; this.style = {};
        this.hidden = false; this.attributes = {}; this._text = '';
        const classes = new Set();
        this.classList = {contains: x => classes.has(x), add: x => classes.add(x), remove: x => classes.delete(x)};
    }
    set textContent(value) {
        this._text = String(value);
        this.children.forEach(c => c.parent = null);
        this.children = [];
    }
    get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
    appendChild(c) { c.parent = this; this.children.push(c); return c; }
    remove() { if (this.parent) {this.parent.children = this.parent.children.filter(x => x !== this); this.parent = null;} }
    contains(c) { return c === this || this.children.some(x => x.contains(c)); }
    addEventListener(name, fn) { listeners[name] = fn; }
    setAttribute(name, value) { this.attributes[name] = value; }
    getAttribute(name) { return this.attributes[name]; }
    removeAttribute(name) { delete this.attributes[name]; }
    focus() { focused = this; }
    set innerHTML(value) { throw Error('unsafe fixture DOM innerHTML write: ' + value); }
}
const names = ['api-chat-message', 'api-chat-result', 'chat-history', 'conversation-select',
    'chat-answer-fact-sources', 'chat-history-fact-sources', 'allow-labor-calculator',
    'allow-documents-search', 'local-coordination-mode', 'chat-optional-tools',
    'documents-search-folder', 'conversation-continuity-status',
    'chat', 'memory', 'chat-tab', 'memory-tab', 'return-to-chat-from-fact-correction',
    'restricted-fact-statement', 'restricted-fact-query', 'restricted-fact-correction',
    'restricted-fact-id', 'restricted-fact-selected-statement', 'restricted-fact-matches',
    'restricted-fact-history', 'restricted-fact-status', 'restricted-memory-store',
    'save-restricted-fact', 'correct-restricted-fact',
    ...['save','correct'].flatMap(mode => ['concept','aliases','project','approve','clear','review-status']
        .map(field => 'restricted-fact-' + mode + '-' + field))];
const elements = Object.fromEntries(names.map(id => [id, new Element()]));
for (const tab of ['chat','memory']) {
    elements[tab].classList.add('tab-content');
    elements[tab+'-tab'].classList.add('tab');
    elements[tab+'-tab'].setAttribute('aria-controls',tab);
}
elements.chat.classList.add('active');
elements['chat-tab'].classList.add('active');
elements['return-to-chat-from-fact-correction'].hidden = true;
const message = elements['api-chat-message'], result = elements['api-chat-result'];
const answer = elements['chat-answer-fact-sources'], history = elements['chat-history-fact-sources'];
const selected = elements['conversation-select'];
const calc = elements['allow-labor-calculator'], docs = elements['allow-documents-search'];
const disclosure = elements['chat-optional-tools'];
disclosure.open = true;
message.value = f.question;
const document = {
    body: {setAttribute() {}}, createElement: tag => new Element(tag),
    getElementById: id => elements[id] || null, querySelectorAll: selector => selector === '.tab-content'
        ? [elements.chat,elements.memory] : selector === '.tab' ? [elements['chat-tab'],elements['memory-tab']] : [],
    addEventListener: (name, fn) => { listeners[name] = fn; }
};
const window = {location: {href: 'http://localhost/'}};
const context = {window, document, console: {log(){}, error(){}},
    localStorage:{getItem:()=>null}, setInterval(){}, setTimeout(){},
    fetch(url, options = {}) {
        assert.ok(url === f.route || url === '/api/chat' ||
            url.startsWith('/api/conversations/') || url === '/api/restricted/v1/facts/retrieve' ||
            url === '/api/restricted/v1/memory-store' || url === '/api/restricted/v1/facts/' + f.fact + '/corrections',
            'unexpected request ' + url);
        return new Promise((resolve, reject) => calls.push({url, options, reject,
            reply(status, body) {resolve({ok:status >= 200 && status < 300, status, json:async()=>body, text:async()=>JSON.stringify(body)});},
            malformed() {resolve({ok:true,status:200,json:async()=>{throw Error('private diagnostic');}});}
        }));
    }};
vm.runInNewContext(f.script, context);
window.refreshConversations = () => {};
window.loadTaskStatePanel = () => {};
window.setDocumentReviewConversation(null);
const tick = () => new Promise(setImmediate);
function take(url, method = 'GET') {
    const c = calls.shift();
    assert.equal(c?.url, url);
    assert.equal(c.options.method || 'GET', method);
    assert.equal(c.options.headers['X-Elysia-Token'], 'synthetic-token-only');
    assert.equal(c.options.headers['X-Elysia-Identity'], 'dashboard-operator');
    if (url === f.route) {
        if (c.options.cache !== undefined) assert.equal(c.options.cache, 'no-store');
        assert.equal(c.options.body, undefined);
    }
    return c;
}
function respond(c, name) {
    const r = f.responses[name]; c.reply(r.status, r.body);
}
function buttons(root) { return root.children.flatMap(x => x.tag === 'button' ? [x] : buttons(x)); }
function inspect(root, revision) {
    const b = buttons(root).find(b => b.textContent === 'Inspect ' + f.fact + ' · revision ' + revision);
    assert.ok(b, 'missing inspection action ' + revision);
    b.onclick();
    return b;
}
function sourcePanel(root) { return root.children.at(-1); }
function close(root) {
    const b = buttons(root).find(b=>b.textContent === 'Close source');
    assert.ok(b); b.onclick();
}
function unchanged(draft, cid, receipt, grants) {
    assert.equal(message.value, draft);
    assert.equal(window._activeConversationId, cid);
    assert.equal(selected.value, cid);
    assert.equal(result.textContent, receipt);
    assert.deepEqual([!!calc.checked, !!docs.checked], grants);
}
(async()=>{
    window.sendHomeChat();
    const send = take('/api/chat','POST');
    assert.equal(JSON.parse(send.options.body).message, f.question);
    respond(send, 'first');
    await tick();
    respond(take('/api/conversations/' + f.oldCid), 'oldHistory');
    await tick();
    assert.equal(calls.length, 0, 'render must not read fact history automatically');
    assert.match(result.textContent, /Evidence supplied: 1 item/);
    assert.match(result.textContent, /Cited source: fact_/);
    assert.equal(buttons(answer).length, 1);
    assert.equal(buttons(history).length, 1);
    message.value = 'unsent synthetic draft';
    calc.checked = docs.checked = true;
    const receipt = result.textContent;
    const b = inspect(answer, 1);
    const read = take(f.route);
    b.onclick();
    assert.equal(calls.length, 0, 'duplicate click while open must not refetch');
    respond(read, 'currentBefore');
    await tick();
    assert.match(sourcePanel(answer).textContent, /Current as of this read/);
    assert.ok(sourcePanel(answer).textContent.includes(f.old));
    assert.ok(sourcePanel(answer).children.some(x => x.tag === 'p' && x.textContent === f.old));
    assert.equal(sourcePanel(answer).children.some(x=>x.tag === 'b'), false);
    unchanged('unsent synthetic draft', f.oldCid, receipt, [true,true]);
    if (f.handoff) {
        const field = name => elements['restricted-fact-' + name];
        const correction = field('correction'), save = field('statement');
        const returnButton = elements['return-to-chat-from-fact-correction'];
        const action = () => {
            const button = buttons(answer).find(x=>x.textContent === 'Review correction in Memory' && !x.hidden);
            assert.ok(button,'current fact must offer handoff');
            return button;
        };
        const notice = () => sourcePanel(answer).children.at(-1).textContent;
        const home = () => assert.ok(elements.chat.classList.contains('active'));
        const memory = () => assert.ok(elements.memory.classList.contains('active'));
        const clearCorrection = () => { correction.value=''; window.clearRestrictedFactApproval('correct'); };
        const openCurrent = async () => {
            close(answer); inspect(answer,1);
            const read=take(f.route); assert.equal(read.options.cache,'no-store');
            respond(read,'currentBefore'); await tick();
        };
        const startHandoff = () => {
            action().onclick();
            const read=take(f.route);
            assert.equal(read.options.cache,'no-store');
            assert.equal(read.options.body,undefined);
            return read;
        };
        const recover = async (name,pattern) => {
            const read = startHandoff();
            respond(read,name); await tick();
            home(); assert.match(notice(),pattern);
        };
        // Normal Memory retrieval establishes another selection. Save form may
        // hold an unrelated valid draft/approval; handoff must not disturb it.
        field('query').value='Fictional astronomer logged Saturn in the observatory';
        window.retrieveRestrictedFacts();
        respond(take('/api/restricted/v1/facts/retrieve','POST'),'otherMatches'); await tick();
        assert.equal(window._restrictedFactId,f.other);
        save.value='A separate unsaved synthetic statement.';
        field('save-concept').value='unrelated_choice';
        field('save-aliases').value='unrelated phrase';
        field('save-approve').checked=true;
        window.reviewRestrictedFactAssociation('save');
        const saveApproval=JSON.stringify(window._restrictedFactApprovals.save);
        assert.ok(saveApproval);
        const saveUnchanged = () => {
            assert.equal(save.value,'A separate unsaved synthetic statement.');
            assert.equal(field('save-concept').value,'unrelated_choice');
            assert.equal(field('save-aliases').value,'unrelated phrase');
            assert.equal(field('save-approve').checked,true);
            assert.equal(JSON.stringify(window._restrictedFactApprovals.save),saveApproval);
        };
        correction.value='Do not overwrite this other draft';
        action().onclick(); home(); assert.match(notice(),/unfinished correction/);
        assert.equal(correction.value,'Do not overwrite this other draft');
        assert.equal(calls.length,0);
        clearCorrection();
        for (const name of ['correct-concept','correct-aliases','correct-project']) {
            field(name).value='retained association';
            action().onclick(); assert.match(notice(),/unfinished correction/);
            assert.equal(field(name).value,'retained association'); assert.equal(calls.length,0);
            clearCorrection();
        }
        field('correct-approve').checked=true;
        action().onclick(); assert.match(notice(),/unfinished correction/); assert.equal(calls.length,0);
        clearCorrection();
        for (const flag of ['_restrictedSavePending','_restrictedCorrectPending','_chatPending']) {
            window[flag]=true; action().onclick(); assert.match(notice(),/busy/);
            assert.equal(calls.length,0); window[flag]=false;
        }
        await recover('denied',/authentication denied/);
        const badRead=startHandoff(); badRead.malformed(); await tick();
        assert.match(notice(),/response is invalid/); home();
        const ambiguous=startHandoff();
        const dup=structuredClone(f.responses.currentBefore.body);
        dup.revisions.push(dup.revisions[0]); ambiguous.reply(200,dup); await tick();
        assert.match(notice(),/response is invalid/); home();
        const network=startHandoff(); network.reject(Error('private diagnostic')); await tick();
        assert.match(notice(),/unavailable/); assert.doesNotMatch(notice(),/private diagnostic/);
        const formRace=startHandoff(); correction.value='typed while waiting';
        respond(formRace,'freshBefore'); await tick();
        assert.match(notice(),/unfinished correction/); assert.equal(correction.value,'typed while waiting');
        clearCorrection();
        const selectionRace=startHandoff();
        window.retrieveRestrictedFacts();
        const newer=take('/api/restricted/v1/facts/retrieve','POST');
        respond(selectionRace,'freshBefore'); await tick();
        assert.match(notice(),/Memory selection changed/); home();
        respond(newer,'otherMatches'); await tick();
        const tabRace=startHandoff();
        window.showTab('memory'); respond(take('/api/restricted/v1/memory-store'),'store'); await tick();
        window.showTab('chat');
        respond(tabRace,'freshBefore'); await tick();
        assert.match(notice(),/navigation or Memory selection changed/); home();
        const closeRace=startHandoff();
        await openCurrent();
        respond(closeRace,'freshBefore'); await tick();
        home(); assert.equal(window._restrictedFactId,f.other);
        const crossRace=startHandoff();
        selected.value=f.freshCid; listeners.change();
        respond(crossRace,'freshBefore'); await tick();
        home(); assert.equal(window._restrictedFactId,f.other);
        selected.value=f.oldCid;
        inspect(answer,1); respond(take(f.route),'currentBefore'); await tick();
        const stale=startHandoff();
        respond(stale,'historyAfter'); await tick();
        assert.match(notice(),/no longer the exact current statement/); home();
        assert.equal(window._restrictedFactId,f.other);
        assert.equal(buttons(answer).some(x=>x.textContent==='Review correction in Memory' && !x.hidden),false);
        await openCurrent();
        // Same revision but a different statement cannot be handed off.
        const changed=startHandoff();
        const different=structuredClone(f.responses.currentBefore.body);
        different.revisions[0].statement='Different valid-looking statement.';
        changed.reply(200,different); await tick();
        assert.match(notice(),/no longer the exact current statement/); home();
        await openCurrent();
        // Older outstanding Memory retrieval is explicitly fenced on success.
        window.retrieveRestrictedFacts();
        const preceding=take('/api/restricted/v1/facts/retrieve','POST');
        const confirmed=startHandoff();
        action().onclick(); assert.equal(calls.length,0,'duplicate handoff while pending');
        respond(confirmed,'freshBefore'); await tick();
        respond(take('/api/restricted/v1/memory-store'),'store'); await tick();
        memory(); assert.equal(window._restrictedFactId,f.fact);
        assert.equal(window._restrictedFactRevision,1);
        assert.equal(window._restrictedFactStatement,f.old);
        assert.equal(field('selected-statement').textContent,f.old);
        assert.equal(correction.value,''); assert.equal(focused,correction);
        assert.equal(returnButton.hidden,false);
        assert.equal(window._restrictedFactApprovals.correct,undefined);
        assert.match(field('status').textContent,/No change has been made/);
        saveUnchanged(); unchanged('unsent synthetic draft',f.oldCid,receipt,[true,true]);
        respond(preceding,'otherMatches'); await tick();
        assert.equal(window._restrictedFactId,f.fact);
        assert.equal(calls.length,0,'handoff itself must not write');
        // Even the same selected revision must not reuse a pending replacement.
        correction.value='same selection draft';
        window.returnToChatFromFactCorrection(); home();
        action().onclick(); assert.match(notice(),/unfinished correction/);
        assert.equal(correction.value,'same selection draft'); assert.equal(calls.length,0);
        clearCorrection();
        respond(startHandoff(),'freshBefore'); await tick();
        respond(take('/api/restricted/v1/memory-store'),'store'); await tick();
        memory();

        function authorCorrection() {
            correction.value=f.new;
            field('correct-concept').value='surface_choice';
            field('correct-aliases').value='sealant';
            field('correct-project').value='larkspur';
            field('correct-approve').checked=true;
            window.reviewRestrictedFactAssociation('correct');
            assert.ok(window._restrictedFactApprovals.correct);
            window.correctRestrictedFact();
            const write=take('/api/restricted/v1/facts/'+f.fact+'/corrections','POST');
            assert.deepEqual(JSON.parse(write.options.body),f.correctionBody);
            return write;
        }
        // Alternative branch: backend has meanwhile changed r1. Existing
        // explicit writer's conditional conflict must retain the operator draft.
        respond(authorCorrection(),'conflict'); await tick();
        assert.equal(correction.value,f.new); assert.equal(window._restrictedFactId,'');
        assert.equal(field('correct-approve').checked,false);
        assert.equal(calls.length,0);
        saveUnchanged();
        returnButton.onclick = window.returnToChatFromFactCorrection;
        returnButton.onclick(); home(); assert.equal(focused,message);
        // Same fact with unfinished replacement/association still cannot be selected.
        action().onclick(); assert.match(notice(),/unfinished correction/); assert.equal(calls.length,0);
        clearCorrection();
        // Reset to the pre-correction snapshot for the success branch.
        respond(startHandoff(),'freshBefore'); await tick();
        respond(take('/api/restricted/v1/memory-store'),'store'); await tick();
        memory();
        respond(authorCorrection(),'correction'); await tick();
        const writtenHistory=take(f.route); respond(writtenHistory,'historyAfter'); await tick();
        assert.equal(window._restrictedFactRevision,2);
        assert.equal(correction.value,''); assert.equal(field('correct-approve').checked,false);
        assert.equal(window._restrictedFactApprovals.correct,undefined);
        saveUnchanged();
        window.returnToChatFromFactCorrection(); home(); assert.equal(focused,message);
        unchanged('unsent synthetic draft',f.oldCid,receipt,[true,true]);
        assert.equal(calls.length,0,'return must not rerun Chat');
    }
    close(answer);
    inspect(answer,1);
    const late = take(f.route);
    close(answer);
    inspect(answer,1);
    const reopened = take(f.route);
    respond(late,'currentBefore');
    await tick();
    assert.match(sourcePanel(answer).textContent,/Reading cited/);
    respond(reopened,'historyAfter');
    await tick();
    assert.match(sourcePanel(answer).textContent,/Historical \(not current\)/);
    assert.equal(buttons(answer).some(x=>x.textContent==='Review correction in Memory'),false);
    assert.ok(sourcePanel(answer).textContent.includes(f.old));
    assert.ok(!sourcePanel(answer).textContent.includes(f.new));
    assert.doesNotMatch(sourcePanel(answer).textContent,/previous_statement|memory_store|dashboard-operator/);

    // Same-conversation reopen cancels outstanding inspection and restores exact old reference.
    close(answer);
    inspect(history,1);
    const stale = take(f.route);
    window.resumeSelectedConversation();
    respond(take('/api/conversations/' + f.oldCid + '/resume','POST'),'resume');
    await tick();
    respond(take('/api/conversations/' + f.oldCid),'reopenedHistory');
    await tick();
    respond(stale,'currentBefore');
    await tick();
    assert.equal(answer.hidden,true);
    assert.equal(buttons(history).length,1);
    inspect(history,1);
    respond(take(f.route),'historyAfter');
    await tick();
    assert.match(sourcePanel(history).textContent,/Historical \(not current\)/);
    assert.ok(sourcePanel(history).textContent.includes(f.old));
    assert.ok(!sourcePanel(history).textContent.includes(f.new));
    close(history);

    // If the selection changes before a resume, old reads cannot populate a later view.
    inspect(history,1);
    const cross = take(f.route);
    selected.value = f.freshCid;
    listeners.change();
    respond(cross,'historyAfter');
    await tick();
    assert.equal(buttons(history).length,1);
    inspect(history,1);
    assert.equal(calls.length,0);
    // New actual ordinary reply; previous-history inspection may not populate it.
    selected.value = f.oldCid;
    inspect(history,1);
    const beforeSend = take(f.route);
    window.setDocumentReviewConversation(null);
    selected.value = '';
    message.value = f.question;
    window.sendHomeChat();
    respond(take('/api/chat','POST'),'second');
    await tick();
    respond(take('/api/conversations/' + f.freshCid),'freshHistory');
    await tick();
    respond(beforeSend,'historyAfter');
    await tick();
    assert.equal(buttons(answer).length,1);
    assert.equal(calls.length,0);
    assert.ok(result.textContent.includes(f.new));
    inspect(answer,2);
    respond(take(f.route),'historyAfter');
    await tick();
    assert.match(sourcePanel(answer).textContent,/Current as of this read/);
    assert.ok(sourcePanel(answer).textContent.includes(f.new));
    assert.ok(!sourcePanel(answer).textContent.includes(f.old));
    close(answer);

    // Each retry is explicit; no raw diagnostics, no substitution.
    for (const [name, pattern] of [['denied',/authentication denied/], ['missing',/not found/],
        ['currentBefore',/Exact cited revision not found/]]) {
        inspect(answer,2); respond(take(f.route),name); await tick();
        assert.match(sourcePanel(answer).textContent,pattern);
        assert.ok(!sourcePanel(answer).textContent.includes(f.old));
        assert.ok(!sourcePanel(answer).textContent.includes(f.new));
        close(answer);
    }
    inspect(answer,2); take(f.route).malformed(); await tick();
    assert.match(sourcePanel(answer).textContent,/response is invalid/); close(answer);
    inspect(answer,2); take(f.route).reject(Error('private diagnostic')); await tick();
    assert.match(sourcePanel(answer).textContent,/unavailable/);
    assert.doesNotMatch(sourcePanel(answer).textContent,/private diagnostic/); close(answer);
    inspect(answer,2);
    const bad = structuredClone(f.responses.historyAfter.body);
    bad.revisions.push(bad.revisions[1]);
    take(f.route).reply(200,bad);
    await tick();
    assert.match(sourcePanel(answer).textContent,/response is invalid/); close(answer);

    // Only structured cited facts, never merely supplied evidence or documents.
    const valid = f.responses.second.body.answer_sources[0];
    const doc = {source_id:'doc_'+'a'.repeat(64),chunk_id:'doc_'+'a'.repeat(64)+':document-v1:0',
        revision:1, filename:'fixture.txt', page:1};
    window.renderChatFactSources('chat-answer-fact-sources',[valid, {...valid,revision:'2'}, doc,
        {...valid,revision:'02'}, {...valid,revision:0}, {...valid,revision:2.5},
        {...valid,source_id:f.fact+'\n'}, {...valid,chunk_id:'different'}]);
    assert.equal(buttons(answer).length,1);
    // A subsequent ordinary send in the SAME conversation supersedes a
    // pending inspection, and a document citation retains its full label.
    inspect(answer,2);
    const superseded = take(f.route);
    message.value = 'next explicit message';
    window.sendHomeChat();
    const next = take('/api/chat','POST');
    assert.equal(JSON.parse(next.options.body).conversation_id,f.freshCid);
    next.reply(200,{success:true,reply:'document response',evidence_supplied:[valid,doc],answer_sources:[doc]});
    await tick();
    respond(superseded,'historyAfter');
    await tick();
    assert.match(result.textContent,/Evidence supplied: 2 item/);
    assert.ok(result.textContent.includes('Cited source: fixture.txt · revision 1 · page/location 1 · '+doc.chunk_id));
    assert.ok(!result.textContent.includes(f.fact));
    assert.equal(answer.hidden,true);
    assert.equal(window._chatFactInspection,null);
    assert.equal(calls.length,0);
})().catch(e => {process.stderr.write(String(e.stack)); process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", harness], input=fixture, capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_chat_fact_correction_handoff_rendered_controls(tmp_path):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    assert 'Review correction in Memory' in html, "BASELINE_RED: inspected citation lacks direct correction handoff"
    assert 'id="return-to-chat-from-fact-correction" hidden' in html
    normal = _panel(_memory(tmp_path / "normal.json")).app.test_client().get("/").get_data(as_text=True)
    assert 'id="return-to-chat-from-fact-correction"' not in normal


def test_saved_fact_lookup_review_controls_rendered(tmp_path):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    assert "Inspect retrieved saved statements (read-only; no model)" in html, (
        "BASELINE_RED: no-model saved-fact results lack structured review controls"
    )


@pytest.mark.parametrize("approved_lookup", [False, True])
def test_no_model_saved_fact_review_continuity_round_trip(tmp_path, monkeypatch, approved_lookup):
    """Actual no-model Flask receipts through rendered lookup/inspection/correction JS."""
    from project_guardian.local_memory_chat import LOCAL_MODEL_ENV, LocalOllama
    from test_ea11a_local_chat_circuit import _save_fact, _link, FACT_FIELD

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for rendered JS")
    monkeypatch.delenv(LOCAL_MODEL_ENV, raising=False)
    model_calls = []
    conversation_calls = []

    def forbid_model(*args, **kwargs):
        model_calls.append("unexpected")
        pytest.fail("no-model review must not invoke a model")

    def forbid_conversation(*args, **kwargs):
        conversation_calls.append("unexpected")
        pytest.fail("no-model review must not access the conversation/task store")

    monkeypatch.setattr(LocalOllama, "generate", forbid_model)
    monkeypatch.setattr(LocalOllama, "_request", forbid_model)
    old = ORIGINAL + " <b>literal fixture</b>"
    new = CORRECTED
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    alias = "nautical capital" if approved_lookup else "harbor city"
    question = "Which nautical capital?" if approved_lookup else OTHER_WORDING
    tag = _link("harbor_choice", [alias], project="veridia")
    panel = _panel(_memory(path), config=config)
    panel.orchestrator.ask_ai = forbid_model
    monkeypatch.setattr(panel, "_conversation_store", forbid_conversation)
    client = panel.app.test_client()
    auth = _auth(panel)
    fact = _save_fact(panel, old, [tag])
    unrelated = _save_fact(panel, "Fictional astronomer logged Saturn in the observatory.")
    route = f"/api/restricted/v1/facts/{fact}/history"
    unrelated_route = f"/api/restricted/v1/facts/{unrelated}/history"
    lookup = {"message": question, "use_local_model": False, "saved_facts_only": True}
    responses = {}

    def capture(name, response, expected=200):
        assert response.status_code == expected, response.get_json()
        responses[name] = {"status": response.status_code, "body": response.get_json()}
        return response.get_json()

    before = path.read_bytes()
    # Existing ordinary Send is unavailable; no-model lookup is deliberate.
    capture("ordinaryUnavailable", client.post("/api/chat", headers=auth,
        json={"message": question, "use_local_model": True}), 503)
    first = capture("first", client.post("/api/chat", headers=auth, json=lookup))
    assert [(x["fact_id"], x["revision"], x["statement"], x["current"]) for x in first["matches"]] == [
        (fact, 1, old, True)]
    assert not first.get("conversation_id") and not first.get("tools_executed")
    capture("currentBefore", client.get(route, headers=auth))
    prior_unrelated = capture("unrelatedBefore", client.get(unrelated_route, headers=auth))["revisions"]
    capture("freshBefore", client.get(route, headers=auth))
    capture("store", client.get("/api/restricted/v1/memory-store", headers=auth))
    capture("deniedLookup", client.post("/api/chat", json=lookup), 401)
    capture("noMatches", client.post("/api/chat", headers=auth,
        json={**lookup, "message": "ultraviolet mandolin"}))
    assert responses["noMatches"]["body"]["matches"] == []
    capture("clarify", client.post("/api/chat", headers=auth,
        json={**lookup, "message": "nautical capital for project unknown"}))
    assert responses["clarify"]["body"]["matches"] == []
    assert responses["clarify"]["body"].get("clarification") == "specify_project"
    assert path.read_bytes() == before
    body = {"statement": new, "expected_revision": 1, "expected_statement": old, FACT_FIELD: [tag]}
    capture("corrected", client.post(f"/api/restricted/v1/facts/{fact}/corrections", headers=auth, json=body))
    corrected_bytes = path.read_bytes()
    capture("conflict", client.post(f"/api/restricted/v1/facts/{fact}/corrections", headers=auth, json=body), 409)
    assert path.read_bytes() == corrected_bytes

    # Fresh panel over the persisted store, still no model and no conversation access.
    restored = _panel(_memory(path), config=config)
    restored.orchestrator.ask_ai = forbid_model
    monkeypatch.setattr(restored, "_conversation_store", forbid_conversation)
    client = restored.app.test_client()
    auth = _auth(restored)
    second = capture("second", client.post("/api/chat", headers=auth, json=lookup))
    assert [(x["fact_id"], x["revision"], x["statement"], x["current"]) for x in second["matches"]] == [
        (fact, 2, new, True)]
    past = capture("historyAfter", client.get(route, headers=auth))
    assert [(x["revision"], x["statement"], x["current"]) for x in past["revisions"]] == [
        (1, old, False), (2, new, True)]
    assert client.get(unrelated_route, headers=auth).get_json()["revisions"] == prior_unrelated
    capture("deniedHistory", client.get(route, headers={**auth, "X-Elysia-Token": "wrong"}), 401)
    capture("missingHistory", client.get("/api/restricted/v1/facts/fact_0000000000000000/history", headers=auth), 404)
    assert path.read_bytes() == corrected_bytes and not model_calls and not conversation_calls
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1).replace(
        restored._dashboard_operator_token(), "synthetic-token-only")
    fixture = json.dumps({"script": script, "responses": responses, "fact": fact,
        "route": route, "old": old, "new": new, "question": question, "correctionBody": body, "alias": alias, "approvedLookup": approved_lookup})
    harness = r"""
const assert = require('node:assert/strict'), vm = require('node:vm');
const f = JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const calls = [], listeners = {};
let focused;
class Element {
    constructor(tag='div') {
        this.tag=tag; this.children=[]; this.value=''; this.style={}; this.hidden=false;
        this.attributes={}; this._text=''; const c=new Set();
        this.classList={contains:x=>c.has(x),add:x=>c.add(x),remove:x=>c.delete(x)};
    }
    set textContent(v) { this._text=String(v); this.children.forEach(c=>c.parent=null); this.children=[]; }
    get textContent() {return this._text+this.children.map(c=>c.textContent).join('');}
    appendChild(c) {c.parent=this;this.children.push(c);return c;}
    contains(c) {return c===this||this.children.some(x=>x.contains(c));}
    remove() {if(this.parent){this.parent.children=this.parent.children.filter(x=>x!==this);this.parent=null;}}
    addEventListener(name,fn) {listeners[name]=fn;}
    setAttribute(name,v) {this.attributes[name]=v;}
    getAttribute(name) {return this.attributes[name];}
    removeAttribute(name) {delete this.attributes[name];}
    focus() {focused=this;}
    set innerHTML(v) {throw Error('unsafe DOM HTML write');}
}
const names=['api-chat-message','api-chat-result','chat-history','conversation-select','chat-answer-fact-sources',
    'chat-history-fact-sources','allow-labor-calculator','allow-documents-search','local-coordination-mode',
    'chat-optional-tools','documents-search-folder','conversation-continuity-status',
    'chat','memory','chat-tab','memory-tab','return-to-chat-from-fact-correction',
    'restricted-fact-statement','restricted-fact-query','restricted-fact-correction','restricted-fact-id',
    'restricted-fact-selected-statement','restricted-fact-matches','restricted-fact-history','restricted-fact-status',
    'restricted-memory-store','save-restricted-fact','correct-restricted-fact',
    ...['save','correct'].flatMap(mode=>['concept','aliases','project','approve','clear','review-status']
        .map(k=>'restricted-fact-'+mode+'-'+k))];
const elements=Object.fromEntries(names.map(k=>[k,new Element()]));
const field=k=>elements['restricted-fact-'+k], answer=elements['chat-answer-fact-sources'],
    result=elements['api-chat-result'], msg=elements['api-chat-message'], choice=elements['conversation-select'],
    calc=elements['allow-labor-calculator'], docs=elements['allow-documents-search'],
    review=elements['local-coordination-mode'];
for(const tab of ['chat','memory']){
    elements[tab].classList.add('tab-content');elements[tab+'-tab'].classList.add('tab');
    elements[tab+'-tab'].setAttribute('aria-controls',tab);
}
elements.chat.classList.add('active');elements['chat-tab'].classList.add('active');
elements['return-to-chat-from-fact-correction'].hidden=true;
elements['chat-optional-tools'].open=true;
const document={
    body:{setAttribute(){}},createElement:t=>new Element(t),getElementById:k=>elements[k]||null,
    querySelectorAll:s=>s==='.tab-content'?[elements.chat,elements.memory]:
        s==='.tab'?[elements['chat-tab'],elements['memory-tab']]:[],
    addEventListener:(n,fn)=>{listeners[n]=fn;}
};
const window={location:{href:'http://localhost/'}};
const context={window,document,console:{log(){},error(){}},localStorage:{getItem:()=>null},
    setInterval(){},setTimeout(){},fetch(url,opts={}){
        assert.ok(['/api/chat',f.route,'/api/restricted/v1/memory-store',
            '/api/restricted/v1/facts/'+f.fact+'/corrections'].includes(url),'unexpected request '+url);
        return new Promise((resolve,reject)=>calls.push({url,opts,reject,
            reply(status,body){resolve({status,ok:status>=200&&status<300,json:async()=>body,text:async()=>JSON.stringify(body)});},
            invalid(){resolve({status:200,ok:true,json:async()=>{throw Error('private diagnostic');}});}
        }));
    }};
vm.runInNewContext(f.script,context);
window.setDocumentReviewConversation(null);
const tick=()=>new Promise(setImmediate);
function take(url,method='GET'){
    const c=calls.shift();assert.equal(c?.url,url);assert.equal(c.opts.method||'GET',method);
    assert.equal(c.opts.headers['X-Elysia-Identity'],'dashboard-operator');
    assert.equal(c.opts.headers['X-Elysia-Token'],'synthetic-token-only');
    return c;
}
function respond(c,key){const r=f.responses[key];c.reply(r.status,r.body);}
function beginLookup(){
    const pending=window.lookupSavedFacts(),req=take('/api/chat','POST');
    assert.deepEqual(JSON.parse(req.opts.body),{message:msg.value,use_local_model:false,saved_facts_only:true});
    return {pending,req};
}
async function lookup(key){const x=beginLookup();respond(x.req,key);await x.pending;}
function buttons(root){return root.children.flatMap(c=>c.tag==='button'?[c]:buttons(c));}
function inspect(revision){
    const b=buttons(answer).find(x=>x.textContent==='Inspect '+f.fact+' · revision '+revision);
    assert.ok(b);b.onclick();const r=take(f.route);assert.equal(r.opts.cache,'no-store');assert.equal(r.opts.body,undefined);
    return r;
}
function panel(){return answer.children.at(-1);}
function close(){buttons(answer).find(b=>b.textContent==='Close source').onclick();}
function action(){return buttons(answer).find(b=>b.textContent==='Review correction in Memory'&&!b.hidden);}
function startHandoff(){const b=action();assert.ok(b);b.onclick();const r=take(f.route);
    assert.equal(r.opts.cache,'no-store');assert.equal(r.opts.body,undefined);return r;}
function noControls(){assert.equal(answer.hidden,true);assert.equal(buttons(answer).length,0);}
function home(){assert.ok(elements.chat.classList.contains('active'));}
function memory(){assert.ok(elements.memory.classList.contains('active'));}
function notice(){return panel().children.at(-1).textContent;}
(async()=>{
    // Initial ordinary no-conversation use; explicit lookup revokes one-turn grants.
    msg.value=f.question;calc.checked=docs.checked=true;review.value='facts';
    const first=beginLookup();window.lookupSavedFacts();window.sendHomeChat();
    assert.equal(calls.length,0,'busy lookup must not send again');
    respond(first.req,'first');await first.pending;
    assert.equal(window._activeConversationId,null);assert.equal(choice.value,'');
    assert.equal(calc.checked||docs.checked,false);assert.equal(review.value,'');
    assert.match(result.textContent,/Retrieved saved statements/);
    if(f.approvedLookup) assert.match(result.textContent,/Approved association/);assert.ok(result.textContent.includes(f.old));
    assert.doesNotMatch(result.textContent,/Cited source|memory_store|previous_statement|dashboard-operator/);
    assert.match(answer.textContent,/Inspect retrieved saved statements/);
    assert.equal(buttons(answer).length,1);assert.equal(calls.length,0,'no automatic history read');
    const oldReceipt=result.textContent;
    msg.value='unsent draft after lookup';calc.checked=docs.checked=true;
    const initial=inspect(1);respond(initial,'currentBefore');await tick();
    assert.match(panel().textContent,/retrieved revision 1/);assert.match(panel().textContent,/Current as of this read/);
    assert.ok(panel().children.some(x=>x.tag==='p'&&x.textContent===f.old));assert.ok(action());
    assert.equal(panel().children.some(x=>x.tag==='b'),false);
    field('correction').value='existing unfinished replacement';
    action().onclick();assert.match(notice(),/unfinished correction/);assert.equal(calls.length,0);
    field('correction').value='';field('correct-concept').value='unfinished association';
    action().onclick();assert.match(notice(),/unfinished correction/);assert.equal(calls.length,0);
    window.clearRestrictedFactApproval('correct');
    window._restrictedCorrectPending=true;action().onclick();assert.match(notice(),/busy/);
    window._restrictedCorrectPending=false;assert.equal(calls.length,0);
    field('statement').value='Independent unsaved fact';
    const denied=startHandoff();respond(denied,'deniedHistory');await tick();
    assert.match(notice(),/authentication denied/);home();
    const confirm=startHandoff();respond(confirm,'freshBefore');await tick();
    respond(take('/api/restricted/v1/memory-store'),'store');await tick();
    memory();assert.equal(window._restrictedFactId,f.fact);assert.equal(window._restrictedFactRevision,1);
    assert.equal(window._restrictedFactStatement,f.old);assert.equal(field('correction').value,'');
    assert.equal(focused,field('correction'));assert.equal(field('statement').value,'Independent unsaved fact');
    assert.equal(window._restrictedFactApprovals.correct,undefined);assert.equal(calls.length,0);
    // Sole write: explicit existing conditional correction with fresh association review.
    field('correction').value=f.new;field('correct-concept').value='harbor_choice';
    field('correct-aliases').value=f.alias;field('correct-project').value='veridia';
    field('correct-approve').checked=true;window.reviewRestrictedFactAssociation('correct');
    window.correctRestrictedFact();
    const write=take('/api/restricted/v1/facts/'+f.fact+'/corrections','POST');
    assert.deepEqual(JSON.parse(write.opts.body),f.correctionBody);
    respond(write,'corrected');await tick();
    respond(take(f.route),'historyAfter');await tick();
    assert.equal(window._restrictedFactRevision,2);assert.equal(field('correction').value,'');
    window.returnToChatFromFactCorrection();home();
    assert.equal(focused,msg);assert.equal(msg.value,'unsent draft after lookup');
    assert.equal(result.textContent,oldReceipt);assert.equal(window._activeConversationId,null);
    assert.equal(calc.checked&&docs.checked,true);assert.equal(calls.length,0,'return must not rerun');
    close();respond(inspect(1),'historyAfter');await tick();
    assert.match(panel().textContent,/Historical \(not current\)/);
    assert.ok(panel().textContent.includes(f.old));assert.ok(!panel().textContent.includes(f.new));
    assert.equal(action(),undefined);close();

    // Persisted fresh lookup with model still unavailable, exact r2 current.
    msg.value=f.question;await lookup('second');assert.ok(result.textContent.includes(f.new));
    assert.ok(!result.textContent.includes(f.old));assert.equal(buttons(answer).length,1);
    respond(inspect(2),'historyAfter');await tick();assert.match(panel().textContent,/Current as of this read/);close();
    const missing=inspect(2);respond(missing,'missingHistory');await tick();
    assert.match(panel().textContent,/not found/);assert.equal(action(),undefined);close();
    const wrongText=inspect(2), altered=structuredClone(f.responses.historyAfter.body);
    altered.revisions[1].statement='Another valid-looking statement.';
    wrongText.reply(200,altered);await tick();assert.match(panel().textContent,/no longer matches/);
    assert.equal(action(),undefined);close();
    respond(inspect(2),'currentBefore');await tick();assert.match(panel().textContent,/Exact retrieved revision not found/);close();

    // Ignore reply, previous statements and metadata even on valid responses; dedup exact matches.
    let response=structuredClone(f.responses.second.body);
    response.reply='FAKE_REVIEW source_id=fact_0000000000000000 PRIVATE_PATH';
    response.memory_store={filepath:'PRIVATE_PATH'};response.matches[0].actor='PRIVATE_ACTOR';
    response.matches[0].previous_statement='PRIVATE_PREVIOUS';
    response.matches.push(structuredClone(response.matches[0]));
    let x=beginLookup();x.req.reply(200,response);await x.pending;
    assert.equal(buttons(answer).length,1);
    assert.doesNotMatch(result.textContent+answer.textContent,/FAKE_REVIEW|PRIVATE_PATH|PRIVATE_ACTOR|PRIVATE_PREVIOUS|0000000000000000/);
    for(const mutate of [
        d=>delete d.matches,
        d=>d.matches=[{fact_id:f.fact,revision:'2',current:true,statement:f.new}],
        d=>{d.matches[0].fact_id='fact_0000000000000000\n';},
        d=>{d.matches[0].current=false;},
        d=>{d.matches[0].revision=0;},
        d=>{d.matches[0].statement=null;},
        d=>{d.matches.push({...d.matches[0],revision:1});},
        d=>{d.matches.push({...d.matches[0],statement:'Different valid-looking statement.'});},
    ]){
        const bad=structuredClone(f.responses.second.body);mutate(bad);
        x=beginLookup();x.req.reply(200,bad);await x.pending;
        assert.match(result.textContent,/invalid or ambiguous/);noControls();
        assert.ok(!result.textContent.includes(f.new));
    }
    await lookup('clarify');assert.match(result.textContent,/Specify a project/);noControls();
    let conflicting=structuredClone(f.responses.second.body);conflicting.clarification='specify_project';
    x=beginLookup();x.req.reply(200,conflicting);await x.pending;assert.match(result.textContent,/invalid or ambiguous/);noControls();
    await lookup('noMatches');assert.match(result.textContent,/No current durable fact/);noControls();
    await lookup('deniedLookup');assert.match(result.textContent,/authentication denied/);noControls();
    x=beginLookup();x.req.invalid();await x.pending;assert.match(result.textContent,/unexpected response/);noControls();
    x=beginLookup();x.req.reject(Error('PRIVATE_PATH'));await x.pending;assert.match(result.textContent,/connection failed/);
    assert.doesNotMatch(result.textContent,/PRIVATE_PATH/);noControls();

    // Lookup selection generation fences even away-and-back without navigation.
    x=beginLookup();choice.value='fixture-other';listeners.change();choice.value='';listeners.change();
    respond(x.req,'second');await x.pending;assert.match(result.textContent,/selection changed/);noControls();
    await lookup('second');choice.value='fixture-other';listeners.change();noControls();
    choice.value='';listeners.change();noControls();

    // Old history read and revalidation cannot surface after a new explicit lookup.
    await lookup('second');const delayed=inspect(2);
    x=beginLookup();respond(delayed,'historyAfter');await tick();respond(x.req,'first');await x.pending;
    assert.equal(buttons(answer).length,1);assert.ok(result.textContent.includes(f.old));
    respond(inspect(1),'currentBefore');await tick();
    const pendingHandoff=startHandoff();x=beginLookup();respond(pendingHandoff,'freshBefore');await tick();
    respond(x.req,'second');await x.pending;home();assert.equal(buttons(answer).length,1);
    // Same-conversation ordinary Send invalidates an outstanding inspection;
    // the explicit Send fails honestly without triggering any fallback.
    const stale=inspect(2);window.sendHomeChat();const ordinary=take('/api/chat','POST');
    assert.equal(JSON.parse(ordinary.opts.body).use_local_model,true);
    respond(stale,'historyAfter');respond(ordinary,'ordinaryUnavailable');await tick();
    noControls();assert.equal(calls.length,0);
    // New conversation epoch may start an independent lookup while old one is pending.
    const prior=beginLookup();window.setDocumentReviewConversation('fixture-new');choice.value='fixture-new';
    const fresh=beginLookup();respond(fresh.req,'second');await fresh.pending;
    respond(prior.req,'first');await prior.pending;
    assert.ok(result.textContent.includes(f.new));assert.ok(!result.textContent.includes(f.old));
    assert.equal(window._activeConversationId,'fixture-new');assert.equal(calls.length,0);
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", harness], input=fixture, capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_explicit_no_model_approved_lookup_scope_and_revision(tmp_path, monkeypatch):
    """Real authenticated adapter/Chat routes; model context is a read-only parity oracle."""
    from project_guardian.local_memory_chat import LOCAL_MODEL_ENV, LocalOllama, build_context_from_adapter
    from test_ea11a_local_chat_circuit import _save_fact, _link, FACT_FIELD

    monkeypatch.delenv(LOCAL_MODEL_ENV, raising=False)
    def forbidden(*a, **kw):
        pytest.fail("unexpected model or conversation access")
    monkeypatch.setattr(LocalOllama, "generate", forbidden)
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    panel = _panel(_memory(path), config=config)
    client, auth = panel.app.test_client(), _auth(panel)
    tag = _link("surface_choice", ["nautical capital", "sealant choice"], project="larkspur")
    old = "Owner approved acrylic for the surface."
    first = _save_fact(panel, old, [tag])
    other = _save_fact(panel, "Owner approved acrylic for the surface elsewhere.",
                       [_link("surface_choice", ["nautical capital"], project="moonbeam_court")])
    _save_fact(panel, "An unrelated fictional record mentions chromium.",
               [_link("surface_choice", ["nautical capital"], state="candidate_proposed")])
    _save_fact(panel, "Unassociated acrylic surface recorded separately.")
    monkeypatch.setattr(panel, "_conversation_store", forbidden)
    panel.orchestrator.ask_ai = forbidden
    adapter = panel._restricted_adapter()
    q = "nautical capital for project Larkspur?"
    def retrieve(query, **options):
        r = client.post("/api/restricted/v1/facts/retrieve", headers=auth,
                        json={"query": query, **options})
        assert r.status_code == 200, r.get_json()
        return r.get_json()
    def lookup(query, **options):
        r = client.post("/api/chat", headers=auth, json={
            "message": query, "use_local_model": False, "saved_facts_only": True, **options})
        assert r.status_code == 200, r.get_json()
        return r.get_json()
    def keys(result):
        return [(row["fact_id"], row["revision"], row["statement"]) for row in result["matches"]]
    def clarify(query):
        result = lookup(query)
        assert keys(result) == [] and result["clarification"] == "specify_project"
        assert "Specify a project" in result["reply"] and old not in result["reply"]
    before = path.read_bytes()
    # Legacy retrieval is lexical, while the existing model context recognizes tags.
    assert keys(retrieve(q)) == []
    assert keys(lookup(q, saved_facts_only=False)) == []
    bundle = build_context_from_adapter(adapter, q, auth)
    assert [r["source_id"] for r in bundle["evidence"]] == [first]
    assert bundle["evidence"][0]["recall_reasons"][0]["matched_alias"] == "nautical capital"
    lexical = retrieve("acrylic surface")
    assert first in {r["fact_id"] for r in lexical["matches"]}
    assert all("recall_reason" not in r for r in lexical["matches"])
    assert keys(lookup("acrylic surface")) == keys(lexical)
    # BASELINE RED: explicit button must reuse the approved association.
    found = lookup(q)
    assert keys(found) == [(first, 1, old)]
    assert found["matches"][0]["score"] == 0
    assert found["matches"][0]["matched_tokens"] == []
    assert found["matches"][0]["recall_reason"] == "approved_association"
    assert retrieve(q, approved_associations=True)["matches"] == found["matches"]
    assert keys(retrieve(q, approved_associations="true")) == []
    assert [x["fact_id"] for x in lookup("nautical capital for project moonbeam court")["matches"]] == [other]
    assert [x["fact_id"] for x in lookup("acrylic surface project larkspur")["matches"]] == [first]
    assert [x["fact_id"] for x in lookup("owner approved acrylic surface project moonbeam_court")["matches"]] == [other]
    for question in ["nautical capital", "nautical capital for project unknown",
                     "nautical capital for project larkspur and moonbeam court",
                     "nautical capital for project larkspur, unknown",
                     "nautical capital for project moonbeam__court",
                     "nautical capital for project larkspur extra",
                     "nautical capital for project"]:
        clarify(question)
    for question in ["nautical capitalist", "nautical capitals", "capital nautical", "ultraviolet mandolin"]:
        assert keys(lookup(question)) == []
    assert keys(lookup("What is the choice of sealant for project larkspur?")) == [(first, 1, old)]
    assert keys(lookup("surface choice for project larkspur")) == [(first, 1, old)]
    assert client.post("/api/chat", json={"message": q, "saved_facts_only": True}).status_code == 401
    assert client.post("/api/restricted/v1/facts/retrieve", json={"query": q, "approved_associations": True}).status_code == 401
    assert path.read_bytes() == before

    # Changed statement without re-approval revokes its historical tags.
    correction = f"/api/restricted/v1/facts/{first}/corrections"
    new = "Owner approved polyurethane for the surface."
    r = client.post(correction, headers=auth, json={
        "statement": new, "expected_revision": 1, "expected_statement": old})
    assert r.status_code == 200
    assert keys(lookup("sealant choice")) == []
    assert lookup(q)["clarification"] == "specify_project"
    r = client.post(correction, headers=auth, json={
        "statement": new, "expected_revision": 2, "expected_statement": new, FACT_FIELD: [tag]})
    assert r.status_code == 200
    corrected = path.read_bytes()
    restored = _panel(_memory(path), config=config)
    client, auth = restored.app.test_client(), _auth(restored)
    monkeypatch.setattr(restored, "_conversation_store", forbidden)
    assert keys(lookup(q)) == [(first, 3, new)]
    assert keys(lookup("sealant choice")) == [(first, 3, new)]
    history = client.get(f"/api/restricted/v1/facts/{first}/history", headers=auth).get_json()
    assert [(r["revision"], r["current"]) for r in history["revisions"]] == [(1, False), (2, False), (3, True)]
    assert path.read_bytes() == corrected

    # Fixture-only disk modifications: re-open each synthetic invalid link.
    # Revalidation must reject actor, digest and revision mismatches, not revive history.
    for field, value in [("approving_actor", "wrong-actor"), ("source_sha256", "0"*64), ("revision", 1)]:
        entries = json.loads(corrected)
        row = next(r for r in entries if r["metadata"].get("fact_id") == first
                   and r["metadata"].get("revision") == 3)
        row["metadata"][FACT_FIELD][0][field] = value
        p = tmp_path / f"invalid-{field}.json"
        p.write_text(json.dumps(entries), encoding="utf-8")
        restored = _panel(_memory(p), config=config)
        client, auth = restored.app.test_client(), _auth(restored)
        invalid_bytes = p.read_bytes()
        assert keys(lookup("sealant choice")) == []
        assert lookup(q)["clarification"] == "specify_project"
        assert p.read_bytes() == invalid_bytes
