/* Actual dashboard library search, shared formatter and auth helpers. */
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../project_guardian/ui_control_panel.py'), 'utf8');
function embedded(start, end) {
    const a = source.indexOf(start), b = source.indexOf(end, a);
    assert.ok(a >= 0 && b > a, 'actual dashboard helper must exist');
    // Python's embedded JS source contains doubled backslashes.
    return source.slice(a, b).replaceAll('\\\\', '\\');
}
const body = embedded('        window.searchImportedDocuments = function()', '        window.invalidateChatDocumentLookup = function()') +
    embedded('        function restrictedHeaders()', '        function dashboardTelemetryFetch(');
const hash = text => createHash('sha256').update(text).digest('hex');
const passage = 'Meridian: Verified partial';
const sourceId = 'doc_' + hash(passage);
const row = {
    source_id: sourceId, chunk_id: sourceId + ':document-v1:0', chunk_number: 0,
    processing_version: 'document-v1', trust: 'untrusted_document',
    content_sha256: hash(passage), filename: 'item.txt', page: 1,
    start: 0, end: Array.from(passage).length, text: passage,
};

test('incomplete document search never renders definitive no-match', async () => {
    for (const [data, expected, forbidden] of [
        [{success: true, complete: false, matches: [], warning: 'Document search incomplete.'},
            'No verified partial matches were returned; absence is not established.', 'No verified document matches for this query.'],
        [{success: true, complete: false, matches: [row], warning: 'Document search incomplete.'},
            passage, 'No verified document matches for this query.'],
        [{success: true, complete: true, matches: []},
            'No verified document matches for this query.', 'incomplete'],
    ]) {
        const result = {textContent: ''}, query = {value: 'Meridian'};
        const calls = [];
        const env = {
            window: {}, CONTAINED_DASHBOARD: true,
            RESTRICTED_IDENTITY: 'dashboard-operator', RESTRICTED_TOKEN: 'synthetic-token-only',
            document: {getElementById: id => id === 'document-query' ? query : result},
            fetch: async (url, opts) => {
                calls.push({url, opts});
                return {ok: true, status: 200, json: async () => data};
            },
        };
        vm.runInNewContext(body, env);
        await env.window.searchImportedDocuments();
        assert.equal(calls.length, 1);
        assert.equal(calls[0].url, '/api/documents/search');
        assert.equal(calls[0].opts.method, 'POST');
        assert.deepEqual(JSON.parse(calls[0].opts.body), {query: 'Meridian'});
        assert.equal(calls[0].opts.headers['X-Elysia-Identity'], 'dashboard-operator');
        assert.equal(calls[0].opts.headers['X-Elysia-Token'], 'synthetic-token-only');
        assert.ok(result.textContent.includes(expected), result.textContent);
        assert.ok(!result.textContent.includes(forbidden), result.textContent);
        assert.doesNotMatch(result.textContent, /invalid or ambiguous/);
        if (data.complete === false) assert.ok(result.textContent.includes('incomplete'));
        if (data.matches.length) {
            assert.ok(result.textContent.includes(row.source_id));
            assert.ok(result.textContent.includes(row.chunk_id));
            assert.ok(result.textContent.includes(row.filename));
        }
    }
});
