/* Run the embedded dashboard with controlled response ordering and no server. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const rendered = process.env.ELYSIA_TEST_RENDERED_DASHBOARD;
const source = require('node:fs').readFileSync(rendered || 'project_guardian/ui_control_panel.py', 'utf8');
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
    function Option(text, value) { this.text = text; this.value = value; }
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
        return rendered ? source.slice(i,j) : source.slice(i,j).replace(/\\\\/g,'\\');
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


const preview = {...result, review_status: 'preview', review_calls: 0, review_previews: {
    sequencing: {text: 'order'}, verification: {text: 'check'}
}};
test('ordinary stays opt-out; explicit preview uses loaded revision; late refresh discarded', async () => {
    const p = panel(); await p.load();
    const ordinary = p.propose();
    assert.equal(ordinary.body.preview_review_prompts, undefined);
    ordinary.reply(result); await tick();
    p.window.proposeCapabilityPlan(false, true);
    const q = p.take('/api/composition/propose');
    assert.equal(q.body.expected_revision, 2);
    assert.equal(q.body.completion_condition, condition);
    assert.equal(q.body.preview_review_prompts, true);
    q.reply(preview); await tick();
    assert.equal(p.field('plan-order-prompt').value, 'order');
    p.window.proposeCapabilityPlan(false, true);
    const late = p.take('/api/composition/propose');
    await p.load(3);
    late.reply(preview); await tick();
    assert.equal(p.field('plan-order-prompt').value, '');
    assert.equal(p.window._planValidated, null);
});
test('checker inventory and review cannot cross conversation or revision; same-name label', async () => {
    const p = panel(); await p.load();
    const select = p.field('plan-review-checker');
    select.options = [{value: ''}]; select.add = o => select.options.push(o);
    p.window.loadPlanCheckers();
    const late = p.take('/api/local-model/capabilities');
    await p.load(3);
    late.reply({ok: true, local_model: {installed_models: ['stale']}});
    await tick(); assert.equal(select.options.length, 1);
    p.window.loadPlanCheckers();
    p.take('/api/local-model/capabilities').reply({ok: true, local_model: {installed_models: ['valid', 'http://remote', 'cloud'] }});
    await tick(); assert.deepEqual(select.options.map(o => o.value), ['', 'valid']);
    select.value = 'valid';
    p.window.proposeCapabilityPlan(true, true);
    const q = p.take('/api/composition/propose');
    assert.equal(q.body.checker_model, 'valid');
    assert.equal(q.body.run_local_reviews, true);
    p.window.proposeCapabilityPlan(true, true);
    assert.equal(p.calls.length, 0);
    q.reply({...preview, review_status: 'partial', review_calls: 2, local_review: {
        same_model_name: true, sequencing: {status: 'check', advice: 'Check inputs'}, verification: {status: 'invalid'}
    }});
    await tick();
    assert.match(p.field('plan-review-result').textContent, /Same model repeated/);
    assert.match(p.field('plan-review-result').textContent, /Check inputs/);
    p.window.proposeCapabilityPlan(true, true);
    const old = p.take('/api/composition/propose');
    p.window.setDocumentReviewConversation('B');
    p.window.setDocumentReviewConversation('A');
    old.reply(preview); await tick();
    assert.equal(p.field('plan-review-result').textContent, '');
    assert.equal(p.field('plan-check-prompt').value, '');
});

test('preview and review controls cannot dispatch a second in-flight request', async () => {
    const p = panel(); await p.load();
    p.window.proposeCapabilityPlan(false, true);
    const q = p.take('/api/composition/propose');
    assert.equal(p.field('plan-review-preview-run').disabled, true);
    assert.equal(p.field('plan-review-run').disabled, true);
    p.window.proposeCapabilityPlan(false, true);
    p.window.proposeCapabilityPlan(true, true);
    p.window.proposeCapabilityPlan();
    assert.equal(p.calls.length, 0);
    q.reply(preview); await tick();
    assert.equal(p.field('plan-review-preview-run').disabled, false);
    p.window.proposeCapabilityPlan(true, true);
    const reviewed = p.take('/api/composition/propose');
    reviewed.reply({...preview, review_status: 'partial', review_calls: 2, local_review: {
        same_model_name: false, sequencing: {status: 'check', advice: 'Check inputs'},
        verification: {status: 'invalid'}
    }});
    await tick();
    assert.match(p.field('plan-review-result').textContent, /independent verification is not established/);
});

async function openOfflineReview(p) {
    await p.load();
    p.window.proposeCapabilityPlan(false, true, true);
    const proposal = p.take('/api/composition/propose');
    assert.equal(proposal.body.prepare_offline_review, true);
    assert.equal(proposal.body.preview_review_prompts, true);
    assert.equal(proposal.body.run_local_reviews, undefined);
    proposal.reply({...result, review_status: 'offline', review_calls: 0, offline_review: {
        batch_id: 'local', sequencing: 'review order', verification: 'review evidence'
    }});
    await tick();
    assert.equal(p.field('plan-offline-box').hidden, false);
    assert.equal(p.field('offline-sequencing').value, 'review order');
    assert.equal(p.field('offline-verification').value, 'review evidence');
    p.field('answer-sequencing').value = 'first reply';
    await p.window.checkOfflineReviews();
    assert.equal(p.calls.length, 0);
    p.field('answer-verification').value = 'second reply';
}

test('paired replies stay local, incomplete pairs wait, accepted advice is displayed once', async () => {
    const p = panel();
    await openOfflineReview(p);
    const pending = p.window.checkOfflineReviews();
    const inbound = p.take('/api/composition/receive-reviews');
    assert.deepEqual(inbound.body, {batch_id: 'local', conversation_id: 'A',
        sequencing:'first reply', verification:'second reply'});
    await p.window.checkOfflineReviews();
    assert.equal(p.calls.length, 0);
    inbound.reply({success:true, advice:{sequencing:{advice:'Check prerequisites'}, verification:{status:'deferred'}}});
    await pending;
    const message = p.field('plan-offline-result').textContent;
    assert.match(message, /Advisory only/);
    assert.match(message, /Check prerequisites/);
    assert.match(message, /Reviewer deferred/);
    assert.equal(p.field('answer-sequencing').value, '');
    assert.equal(p.field('answer-verification').value, '');
    await p.window.checkOfflineReviews();
    assert.equal(p.calls.length, 0);
});

test('switching away and back erases questions and discards a delayed review', async () => {
    const p = panel();
    await openOfflineReview(p);
    const pending = p.window.checkOfflineReviews();
    const inbound = p.take('/api/composition/receive-reviews');
    p.window.setDocumentReviewConversation('B');
    p.window.setDocumentReviewConversation('A');
    inbound.reply({success:true, advice:{sequencing:{advice:'stale'}, verification:{advice:'old'}}});
    await pending;
    assert.equal(p.field('plan-offline-box').hidden, true);
    assert.equal(p.field('plan-offline-result').textContent, '');
    for (const field of ['offline-sequencing','answer-sequencing','offline-verification','answer-verification']) {
        assert.equal(p.field(field).value, '');
    }
});
