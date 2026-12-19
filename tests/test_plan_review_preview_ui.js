/* Exercise the actual embedded proposal code without network or storage. */
const fs = require('node:fs');
const assert = require('node:assert/strict');
const source = fs.readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const from = source.indexOf('        window._planValidated = null;');
const to = source.indexOf('        window.evaluateSelectedPlanStep =', from);
assert(from >= 0 && to > from);
const fields = new Map(), queue = [], requests = [];
const document = {getElementById(id) {
    if (!fields.has(id)) fields.set(id, {value: '', textContent: ''});
    return fields.get(id);
}};
const el = id => document.getElementById(id);
const window = {_activeConversationId: 'A', _taskStateLoadGeneration: 1,
    invalidateDocumentAssociationReviews() {},
    _currentTaskConversation: () => window._activeConversationId};
function Option(text, value) { this.text = text; this.value = value; }
const containedWorkflowFetch = (url, request) => new Promise(resolve => {
    assert(['/api/composition/propose', '/api/conversations', '/api/local-model/capabilities'].includes(url));
    if (url === '/api/composition/propose') {
        requests.push(JSON.parse(request.body));
        assert.equal(JSON.parse(request.body).preview_review_prompts, true);
    }
    queue.push(data => resolve({status: 200, json: async () => data}));
});
eval(source.slice(from, to).replace(/\\\\/g, '\\'));
eval(source.slice(source.indexOf('        window.setDocumentReviewConversation ='),
                  source.indexOf('        var documentConversationSelect =')));
const tick = () => new Promise(resolve => setImmediate(resolve));
const panel = el('plan-review-preview'), order = el('plan-order-prompt'), check = el('plan-check-prompt');
const goal = el('plan-goal-input');
function send(review) {
    window.proposeCapabilityPlan(review);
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
    assert.deepEqual(requests.at(-1), {goal: goal.value, preview_review_prompts: true});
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
    const advice = el('plan-review-result'), button = el('plan-review-run');
    const select = el('plan-review-checker');
    select.options = [new Option('Default', '')];
    select.add = option => select.options.push(option);
    window.loadPlanCheckers();
    queue.shift()({ok: true, local_model: {model: 'first', installed_models: ['first', 'other']}});
    await tick();
    assert.deepEqual(select.options.map(o => o.value), ['', 'other']);
    select.value = 'other';
    const finish = send(true);
    assert.deepEqual(requests.at(-1), {goal: goal.value, preview_review_prompts: true,
        run_local_reviews: true, checker_model: 'other'});
    window.proposeCapabilityPlan(true);
    assert(button.disabled && select.disabled && !queue.length);
    const reviewed = {...result('reviewed'), local_review: {
        status: 'partial', same_model_name: false,
        sequencing: {status: 'check', model: 'first', advice: 'Step 2'},
        verification: {status: 'invalid'}
    }};
    finish(reviewed);
    await tick();
    assert(!button.disabled && !select.disabled);
    assert.match(advice.textContent, /Step 2/);
    assert.match(advice.textContent, /rejected/);
    assert(!advice.innerHTML);
    window._planGoalChanged();
    assert(!advice.textContent);
    select.value = '';
    const pending = send(true);
    assert.equal(requests.at(-1).checker_model, undefined);
    el('task-state-objective').textContent = 'old private objective';
    window.setDocumentReviewConversation('B2');
    pending(reviewed);
    await tick();
    assert(!goal.value && !advice.textContent && !order.value && !check.value);
    assert(!el('plan-progress-status').textContent && !window._planValidated);
    window.proposeCapabilityPlan(true);
    assert.equal(queue.length, 0);
    goal.value = 'new objective';
    send(true)({...result('unsupported'), review_previews: null, local_review: {status: 'unsupported'}});
    await tick();
    assert(panel.hidden && advice.textContent.includes('No review calls'));
    send()({success: false});
    await tick();
    assert(!advice.textContent && !requests.at(-1).run_local_reviews);
    console.log('PASS local model list, one-shot opt-in, partial, unsupported, double click and switch');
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
