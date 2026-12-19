/* Exercise the actual embedded proposal code without network or storage. */
const fs = require('node:fs');
const assert = require('node:assert/strict');
const source = fs.readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const from = source.indexOf('        window._planValidated = null;');
const to = source.indexOf('        window.evaluateSelectedPlanStep =', from);
assert(from >= 0 && to > from);
const fields = new Map(), queue = [];
const document = {getElementById(id) {
    if (!fields.has(id)) fields.set(id, {value: '', textContent: ''});
    return fields.get(id);
}};
const el = id => document.getElementById(id);
const window = {_activeConversationId: 'A', _taskStateLoadGeneration: 1,
    _currentTaskConversation: () => window._activeConversationId};
const containedWorkflowFetch = (url, request) => new Promise(resolve => {
    assert(['/api/composition/propose', '/api/conversations'].includes(url));
    if (url === '/api/composition/propose') {
        assert.equal(JSON.parse(request.body).preview_review_prompts, true);
    }
    queue.push(data => resolve({status: 200, json: async () => data}));
});
eval(source.slice(from, to).replace(/\\\\/g, '\\'));
const tick = () => new Promise(resolve => setImmediate(resolve));
const panel = el('plan-review-preview'), order = el('plan-order-prompt'), check = el('plan-check-prompt');
const goal = el('plan-goal-input');
function send() {
    window.proposeCapabilityPlan();
    assert.equal(queue.length, 1);
    assert(panel.hidden && !order.value && !check.value);
    return queue.shift();
}
function result(tag) {
    return {success: true, validated: {steps: [{expected_outcome: tag}]}, review_previews: {
        sequencing: {text: tag + ' plan'}, verification: {text: tag + ' check'}
    }};
}
(async () => {
    goal.value = 'synthetic private task';
    send()(result('first'));
    await tick();
    assert(!panel.hidden && !panel.open);
    assert.equal(order.value, 'first plan');
    assert.equal(check.value, 'first check');
    const late = send();
    const fresh = send();
    fresh(result('current'));
    await tick();
    late(result('obsolete'));
    await tick();
    assert.equal(order.value, 'current plan');
    goal.value = 'changed';
    window._planGoalChanged();
    assert(panel.hidden && !check.value && !order.value && !window._planValidated);
    const previous = send();
    window._activeConversationId = 'B';
    previous(result('other project'));
    await tick();
    assert(panel.hidden && !order.value && !check.value);
    send()({success: true, validated: {steps: []}, review_previews: null});
    await tick();
    assert(panel.hidden && !order.value);
    send()({success: false, error: 'no preview'});
    await tick();
    assert(panel.hidden && !check.value && !window._planValidated);
    let saves = 0;
    window.saveTaskState = () => ++saves;
    window.setDocumentReviewConversation = id => {window._activeConversationId = id;};
    send()(result('accepted'));
    await tick();
    window.applyValidatedPlanToTaskState();
    assert.equal(saves, 1);
    el('task-state-outstanding').value = '';
    window._activeConversationId = 'C';
    window.applyValidatedPlanToTaskState();
    assert.equal(saves, 1);
    assert(!el('task-state-outstanding').value);
    window._invalidateRecommendation();
    assert(!window._planValidated && !order.value && panel.hidden);
    window._activeConversationId = '';
    send()(result('new conversation'));
    await tick();
    window.applyValidatedPlanToTaskState();
    assert.equal(queue.length, 1);
    window._activeConversationId = 'D';
    queue.shift()({conversation_id: 'late-create'});
    await tick();
    assert.equal(window._activeConversationId, 'D');
    assert.equal(saves, 1);
    assert.equal(queue.length, 0);
    console.log('PASS two local previews, no extra fetch, edit, late reply, switch, unavailable and failure');
})().catch(error => {console.error(error); process.exitCode = 1;});
