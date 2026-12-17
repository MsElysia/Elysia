// Run with node --test tests/test_outcome_review_ui.js. No browser or model required.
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
const notice = {message: 'Review the USD 220.00 overrun.'};
const saved = {success: true, task_review: notice, conversation: {
    conversation_id: 'A', checkpoint_revision: 3, constraints: ['Budget ceiling USD 1700'],
    messages: [{role: 'assistant', content: 'Approved.'}]}};

function panel() {
    const fields = new Map(), calls = [];
    const field = () => ({value: '', textContent: '', style: {}, checked: false, appendChild() {}});
    const el = id => {
        if (!fields.has(id)) fields.set(id, field());
        return fields.get(id);
    };
    const w = {_activeConversationId: 'A', _escapeHtml: String};
    const fetch = (url, opts = {}) => new Promise(resolve => {
        calls.push({url, body: JSON.parse(opts.body || '{}'),
            reply: (data, status = 200) => resolve({ok: status < 400, status, json: async () => data})});
    });
    const scope = {window: w, fetch, addLog() {}, CONTAINED_DASHBOARD: true,
        restrictedReady: () => true, restrictedHeaders: () => ({}),
        document: {getElementById: el, createElement: field}};
    script.runInNewContext(scope);
    el('conversation-select').value = 'A';
    el('task-state-expected-revision').value = '3';
    return {w, el, calls, scope};
}

test('show the host review separately from generated text and on history reload', async () => {
    const {w, el, calls, scope} = panel();
    el('api-chat-message').value = 'Check this quote';
    w.sendLocalModelChat();
    calls[0].reply({success: true, reply: 'Approved.', task_review: notice});
    await tick();
    assert.equal(el('api-chat-result').textContent, notice.message + '\n\nApproved.');
    w.loadChatHistory('A');
    calls.at(-1).reply(saved);
    await tick();
    assert.equal(el('chat-history').textContent, 'Elysia: Approved.\n\n' + notice.message);
    assert.equal(scope.evMetMessage({met: true, task_review: notice}),
        'Tool result verified. ' + notice.message);
});

test('refreshing the task clears a previous warning even if the load fails', async () => {
    const {w, el, calls} = panel();
    const load = w.loadTaskStatePanel('A');
    calls.at(-1).reply(saved);
    await load;
    assert.ok(el('task-state-review-note').textContent.includes(notice.message));
    const retry = w.loadTaskStatePanel('A');
    calls.at(-1).reply({success: false}, 409);
    await retry;
    assert.equal(el('task-state-review-note').textContent, '');
});

test('consume execution grants at dispatch even when execution is rejected', async () => {
    const {w, el, calls} = panel();
    el('authorize-step-record').checked = el('authorize-step-calculator').checked = true;
    w.executeBoundStep('cost');
    assert.equal(calls[0].body.authorize_calculator, true);
    assert.equal(el('authorize-step-record').checked, false);
    assert.equal(el('authorize-step-calculator').checked, false);
    calls[0].reply({success: false}, 409);
    await tick();
    w.executeBoundStep('cost');
    assert.equal(calls.length, 1);
});

test('successful execution shows the review without waiting for a second request', async () => {
    const {w, el, calls} = panel();
    el('authorize-step-record').checked = el('authorize-step-calculator').checked = true;
    w.executeBoundStep('cost');
    calls[0].reply({...saved, receipt: {result: '1920'}});
    await tick();
    assert.ok(el('task-state-save-status').textContent.includes(notice.message));
});

test('manual ranking refresh sends the saved conversation and its revision', async () => {
    const {w, calls} = panel();
    w.rankCapabilitiesForGoal();
    const [request] = calls;
    assert.equal(request.url, '/api/composition/rank-capabilities');
    assert.equal(request.body.conversation_id, 'A');
    assert.equal(request.body.expected_revision, 3);
    assert.equal(request.body.constraints, undefined);
});

test('a verified step can require an alternative without automatic execution', async () => {
    const {w, el, calls} = panel();
    const step = 'step_111122223333';
    w.selectPlanStep(step);
    w.evaluateSelectedPlanStep();
    const review = {...notice, status: 'limit_exceeded'};
    calls[0].reply({success:true, evaluation:{met:true, task_review:review, replanning_recommended:true}});
    await tick();
    assert.match(el('plan-progress-status').textContent, /verified.*220.*Propose replan/i);
    assert.equal(calls.length, 1);
    w.proposeReplanForSelectedStep();
    const evaluation = {met:false, scope:'task_constraint', step_met:true, category:'limit_exceeded'};
    const validated = {steps:[{capability:'calculator.labor', expected_outcome:'Compare a shorter schedule'}]};
    calls[1].reply({success:true, validated, evaluation});
    await tick();
    assert.match(el('plan-replan-view').textContent, /Unmet requirement/);
    assert.equal(calls.length, 2);
    w.applyProposedReplan();
    assert.equal(calls[2].url, '/api/composition/apply-replan');
    assert.deepEqual(calls[2].body, {conversation_id:'A', step_id:step, expected_revision:3, validated, evaluation});
});
