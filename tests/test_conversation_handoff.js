// Run with node --test tests/test_conversation_handoff.js. No network or actual tools.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const src = fs.readFileSync(path.join(__dirname, '../project_guardian/ui_control_panel.py'), 'utf8');
const start = src.indexOf('        window.loadChatHistory = function(');
const end = src.indexOf('        window.refreshWalletAccounts = function(', start);
assert.ok(start > 0 && end > start);
const script = new vm.Script(src.slice(start, end).replaceAll('\\\\', '\\'));
const tick = () => new Promise(resolve => setImmediate(resolve));
const plan = {success: true, validated: {steps: [
    {capability: 'local.documents.search', expected_outcome: 'Find Atlas invoices'}
]}, evaluation: {met: false}};
const grants = [...src.matchAll(/id="(authorize-step-[^"]+|allow-documents-search|allow-labor-calculator)"/g)]
    .map(m => m[1]);

function panel() {
    const elements = new Map(), calls = [];
    const field = () => ({value: '', textContent: '', style: {}, checked: false, appendChild() {}});
    const el = id => {
        if (!elements.has(id)) elements.set(id, field());
        return elements.get(id);
    };
    const w = {_activeConversationId: 'A', _escapeHtml: String};
    const fetch = (url, opts = {}) => new Promise(resolve => {
        calls.push({url, method: opts.method || 'GET', body: JSON.parse(opts.body || '{}'),
            reply: data => resolve({ok: true, status: 200, json: async () => data})});
    });
    script.runInNewContext({window: w, fetch, addLog() {}, CONTAINED_DASHBOARD: true,
        restrictedReady: () => true, restrictedHeaders: () => ({}),
        document: {getElementById: el, createElement: field}});
    el('conversation-select').value = 'A';
    el('task-state-expected-revision').value = '3';
    el('plan-goal-input').value = 'Total Atlas invoices';
    const resume = id => {
        el('conversation-select').value = id;
        w.resumeSelectedConversation();
        return calls.at(-1);
    };
    const settle = async (id, request = resume(id)) => {
        request.reply({success: true, conversation_id: id});
        await tick();
        const conversation = {conversation_id: id, objective: 'Review ' + id,
            checkpoint_revision: 3, messages: [{role: 'user', content: 'Only ' + id}]};
        calls.filter(c => c.url === '/api/conversations/' + id && c.method === 'GET')
            .forEach(c => c.reply({success: true, conversation}));
        await tick();
    };
    return {w, el, calls, resume, settle};
}

for (const action of ['resume', 'new']) {
    test(action + ' drops unused grants, folder, old task and selection before the next fetch returns', async () => {
        const {w, el, calls, resume} = panel();
        assert.equal(grants.length, 11);
        grants.forEach(id => el(id).checked = true);
        el('documents-search-folder').value = '/synthetic/atlas';
        el('task-state-outstanding').value = 'Atlas only';
        w.selectPlanStep('atlas');
        if (action === 'resume') resume('B');
        else w.startNewConversation();
        calls.at(-1).reply({success: true, conversation_id: 'B'});
        await tick();
        el('api-chat-message').value = 'What remains?';
        w.sendLocalModelChat();
        const {url, body} = calls.at(-1);
        assert.equal(url, '/api/chat');
        assert.equal(body.conversation_id, 'B');
        assert.equal(body.allow_documents_search, false);
        assert.equal(body.allow_calculator, false);
        assert.equal(body.documents_folder, null);
        assert.ok(grants.every(id => !el(id).checked));
        assert.equal(el('task-state-outstanding').value, '');
        assert.equal(w._selectedPlanStepId, '');
    });
}

for (const late of [false, true]) {
    test('Atlas plan cannot replace Birch steps, late=' + late, async () => {
        const {w, calls, settle, el} = panel();
        w.proposeCapabilityPlan();
        const proposal = calls.at(-1);
        if (!late) { proposal.reply(plan); await tick(); }
        await settle('B');
        if (late) { proposal.reply(plan); await tick(); }
        w.applyValidatedPlanToTaskState();
        assert.equal(calls.filter(c => c.url.endsWith('/task-state')).length, 0);
        assert.doesNotMatch(el('plan-validated-view').textContent, /Atlas/);
        assert.equal(w._planValidated, null);
    });
}

test('late evaluation and replan cannot be reused for a different selected step', async () => {
    const {w, calls, el} = panel();
    w.selectPlanStep('first');
    w.evaluateSelectedPlanStep();
    const evaluation = calls.at(-1);
    w.proposeReplanForSelectedStep();
    const replan = calls.at(-1);
    w.selectPlanStep('second');
    evaluation.reply(plan);
    replan.reply(plan);
    await tick();
    w.applyProposedReplan();
    assert.ok(!calls.some(c => c.url.endsWith('/apply-replan')));
    assert.equal(el('plan-replan-view').textContent, '');
    assert.equal(w._planEvaluation, null);
});

test('a late answer, history or earlier resume cannot switch projects back', async () => {
    const {w, el, calls, resume, settle} = panel();
    el('api-chat-message').value = 'Atlas total?';
    w.sendLocalModelChat();
    const chat = calls.at(-1);
    w.loadChatHistory('A');
    const history = calls.at(-1);
    const earlier = resume('C');
    await settle('B');
    earlier.reply({success: true, conversation_id: 'C'});
    chat.reply({success: true, conversation_id: 'A', reply: 'Atlas reply'});
    history.reply({success: true, conversation: {messages: [{role: 'user', content: 'Atlas'}]}});
    await tick();
    assert.equal(w._activeConversationId, 'B');
    assert.equal(el('chat-history').textContent, 'You: Only B');
    assert.doesNotMatch(el('api-chat-result').textContent, /Atlas/);
    assert.equal(w._chatPending, false);
});

test('same project still allows reviewed plan save and a single fresh chat grant', async () => {
    const {w, el, calls} = panel();
    w.proposeCapabilityPlan();
    calls.at(-1).reply(plan);
    await tick();
    w.applyValidatedPlanToTaskState();
    assert.equal(calls.at(-1).url, '/api/conversations/A/task-state');
    assert.deepEqual(calls.at(-1).body.outstanding_steps, ['local.documents.search: Find Atlas invoices']);
    assert.equal(calls.at(-1).body.expected_revision, 3);
    el('allow-documents-search').checked = true;
    el('documents-search-folder').value = '/synthetic/atlas';
    el('api-chat-message').value = 'Find invoices';
    w.sendLocalModelChat();
    assert.equal(calls.at(-1).body.allow_documents_search, true);
    assert.equal(calls.at(-1).body.documents_folder, '/synthetic/atlas');
    assert.equal(el('allow-documents-search').checked, false);
});

test('a proposed plan cannot silently adopt a different revision or goal', async () => {
    for (const field of ['task-state-expected-revision', 'plan-goal-input']) {
        const {w, calls, el} = panel();
        w.proposeCapabilityPlan();
        calls.at(-1).reply(plan);
        await tick();
        el(field).value += '1';
        w.applyValidatedPlanToTaskState();
        assert.equal(calls.length, 1);
    }
});

test('blank selection, pending start and pending resume cannot send or apply under A', async () => {
    for (const state of ['blank', 'new', 'resume']) {
        const {w, el, calls, resume} = panel();
        w.proposeCapabilityPlan();
        calls.at(-1).reply(plan);
        await tick();
        if (state === 'blank') el('conversation-select').value = '';
        if (state === 'new') w.startNewConversation();
        if (state === 'resume') resume('B');
        const before = calls.length;
        el('api-chat-message').value = 'Another job';
        w.sendLocalModelChat();
        w.applyValidatedPlanToTaskState();
        assert.equal(calls.length, before, state);
    }
});

test('first send attaches a new conversation and preserves a follow-up typed in flight', async () => {
    const {w, el, calls} = panel();
    w._activeConversationId = null;
    el('conversation-select').value = '';
    el('api-chat-message').value = 'Initial question';
    w.sendLocalModelChat();
    assert.equal(calls.at(-1).body.conversation_id, undefined);
    el('api-chat-message').value = 'Follow-up';
    calls.at(-1).reply({success: true, conversation_id: 'C', reply: 'First response'});
    await tick();
    assert.equal(el('api-chat-message').value, 'Follow-up');
    assert.equal(el('api-chat-result').textContent, 'First response');
    assert.equal(w._activeConversationId, 'C');
    w.sendLocalModelChat();
    assert.equal(calls.at(-1).body.conversation_id, 'C');
});

test('failed navigation leaves the prior conversation usable', async () => {
    const {w, el, calls} = panel();
    w.startNewConversation();
    calls.at(-1).reply({success: false});
    await tick();
    el('api-chat-message').value = 'Stay here';
    w.sendLocalModelChat();
    assert.equal(calls.at(-1).body.conversation_id, 'A');
});

test('a delayed folder answer and saved fact do not appear in the next project', async () => {
    for (const fn of ['runLocalDocumentsSearch', 'lookupSavedFacts']) {
        const {w, el, calls, settle} = panel();
        el('documents-search-folder').value = '/synthetic/atlas';
        el('allow-documents-search').checked = true;
        el('api-chat-message').value = 'Atlas invoices';
        w[fn]();
        const pending = calls.at(-1);
        await settle('B');
        pending.reply({success: true, provider: 'restricted-memory', answer: 'Atlas', reply: 'Atlas'});
        await tick();
        assert.doesNotMatch(el('api-chat-result').textContent, /Atlas/);
    }
});

test('step grants are consumed at dispatch, even before a response', () => {
    const {w, el, calls} = panel();
    el('authorize-step-calculator').checked = el('authorize-step-record').checked = true;
    w.executeBoundStep('cost');
    w.executeBoundStep('cost');
    assert.equal(calls.length, 1);
    assert.equal(calls[0].body.authorize_calculator, true);
    assert.equal(calls[0].body.authorize_record_completion, true);
});

test('A to B to A does not revive a pending plan with identical goal and revision', async () => {
    const {w, calls, el, settle} = panel();
    const goal = el('plan-goal-input').value;
    w.proposeCapabilityPlan();
    const old = calls.at(-1);
    await settle('B');
    await settle('A');
    el('plan-goal-input').value = goal;
    old.reply(plan);
    await tick();
    w.applyValidatedPlanToTaskState();
    assert.ok(!calls.some(c => c.url.endsWith('/task-state')));
});

test('same step can still accept a fresh replan without invoking a tool', async () => {
    const {w, calls} = panel();
    w.selectPlanStep('first');
    w.proposeReplanForSelectedStep();
    calls.at(-1).reply(plan);
    await tick();
    w.applyProposedReplan();
    assert.equal(calls.at(-1).url, '/api/composition/apply-replan');
    assert.equal(calls.at(-1).body.conversation_id, 'A');
    assert.equal(calls.at(-1).body.step_id, 'first');
    assert.equal(calls.at(-1).body.expected_revision, 3);
    assert.ok(!calls.some(c => c.url.endsWith('/execute')));
});

test('a response naming a different conversation is not adopted', async () => {
    const {w, calls, el} = panel();
    el('api-chat-message').value = 'Status?';
    w.sendLocalModelChat();
    calls.at(-1).reply({success: true, conversation_id: 'B', reply: 'Birch only'});
    await tick();
    assert.equal(w._activeConversationId, 'A');
    assert.doesNotMatch(el('api-chat-result').textContent, /Birch/);
});

for (const fn of ['sendLocalModelChat', 'lookupSavedFacts']) {
    test('pending ' + fn + ' in A neither blocks B nor unlocks a duplicate B send', async () => {
        const {w, el, calls, settle} = panel();
        const sends = () => calls.filter(c => c.url === '/api/chat');
        el('api-chat-message').value = 'Atlas';
        w[fn]();
        const old = calls.at(-1);
        await settle('B');
        el('api-chat-message').value = 'Birch';
        w.sendLocalModelChat();
        assert.equal(sends().length, 2);
        const current = calls.at(-1);
        assert.equal(current.body.conversation_id, 'B');
        old.reply({success: true, conversation_id: 'A', reply: 'Atlas'});
        await tick();
        w.sendLocalModelChat();
        assert.equal(sends().length, 2);
        current.reply({success: true, conversation_id: 'B', reply: 'Birch'});
        await tick();
        assert.equal(el('api-chat-result').textContent, 'Birch');
        assert.equal(w._chatPending, false);
    });
}

test('a delayed list cannot clear a new conversation selection', async () => {
    const {w, el, calls, settle} = panel();
    const sel = el('conversation-select');
    Object.defineProperty(sel, 'innerHTML', {set() { this.value = ''; }});
    sel.appendChild = option => { if (option.selected) sel.value = option.value; };
    w.refreshConversations();
    const old = calls.at(-1);
    w.startNewConversation();
    const create = calls.at(-1);
    await settle('B', create);
    const current = calls.filter(c => c.url === '/api/conversations' && c.method === 'GET').at(-1);
    current.reply({conversations: [{conversation_id: 'B'}]});
    await tick();
    old.reply({conversations: [{conversation_id: 'A'}]});
    await tick();
    assert.equal(sel.value, 'B');
});

test('old step controls do not dispatch mutations during a switch', () => {
    const {w, calls, resume} = panel();
    resume('B');
    w.reopenTaskStep('first');
    w.completeTaskStep('second');
    w.saveConversationCheckpoint();
    assert.equal(calls.length, 1);
});
