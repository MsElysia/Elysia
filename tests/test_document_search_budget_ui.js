/* Actual dashboard search renderer with a synthetic fetch envelope. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../project_guardian/ui_control_panel.py'), 'utf8');
// Python's embedded JS source contains doubled backslashes.
const body = source.match(/window\.searchImportedDocuments = function\(\) \{[\s\S]*?\n        \};/)[0]
    .replaceAll('\\\\', '\\');

test('incomplete document search never renders definitive no-match', async () => {
    for (const [data, expected, forbidden] of [
        [{complete: false, matches: [], warning: 'Document search incomplete.'}, 'incomplete', 'No matching'],
        [{complete: false, matches: [{filename: 'item.txt', page: 1, chunk_id: 'synthetic', text: 'Verified partial'}],
            warning: 'Document search incomplete.'}, 'Verified partial', 'No matching'],
        [{complete: true, matches: []}, 'No matching document evidence.', 'incomplete'],
    ]) {
        const result = {textContent: ''};
        const env = {
            window: {},
            document: {getElementById: id => id === 'document-query' ? {value: 'Meridian'} : result},
            restrictedHeaders: () => ({}),
            fetch: () => Promise.resolve({ok: true, json: () => Promise.resolve(data)}),
        };
        vm.runInNewContext(body, env);
        env.window.searchImportedDocuments();
        await new Promise(resolve => setImmediate(resolve));
        assert.ok(result.textContent.includes(expected), result.textContent);
        assert.ok(!result.textContent.includes(forbidden), result.textContent);
        if (data.complete === false) assert.ok(result.textContent.includes('incomplete'));
    }
});
