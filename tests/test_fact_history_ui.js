// Offline dashboard regression. Run with node --test tests/test_fact_history_ui.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

// The Python template doubles JS backslashes. Use synthetic values for the three Jinja variables.
const source = fs.readFileSync(path.join(__dirname, '../project_guardian/ui_control_panel.py'), 'utf8');
const script = new vm.Script(source.split('<script>')[1].split('</script>')[0]
    .replaceAll('\\\\', '\\')
    .replace('{{ restricted_identity|tojson }}', '"operator"')
    .replace('{{ restricted_token|tojson }}', '"synthetic"')
    .replace('{{ contained_dashboard|default(false)|tojson }}', 'true'));

const detail = (messages, conversation_id = 'a') => ({success: true, conversation: {conversation_id, messages}});
const old = {role: 'assistant', content: '$125', source_references: [{source_id: 'fact_a', revision: '1'}]};
const changed = {...old, fact_history_status: 'changed'};
const corrected = {ok: true, fact: {fact_id: 'fact_a', revision: 2}};

function dashboard(active = 'a') {
    const history = {textContent: ''}, result = {textContent: ''};
    const elements = {
        'chat-history': history, 'api-chat-result': result, 'api-chat-message': {value: 'Atlas'},
        'conversation-select': {value: 'a'}, 'allow-labor-calculator': {checked: false},
        'allow-documents-search': {checked: false}, 'documents-search-folder': {value: '/sample'},
        'restricted-fact-correction': {value: 'The price is $275.'}, 'restricted-fact-matches': {},
        'restricted-fact-status': {style: {}}, 'restricted-fact-history': {},
    };
    const requests = [];
    const ui = {
        document: {getElementById: id => elements[id], addEventListener() {}, body: {setAttribute() {}}},
        localStorage: {getItem() {}}, setTimeout() {},
        fetch(url, options = {}) {
            return new Promise((resolve, reject) => requests.push({url, options, resolve, reject}));
        },
    };
    ui.window = ui;
    script.runInNewContext(ui);
    Object.assign(ui, {_activeConversationId: active, _restrictedFactId: 'fact_a', addLog() {}});
    function take(url, method = 'GET') {
        const request = requests.shift();
        assert.equal(request?.url, url);
        assert.equal(request.options.method || 'GET', method);
        if (method === 'GET') assert.equal(request.options.body, undefined);
        return async (data, status = 200) => {
            if (data instanceof Error) request.reject(data);
            else request.resolve({ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data)});
            await new Promise(setImmediate);
        };
    }
    function correct() {
        ui.correctRestrictedFact();
        assert.deepEqual(JSON.parse(requests[0].options.body), {statement: 'The price is $275.'});
        return take('/api/restricted/v1/facts/fact_a/corrections', 'POST');
    }
    async function refresh() {
        await correct()(corrected);
        const respond = ui._activeConversationId && take('/api/conversations/' + ui._activeConversationId);
        await take('/api/restricted/v1/facts/fact_a/history')({ok: true, revisions: []});
        assert.equal(requests.length, 0);
        return respond;
    }
    return {ui, elements, history, result, requests, take, correct, refresh};
}

test('only flagged assistant replies are historical, with literal text and original citations', async () => {
    const {ui, history, take} = dashboard();
    ui.loadChatHistory('a');
    await take('/api/conversations/a')(detail([
        {role: 'user', content: 'Cost?', fact_history_status: 'changed'}, changed,
        {role: 'assistant', content: '<b>old</b>', fact_history_status: 'unverified',
            source_references: [null, {}, {filename: '<img>.txt', page: 7, chunk_id: 'part-1'}]},
        {role: 'assistant', content: 'Legacy.', fact_history_status: 'unverified', source_references: {}},
        {...old, content: '$275', source_references: [{source_id: 'fact_a', revision: '2'}]},
        {role: 'assistant', content: 'Hello.'},
    ]));
    assert.equal(history.innerHTML, undefined);
    assert.equal(history.textContent, [
        'You: Cost?', 'Elysia [Historical reply — saved fact changed]: $125\nSource: fact_a · revision 1',
        'Elysia [Historical reply — saved fact unverified]: <b>old</b>\nSource: <img>.txt · page/location 7 · part-1',
        'Elysia [Historical reply — saved fact unverified]: Legacy.',
        'Elysia: $275\nSource: fact_a · revision 2', 'Elysia: Hello.',
    ].join('\n\n'));
});

test('successful correction invalidates visible results and pending reads of the same conversation', async () => {
    const {ui, history, result, elements, take, refresh} = dashboard();
    ui.loadChatHistory('a');
    const stale = take('/api/conversations/a');
    history.textContent = result.textContent = '$125';
    const respond = await refresh();
    assert.doesNotMatch(history.textContent, /125/);
    assert.match(result.textContent, /Ask again/);
    await respond(detail([changed]));
    await stale(detail([old]));
    assert.match(history.textContent, /Historical reply.*changed.*125/);
    assert.equal(elements['allow-labor-calculator'].checked || elements['allow-documents-search'].checked, false);
    const slow = await refresh();
    const latest = await refresh();
    await latest(detail([changed]));
    await slow(new Error('late failure'));
    assert.match(history.textContent, /Historical reply/);
});

test('failed corrections preserve the visible answer and history without starting a refresh', async () => {
    const {history, result, requests, correct} = dashboard();
    history.textContent = result.textContent = '$125';
    for (const [data, status] of [[{ok: false}, 200], [corrected, 500], [new Error('offline')]]) {
        await correct()(data, status);
        assert.equal(requests.length, 0);
        assert.equal(history.textContent, '$125');
        assert.equal(result.textContent, '$125');
    }
});

test('without an active chat, a correction clears a lookup without resuming a selected conversation', async () => {
    const {result, refresh} = dashboard(null);
    result.textContent = '$125';
    await refresh();
    assert.match(result.textContent, /Ask again/);
});

test('a prior conversation cannot overwrite active history after a switch', async () => {
    const {ui, history, take} = dashboard();
    ui.loadChatHistory('a');
    const stale = take('/api/conversations/a');
    ui._activeConversationId = 'b';
    ui.loadChatHistory('b');
    await take('/api/conversations/b')(detail([{role: 'assistant', content: 'Elsewhere.'}], 'b'));
    await stale(detail([old]));
    assert.equal(history.textContent, 'Elysia: Elsewhere.');
});

for (const send of ['sendLocalModelChat', 'lookupSavedFacts', 'sendApiChat', 'runLocalDocumentsSearch']) {
    test(send + ' cannot restore a pre-correction result or repeat a grant', async () => {
        for (const late of [{success: true, provider: 'restricted-memory', reply: '$125', answer: '$125',
            conversation_id: 'a'}, new Error('late failure')]) {
            const {ui, result, history, elements, take, requests, refresh} = dashboard();
            const docs = send === 'runLocalDocumentsSearch';
            elements['allow-documents-search'].checked = docs;
            ui[send]();
            const stale = take(docs ? '/api/local-documents/search' : '/api/chat', 'POST');
            const current = await refresh();
            await current(detail([changed]));
            await stale(late);
            assert.match(result.textContent, /Ask again/);
            assert.match(history.textContent, /Historical reply/);
            assert.equal(requests.length, 0);
            assert.equal(elements['allow-documents-search'].checked, false);
            ui.lookupSavedFacts();
            await take('/api/chat', 'POST')({success: true, provider: 'restricted-memory', reply: '$275'});
            assert.match(result.textContent, /275/);
        }
    });
}

test('superseded rate remains visible only as historical work', async () => {
    const {ui, history, take} = dashboard();
    ui.loadChatHistory('a');
    await take('/api/conversations/a')(detail([
        {role: 'assistant', content: 'USD 1680', rate_review_required: true}
    ]));
    assert.match(history.textContent, /Historical calculation.*review rate.*USD 1680/);
});
