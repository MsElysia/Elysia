/* Run the embedded dashboard with controlled response ordering and no server. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const goal = 'Compare fixture quotes';
const condition = 'Show both totals';
const result = {success: true, validated: {objective: goal, constraints: [], steps: [
    {capability: 'local.documents.search', expected_outcome: 'Find quotes'}
]}};

function panel(id = 'A') {
    const elements = new Map(), calls = [];
    function field(key) {
        if (!elements.has(key)) elements.set(key, {value: '', textContent: '', style: {}, appendChild() {}});
        return elements.get(key);
    }
    const document = {getElementById: field, createElement: () => ({})};
    const window = {_activeConversationId: id, invalidateDocumentAssociationReviews() {}};
    function containedWorkflowFetch(url, options = {}) {
        return new Promise((resolve, reject) => calls.push({
            url, body: options.body && JSON.parse(options.body), reject,
            reply: data => resolve({ok: true, status: 200, json: async () => data})
        }));
    }
    function embedded(start, end) {
        const i = source.indexOf('        ' + start), j = source.indexOf('        ' + end, i);
        assert(i >= 0 && j > i);
        return source.slice(i,j).replace(/\\\\/g,'\\');
    }
    eval(embedded('window.setDocumentReviewConversation =', 'var documentConversationSelect ='));
    eval(embedded('window.refreshConversations =', 'window.evaluateSelectedPlanStep ='));
    function take(url) {
        assert.equal(calls.length, 1);
        const call = calls.shift();
        assert.equal(call.url, url);
        return call;
    }
    async function load(revision = 2) {
        const cid = window._activeConversationId;
        const pending = window.loadTaskStatePanel(cid);
        take('/api/conversations/' + cid).reply({success: true, conversation: {
            conversation_id: cid, checkpoint_revision: revision, objective: goal,
            completion_condition: condition, outstanding_steps: ['Unchanged']
        }});
        await pending;
        assert.equal(field('task-state-expected-revision').value, String(revision));
    }
    function propose() {
        window.proposeCapabilityPlan();
        return take('/api/composition/propose');
    }
    async function ready() {
        propose().reply(result);
        await tick();
        assert(window._planValidated);
    }
    return {window, calls, field, load, propose, ready, take};
}

// Shared by the Node assertions and authenticated Flask bridge.
async function manualSaveMatrix(a = 'A', b = 'B') {
    const p = panel(a);
    await p.load(0);
    p.field('task-state-outstanding').value = 'Synthetic A-only work';
    p.field('task-state-next-action').value = 'Synthetic A-only next action';
    p.window.loadChatHistory = () => {};
    p.field('conversation-select').value = b;
    p.window.resumeSelectedConversation();
    p.take('/api/conversations/' + b + '/resume').reply({
        success: true, conversation_id: b, continuity_recovered: true
    });
    await tick();
    const refresh = p.take('/api/conversations/' + b);
    function capture() {
        p.window.saveTaskState();
        assert(p.calls.length <= 1);
        const call = p.calls.shift();
        return {request: call ? {url: call.url, body: call.body} : null,
            status: p.field('task-state-save-status').textContent,
            outstanding: p.field('task-state-outstanding').value,
            next: p.field('task-state-next-action').value};
    }
    const pending = capture();
    refresh.reject(new Error('fixture failed refresh'));
    await tick();
    const failed = capture();
    await p.load(0);
    p.field('task-state-outstanding').value = 'Synthetic B-only work';
    p.field('task-state-next-action').value = 'Synthetic B-only next action';
    const normal = capture();
    const retry = capture(); // No acknowledged response: same snapshot and payload.
    return {pending, failed, normal, retry};
}

test('a pending or failed refresh blocks Apply and new proposals until recovery', async () => {
    const p = panel();
    await p.load();
    await p.ready();
    const pending = p.window.loadTaskStatePanel('A');
    const request = p.take('/api/conversations/A');
    p.window.applyValidatedPlanToTaskState();
    assert.equal(p.calls.length, 0);
    p.window.proposeCapabilityPlan();
    assert.equal(p.calls.length, 0);
    request.reject(new Error('fixture'));
    await pending;
    p.window.applyValidatedPlanToTaskState();
    p.window.proposeCapabilityPlan();
    assert.equal(p.calls.length, 0);
    assert.equal(p.field('task-state-outstanding').value, 'Unchanged');
    await p.load(3);
    await p.ready();
    p.window.applyValidatedPlanToTaskState();
    assert.equal(p.take('/api/conversations/A/task-state').body.expected_revision, 3);
});

for (const revision of [2, 3]) {
    test('refresh to revision ' + revision + ' discards the preceding proposal', async () => {
        const p = panel();
        await p.load();
        await p.ready();
        await p.load(revision);
        p.window.applyValidatedPlanToTaskState();
        assert.equal(p.calls.length, 0);
        assert(!p.window._planValidated);
        assert.equal(p.field('plan-validated-view').textContent, '');
        assert.match(p.field('plan-progress-status').textContent, /propose/i);
    });
}

test('a late proposal or error cannot replace a newer view', async () => {
    const p = panel();
    await p.load();
    const old = p.propose(), failed = p.propose();
    await p.load(3);
    await p.ready();
    const status = p.field('plan-progress-status').textContent;
    old.reply({success: false, error: 'obsolete'});
    failed.reject(new Error('obsolete'));
    await tick();
    assert.equal(p.field('plan-progress-status').textContent, status);
    p.window.applyValidatedPlanToTaskState();
    assert.equal(p.take('/api/conversations/A/task-state').body.expected_revision, 3);
});

test('revision zero saves the original condition locally without sending it to the model', async () => {
    const p = panel();
    await p.load(0);
    const request = p.propose();
    assert(!JSON.stringify(request.body).includes(condition));
    request.reply(result);
    await tick();
    p.window.applyValidatedPlanToTaskState();
    const {body} = p.take('/api/conversations/A/task-state');
    assert.equal(body.expected_revision, 0);
    assert.equal(body.plan_context.completion_condition, condition);
    assert.deepEqual(body.validated_steps, result.validated.steps);
    assert.equal(p.field('task-state-outstanding').value, 'Unchanged');
});

test('a pending create cannot take over another conversation', async () => {
    const p = panel('');
    p.field('plan-goal-input').value = goal;
    await p.ready();
    p.window.applyValidatedPlanToTaskState();
    const create = p.take('/api/conversations');
    p.window.setDocumentReviewConversation('B');
    create.reply({conversation_id: 'late'});
    await tick();
    assert.equal(p.window._activeConversationId, 'B');
    assert.equal(p.calls.length, 0);
    assert.equal(p.field('plan-goal-input').value, '');
});

test('a current new plan uses the condition sent at creation', async () => {
    const p = panel('');
    p.field('plan-goal-input').value = goal;
    await p.ready();
    p.window.applyValidatedPlanToTaskState();
    const create = p.take('/api/conversations');
    create.reply({conversation_id: 'new', conversation: {checkpoint_revision: 0}});
    await tick();
    assert.equal(p.calls.pop().url, '/api/conversations'); // Refresh the conversation list.
    const {body} = p.take('/api/conversations/new/task-state');
    assert.equal(body.plan_context.completion_condition, create.body.completion_condition);
    assert.equal(body.expected_revision, 0);
});

for (const action of ['startNewConversation', 'resumeSelectedConversation']) {
    test('old plan cannot be applied during ' + action, async () => {
        const p = panel();
        await p.load();
        await p.ready();
        p.field('conversation-select').value = 'B';
        p.window[action]();
        assert.equal(p.calls.length, 1);
        p.window.applyValidatedPlanToTaskState();
        p.window.proposeCapabilityPlan();
        assert.equal(p.calls.length, 1);
    });
}

for (const success of [true, false]) {
    test('a previous save cannot update another conversation, success=' + success, async () => {
        const p = panel();
        await p.load();
        await p.ready();
        p.window.applyValidatedPlanToTaskState();
        const save = p.take('/api/conversations/A/task-state');
        p.window.setDocumentReviewConversation('B');
        await p.load();
        const view = p.field('conversation-checkpoint-view');
        view.textContent = 'B checkpoint';
        if (success) save.reply({success: true, checkpoint: {revision: 3, objective: 'Private A'}});
        else save.reject(new Error('Private A'));
        await tick();
        assert.equal(view.textContent, 'B checkpoint');
        assert.equal(p.field('task-state-save-status').textContent, '');
        assert.equal(p.calls.length, 0);
    });
}

test('double Apply only creates once and an explicit refusal allows retry', async () => {
    const p = panel('');
    p.field('plan-goal-input').value = goal;
    await p.ready();
    p.window.applyValidatedPlanToTaskState();
    p.window.applyValidatedPlanToTaskState();
    p.take('/api/conversations').reply({success: false, error: 'fixture'});
    await tick();
    p.window.applyValidatedPlanToTaskState();
    p.take('/api/conversations');
});

test('A to B to A without a successful refresh cannot revive an old proposal or save', async () => {
    const p = panel();
    await p.load(0);
    await p.ready();
    p.window.applyValidatedPlanToTaskState();
    const save = p.take('/api/conversations/A/task-state');
    p.window.setDocumentReviewConversation('B');
    p.window.setDocumentReviewConversation('A');
    const view = p.field('conversation-checkpoint-view');
    view.textContent = 'Current A view';
    save.reply({success: true, checkpoint: {revision: 1, objective: 'Old A'}});
    await tick();
    assert.equal(view.textContent, 'Current A view');
    p.window.applyValidatedPlanToTaskState();
    p.window.proposeCapabilityPlan();
    assert.equal(p.calls.length, 0);
    await p.load(1);
    await p.ready();
    p.window.applyValidatedPlanToTaskState();
    assert.equal(p.take('/api/conversations/A/task-state').body.expected_revision, 1);
});

test('a superseded save response cannot refresh or replace the current save', async () => {
    const p = panel();
    await p.load();
    p.field('task-state-next-action').value = 'First';
    p.window.saveTaskState();
    const first = p.take('/api/conversations/A/task-state');
    p.field('task-state-next-action').value = 'Second';
    p.window.saveTaskState();
    const second = p.take('/api/conversations/A/task-state');
    const status = p.field('task-state-save-status');
    const view = p.field('conversation-checkpoint-view');
    view.textContent = 'Original checkpoint';
    first.reply({success: true, checkpoint: {revision: 3, objective: 'Earlier result'}});
    await tick();
    assert.equal(p.calls.length, 0);
    assert.equal(view.textContent, 'Original checkpoint');
    assert.match(status.textContent, /Saving/);
    second.reply({success: false, error: 'Current revision changed'});
    await tick();
    assert.match(status.textContent, /Current revision changed/);
});


test('manual Save cannot dispatch former task fields while new task refresh is pending or failed', async () => {
    const matrix = await manualSaveMatrix();
    for (const mode of ['pending', 'failed']) {
        assert.equal(matrix[mode].request, null);
        assert.match(matrix[mode].status, /reload|refresh/i);
        assert.equal(matrix[mode].outstanding, 'Synthetic A-only work');
        assert.equal(matrix[mode].next, 'Synthetic A-only next action');
    }
    assert.equal(matrix.normal.request.url, '/api/conversations/B/task-state');
    assert.equal(matrix.normal.request.body.next_safe_action, 'Synthetic B-only next action');
    assert.deepEqual(matrix.retry.request, matrix.normal.request);
});

test('same-conversation refresh, invalid response and late refresh cannot admit a manual save', async () => {
    const p = panel();
    await p.load(0);
    p.field('task-state-next-action').value = 'Existing edit';
    const pending = p.window.loadTaskStatePanel('A');
    const first = p.take('/api/conversations/A');
    p.window.saveTaskState();
    assert.equal(p.calls.length, 0);
    first.reply({success: true, conversation: {conversation_id: 'B', checkpoint_revision: 0}});
    await pending;
    p.window.saveTaskState();
    assert.equal(p.calls.length, 0);
    const older = p.window.loadTaskStatePanel('A');
    const oldReq = p.take('/api/conversations/A');
    const latest = p.window.loadTaskStatePanel('A');
    const latestReq = p.take('/api/conversations/A');
    latestReq.reject(new Error('Latest failed'));
    await latest;
    oldReq.reply({success: true, conversation: {conversation_id: 'A', checkpoint_revision: 0,
        objective: goal, outstanding_steps: ['Obsolete'], next_safe_action: 'Obsolete'}});
    await older;
    p.window.saveTaskState();
    assert.equal(p.calls.length, 0);
    await p.load(0);
    p.field('task-state-next-action').value = 'Current edit';
    p.window.saveTaskState();
    assert.equal(p.take('/api/conversations/A/task-state').body.next_safe_action, 'Current edit');
});

test('manual Save rejects invalid form revision, navigation, reopen and A-B-A without refresh', async () => {
    const p = panel();
    await p.load(0);
    p.field('task-state-next-action').value = 'Current edit';
    for (const invalid of ['1', '0junk', '', '-1']) {
        p.field('task-state-expected-revision').value = invalid;
        p.window.saveTaskState();
        assert.equal(p.calls.length, 0);
    }
    p.field('task-state-expected-revision').value = '0';
    p.window._estimateReopenPending.add('A');
    p.window.saveTaskState();
    assert.equal(p.calls.length, 0);
    p.window._estimateReopenPending.delete('A');
    p.window.setDocumentReviewConversation('A', true);
    p.window.saveTaskState();
    assert.equal(p.calls.length, 0);
    p.window.setDocumentReviewConversation('B');
    p.window.setDocumentReviewConversation('A');
    p.window.saveTaskState();
    assert.equal(p.calls.length, 0);
    await p.load(0);
    p.field('task-state-next-action').value = 'Fresh edit';
    p.window.saveTaskState();
    assert.equal(p.take('/api/conversations/A/task-state').body.next_safe_action, 'Fresh edit');
});

test('render failure cannot mark an incomplete task form ready to save', async () => {
    const p = panel();
    await p.load(0);
    p.field('task-state-next-action').value = 'Previous form';
    const pending = p.window.loadTaskStatePanel('A');
    p.take('/api/conversations/A').reply({success: true, conversation: {
        conversation_id: 'A', checkpoint_revision: 0, objective: goal,
        outstanding_steps: 'Malformed non-array'
    }});
    await pending;
    p.window.saveTaskState();
    assert.equal(p.calls.length, 0);
    assert.match(p.field('task-state-save-status').textContent, /reload|refresh/i);
});
