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
