/* Run the actual embedded handlers with out-of-order replies and no network. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

function embedded(start, end) {
    const i = source.indexOf('        window.' + start + ' =');
    const j = source.indexOf('        ' + end, i);
    assert(i >= 0 && j > i);
    return source.slice(i, j).replace(/\\\\/g, '\\');
}

function dashboard() {
    const fields = new Map(), calls = [];
    function field(id) {
        if (!fields.has(id)) fields.set(id, {value: '', textContent: '', appendChild() {}});
        return fields.get(id);
    }
    const document = {getElementById: field, createElement: () => ({})};
    const window = {_activeConversationId: 'A', _taskStateLoadGeneration: 1, _localReviewAvailable: true,
        invalidateDocumentAssociationReviews() {}, _discardPlan() {},
        loadTaskStatePanel() { ++this._taskStateLoadGeneration; }};
    const CONTAINED_DASHBOARD = true;
    const restrictedReady = () => true, restrictedHeaders = () => ({}), addLog = () => {};
    function fetch(url, options = {}) {
        return new Promise((resolve, reject) => calls.push({
            url, body: options.body && JSON.parse(options.body), reject,
            reply: data => resolve({ok: true, status: 200, json: async () => data})
        }));
    }
    const containedWorkflowFetch = fetch;
    eval(embedded('setDocumentReviewConversation', 'var documentConversationSelect ='));
    eval(embedded('loadChatHistory', 'window._taskStateSnapshot = null;'));
    eval(embedded('lookupSavedFacts', 'window.refreshWalletAccounts ='));
    eval(embedded('sendHomeChat', 'window.refreshDocumentLibrary ='));
    const mode = field('local-coordination-mode'), result = field('api-chat-result');
    const history = field('chat-history'), choice = field('conversation-select');
    const status = field('conversation-continuity-status');
    choice.value = 'A';
    field('api-chat-message').value = 'Current price?';
    function take(url) {
        const item = calls.shift();
        assert.equal(item?.url, url);
        return item;
    }
    function send(selection) {
        mode.value = selection;
        window.sendHomeChat();
        const c = take('/api/chat');
        assert.equal(c.body.coordination, selection || undefined);
        assert.equal(mode.value, '');
        return c;
    }
    function resume(id) {
        choice.value = id;
        window.resumeSelectedConversation();
        return take('/api/conversations/' + id + '/resume');
    }
    async function open(id) {
        resume(id).reply({success: true, conversation_id: id});
        await tick();
        assert.equal(window._activeConversationId, id);
        return take('/api/conversations/' + id);
    }
    return {window, calls, choice, status, field, mode, result, history, take, send, resume, open};
}
const reply = id => ({success: true, conversation_id: id, reply: 'Quote from ' + id});
const history = (id, text) => ({success: true, conversation: {
    conversation_id: id, messages: [{role: 'assistant', content: text}]
}});

for (const mode of ['facts', 'draft', '']) {
    test((mode || 'ordinary') + ' chat cannot take over a new conversation or unlock its send', async () => {
        const d = dashboard();
        const prior = d.send(mode);
        const loaded = await d.open('B');
        loaded.reply(history('B', 'new'));
        assert.equal(d.result.textContent, '');
        const fresh = d.send('');
        assert.equal(fresh.body.conversation_id, 'B');
        prior.reply(reply('A'));
        await tick();
        assert.equal(d.window._activeConversationId, 'B');
        assert.equal(d.window._chatPending, true);
        assert.doesNotMatch(d.result.textContent, /Quote from A/);
        assert.equal(d.calls.length, 0);
        fresh.reply(reply('B'));
        await tick();
        assert.equal(d.result.textContent, 'Quote from B');
        assert.equal(d.window._chatPending, false);
    });
}

for (const id of ['A', 'B']) {
    test('older transcript or error cannot replace latest history after resuming ' + id, async () => {
        const d = dashboard();
        d.send('facts').reply(reply('A'));
        await tick();
        const stale = d.take('/api/conversations/A');
        d.take('/api/conversations');
        const failed = await d.open(id);
        const latest = await d.open(id);
        assert.equal(d.result.textContent, '');
        latest.reply(history(id, 'current'));
        await tick();
        stale.reply(history('A', 'stale'));
        failed.reject(new Error('obsolete'));
        await tick();
        assert.equal(d.history.textContent, 'Elysia: current');
    });
}

test('same conversation resume clears review selection, grants and late answer', async () => {
    const d = dashboard(), pending = d.send('facts');
    d.mode.value = 'draft';
    d.field('allow-documents-search').checked = true;
    await d.open('A');
    pending.reply(reply('A'));
    await tick();
    assert.equal(d.mode.value, '');
    assert.equal(d.field('allow-documents-search').checked, false);
    assert.equal(d.result.textContent, '');
    assert.equal(d.calls.length, 0);
});

test('Start and Resume block dispatch until the latest navigation finishes', async () => {
    const d = dashboard();
    d.mode.value = 'facts';
    d.window.startNewConversation();
    const stale = d.take('/api/conversations');
    assert.equal(d.mode.value, '');
    d.window.sendHomeChat();
    const second = d.resume('B');
    d.window.sendHomeChat();
    await d.open('C');
    const current = d.status.textContent;
    second.reply({success: true, conversation_id: 'B'});
    stale.reject(new Error('earlier request'));
    await tick();
    assert.equal(d.status.textContent, current);
    assert.equal(d.window._activeConversationId, 'C');
    assert.equal(d.send('').body.conversation_id, 'C');
});

test('wrong resume ID and failed resume must not route a message to the old task', async () => {
    const d = dashboard();
    d.resume('B').reply({success: true, conversation_id: 'C'});
    await tick();
    d.window.sendHomeChat();
    d.resume('B').reject(new Error('synthetic failure'));
    await tick();
    d.window.sendHomeChat();
    assert.equal(d.calls.length, 0);
    assert.equal(d.window._activeConversationId, 'A');
    await d.open('B');
    assert.equal(d.send('').body.conversation_id, 'B');
});

test('late saved fact and document results cannot replace chat after a switch', async () => {
    const d = dashboard();
    d.window.lookupSavedFacts();
    const lookup = d.take('/api/chat');
    await d.open('B');
    d.field('chat-optional-tools').open = true;
    d.field('allow-documents-search').checked = true;
    d.field('documents-search-folder').value = 'fixture';
    d.window.runLocalDocumentsSearch();
    const docs = d.take('/api/local-documents/search');
    await d.open('C');
    d.send('').reply(reply('C'));
    await tick();
    lookup.reply({success: true, provider: 'restricted-memory', reply: 'obsolete'});
    docs.reject(new Error('obsolete'));
    await tick();
    assert.equal(d.result.textContent, 'Quote from C');
});

test('two history reads for the same view may complete in either order', async () => {
    const d = dashboard();
    d.window.loadChatHistory('A');
    const first = d.take('/api/conversations/A');
    d.window.loadChatHistory('A');
    d.take('/api/conversations/A').reply(history('A', 'current'));
    await tick();
    first.reply(history('A', 'old'));
    await tick();
    assert.equal(d.history.textContent, 'Elysia: current');
});

test('Start succeeds after a failed attempt and rejects late conversation lists', async () => {
    const d = dashboard();
    d.window.refreshConversations();
    const old = d.take('/api/conversations');
    d.window.startNewConversation();
    d.take('/api/conversations').reply({success: false, error: 'create refused'});
    await tick();
    assert.equal(d.window._chatNavigationPending, false);
    assert.match(d.status.textContent, /refused/);
    d.window.startNewConversation();
    d.take('/api/conversations').reply({success: true, conversation_id: 'B'});
    await tick();
    assert.equal(d.window._activeConversationId, 'B');
    assert.equal(d.choice.value, 'B');
    d.take('/api/conversations/B').reply(history('B', 'created'));
    const fresh = d.take('/api/conversations');
    old.reject(new Error('superseded list'));
    await tick();
    assert.match(d.status.textContent, /Started B/);
    fresh.reply({success: true, conversations: [{conversation_id: 'B'}]});
    await tick();
    assert.equal(d.history.textContent, 'Elysia: created');
});

test('a first chat can continue before its conversation list refresh returns', async () => {
    const d = dashboard();
    d.window._activeConversationId = null;
    d.choice.value = '';
    const first = d.send('facts');
    assert.equal(first.body.conversation_id, undefined);
    first.reply(reply('new'));
    await tick();
    d.take('/api/conversations/new');
    d.take('/api/conversations');
    assert.equal(d.choice.value, 'new');
    assert.equal(d.send('').body.conversation_id, 'new');
});

test('selection change before dispatch or reply never reactivates the prior selection', async () => {
    const d = dashboard();
    d.choice.value = '';
    d.window.sendHomeChat();
    assert.equal(d.calls.length, 0);
    d.choice.value = 'A';
    const pending = d.send('facts');
    d.choice.value = 'B';
    pending.reply(reply('A'));
    await tick();
    assert.equal(d.choice.value, 'B');
    assert.doesNotMatch(d.result.textContent, /Quote from A/);
});

test('late checkpoint cannot reopen the previous task or overwrite a new resume', async () => {
    const d = dashboard();
    d.window.saveConversationCheckpoint();
    const old = d.take('/api/conversations/A/checkpoint');
    await d.open('B');
    const before = d.window._taskStateLoadGeneration, status = d.status.textContent;
    old.reply({success: true, checkpoint: {conversation_id: 'A', revision: 8}});
    await tick();
    assert.equal(d.status.textContent, status);
    assert.equal(d.window._taskStateLoadGeneration, before);
    assert.doesNotMatch(d.field('conversation-checkpoint-view').textContent, /"A"/);
    d.window.saveConversationCheckpoint();
    d.take('/api/conversations/B/checkpoint').reply({
        success: true, checkpoint: {conversation_id: 'B', revision: 5}});
    await tick();
    assert.match(d.status.textContent, /revision 5/);
});

test('checkpoint ignores pending navigation, mismatched selection and older responses', async () => {
    const d = dashboard();
    d.choice.value = 'B';
    d.window.saveConversationCheckpoint();
    assert.equal(d.calls.length, 0);
    const next = d.resume('B');
    d.window.saveConversationCheckpoint();
    assert.equal(d.calls.length, 0);
    next.reply({success: true, conversation_id: 'B'});
    await tick();
    d.take('/api/conversations/B');
    d.window.saveConversationCheckpoint();
    const earlier = d.take('/api/conversations/B/checkpoint');
    d.window.saveConversationCheckpoint();
    d.take('/api/conversations/B/checkpoint').reply({
        success: true, checkpoint: {conversation_id: 'B', revision: 7}});
    await tick();
    earlier.reject(new Error('earlier error'));
    await tick();
    assert.match(d.status.textContent, /revision 7/);
});
