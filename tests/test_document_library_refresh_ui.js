/* Run the actual embedded document refresh with deferred fetch and body promises. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

function embedded(start, end) {
    const i = source.indexOf('        ' + start);
    const j = source.indexOf('        ' + end, i);
    assert(i >= 0 && j > i);
    return source.slice(i, j).replace(/\\\\/g, '\\');
}

function dashboard() {
    const fields = new Map([
        ['document-library', {textContent: 'previous library'}],
        ['document-activity', {textContent: 'previous activity'}],
    ]);
    const calls = [];
    const document = {getElementById(id) {
        assert(fields.has(id), 'unexpected field ' + id);
        return fields.get(id);
    }};
    const window = {};
    const RESTRICTED_IDENTITY = 'fixture-operator', RESTRICTED_TOKEN = 'fixture-token';
    const restrictedHeaders = eval('(' + embedded('function restrictedHeaders()', 'function restrictedReady()').trim() + ')');
    function fetch(url, options) {
        assert.equal(url, '/api/documents');
        assert.deepEqual(options, {headers: {
            'Accept': 'application/json', 'Content-Type': 'application/json',
            'X-Elysia-Identity': RESTRICTED_IDENTITY, 'X-Elysia-Token': RESTRICTED_TOKEN
        }});
        return new Promise((resolve, reject) => calls.push({
            reject,
            httpError: status => resolve({ok: false, status, json() { throw Error('HTTP error body must not be parsed'); }}),
            reply: data => resolve({ok: true, json: async () => data}),
            body: () => {
                let resolveBody, rejectBody, read = false;
                const body = new Promise((yes, no) => { resolveBody = yes; rejectBody = no; });
                resolve({ok: true, json() { read = true; return body; }});
                return {resolve: resolveBody, reject: rejectBody, wasRead: () => read};
            }
        }));
    }
    eval(embedded('window.sendHomeChat =', 'window._documentPreviewQueue ='));
    function refresh() {
        assert.equal(calls.length, 0);
        window.refreshDocumentLibrary();
        assert.equal(calls.length, 1);
        return calls.shift();
    }
    function snapshot() { return [...fields.values()].map(field => field.textContent); }
    return {refresh, snapshot};
}
function data(label, empty = false) {
    return {
        documents: empty ? [] : [{filename: label + '.txt', status: 'completed', chunk_count: 3,
            source_id: 'doc_' + label, error: 'fixture-' + label}],
        state: label, memory_records: 4, indexed_chunks: 3, blank_console_note: 'note-' + label,
        runtime: {source_root: 'source-' + label, data_root: 'data-' + label,
            application_base_sha: 'base-' + label, delivery_commit: 'commit-' + label,
            delivery_status: 'clean', ui_started_at: 'start-' + label},
        jobs: {label}, events: [{time: 'time-' + label, event: 'event-' + label}],
        last_successful_ingestion: 'ingest-' + label, last_successful_retrieval: 'retrieve-' + label
    };
}
function assertSuccess(panel, label, empty = false) {
    const [library, activity] = panel.snapshot();
    assert.equal(library, empty ? 'No documents imported.' :
        label + '.txt · completed · 3 chunks · doc_' + label + ' · fixture-' + label);
    assert.equal(activity, [
        'Server connected · ' + label, 'note-' + label,
        'Memory records: 4 · indexed document chunks: 3', 'source: source-' + label,
        'data: data-' + label, 'application_base_sha: base-' + label,
        'source commit: commit-' + label + ' · clean', 'UI started: start-' + label,
        'Jobs: ' + JSON.stringify({label}), 'Last ingestion: ingest-' + label,
        'Last retrieval: retrieve-' + label, 'time-' + label + ' · event-' + label
    ].join('\n'));
}
function assertError(panel, message) {
    assert.deepEqual(panel.snapshot(), [
        'Documents unavailable: Error: ' + message,
        'Disconnected or unavailable: Error: ' + message
    ]);
}

test('newer success survives older success (including a newly saved document)', async () => {
    const panel = dashboard(), old = panel.refresh(), recent = panel.refresh();
    recent.reply(data('saved')); await tick(); assertSuccess(panel, 'saved');
    old.reply(data('old', true)); await tick(); assertSuccess(panel, 'saved');
});
test('newer success survives older network failure', async () => {
    const panel = dashboard(), old = panel.refresh(), recent = panel.refresh();
    recent.reply(data('new')); await tick(); old.reject(new Error('old network')); await tick();
    assertSuccess(panel, 'new');
});
test('newer success survives older HTTP failure', async () => {
    const panel = dashboard(), old = panel.refresh(), recent = panel.refresh();
    recent.reply(data('new')); await tick(); old.httpError(503); await tick();
    assertSuccess(panel, 'new');
});
test('latest failure survives older success, then a genuine refresh recovers', async () => {
    const panel = dashboard(), old = panel.refresh(), recent = panel.refresh();
    recent.httpError(401); await tick(); assertError(panel, 'HTTP 401');
    old.reply(data('old')); await tick(); assertError(panel, 'HTTP 401');
    panel.refresh().reply(data('recovered', true)); await tick(); assertSuccess(panel, 'recovered', true);
});
test('delayed older JSON success cannot replace a newer success', async () => {
    const panel = dashboard(), old = panel.refresh().body();
    await tick(); assert(old.wasRead());
    panel.refresh().reply(data('new')); await tick();
    old.resolve(data('old')); await tick(); assertSuccess(panel, 'new');
});
test('delayed older JSON rejection cannot replace a newer success', async () => {
    const panel = dashboard(), old = panel.refresh().body();
    await tick(); assert(old.wasRead());
    panel.refresh().reply(data('new')); await tick();
    old.reject(new Error('old parse failure')); await tick(); assertSuccess(panel, 'new');
});
test('older success while latest is pending writes neither panel', async () => {
    const panel = dashboard(), before = panel.snapshot(), old = panel.refresh(), recent = panel.refresh();
    old.reply(data('old')); await tick(); assert.deepEqual(panel.snapshot(), before);
    recent.reply(data('current')); await tick(); assertSuccess(panel, 'current');
});
test('latest body rejection is visible and later success recovers', async () => {
    const panel = dashboard(), recent = panel.refresh().body();
    await tick(); assert(recent.wasRead());
    recent.reject(new Error('current parse error')); await tick(); assertError(panel, 'current parse error');
    panel.refresh().reply(data('recovered')); await tick(); assertSuccess(panel, 'recovered');
});
test('three interleaved refreshes leave both panels at the latest result', async () => {
    const panel = dashboard(), first = panel.refresh(), second = panel.refresh().body();
    await tick(); assert(second.wasRead());
    const last = panel.refresh();
    last.reply(data('latest', true)); await tick();
    second.resolve(data('middle')); await tick(); assertSuccess(panel, 'latest', true);
    first.reject(new Error('first failure')); await tick(); assertSuccess(panel, 'latest', true);
});
test('latest network failure is visible and retry retains ordinary rendering', async () => {
    const panel = dashboard();
    panel.refresh().reject(new Error('current network')); await tick(); assertError(panel, 'current network');
    panel.refresh().reply(data('retry')); await tick(); assertSuccess(panel, 'retry');
});
