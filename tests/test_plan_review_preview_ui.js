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
test('failed record review shows the heading hint only on the same task after refresh', async () => {
    for (const switchTask of [false, true]) {
        const p = panel(); await p.load();
        p.field('authorize-step-compose-extract-records').checked = true;
        p.field('authorize-step-record').checked = true;
        const running = p.window.executeBoundStep('step1');
        const request = p.take('/api/conversations/A/task-steps/step1/execute');
        assert.equal(request.body.authorize_compose_extract_records, true);
        assert.equal(p.field('authorize-step-compose-extract-records').checked, false);
        const error = 'Check column 3 for quantity.';
        request.reply({success:false, saved:true, failure_recorded:true,
            capability:'compose.extract_records', checkpoint_saved:false, error});
        await tick();
        const reload = p.take('/api/conversations/A');
        if (switchTask) p.window._activeConversationId = 'B';
        reload.reply({success:true,conversation:{conversation_id:'A',checkpoint_revision:2,
            objective:goal,completion_condition:condition,outstanding_steps:['Extract']}});
        await running;
        const text = p.field('task-state-save-status').textContent;
        assert.equal(text.includes(error), !switchTask);
        assert.equal(text.includes('Step still pending'), !switchTask);
        assert.equal(p.calls.length, 0);
    }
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


const batch = 'b'.repeat(32);
const sequence = 'a'.repeat(32), verification = 'c'.repeat(32);
const offline = {...result, review_status:'offline', planner_calls:1, review_calls:0,
    authorization_granted:false, offline_review:{batch_id:batch,
        sequencing:'Order question\n'+JSON.stringify({request_id:sequence,advice:{decision:'defer',step:null,reason:null}}),
        verification:'Check question\n'+JSON.stringify({request_id:verification,advice:{decision:'defer',operation:null,check:null}})
    }};
const checked = {success:true, executed:false, authorization_granted:false,
    advice:{sequencing:{status:'check',advice:'Step 1 — Check inputs.'},verification:{status:'deferred'}}};

test('manual offline preparation is opt-in, bounded and invalidated on refresh', async () => {
    const p = panel(); await p.load();
    p.window.proposeCapabilityPlan(false,false,true);
    const q = p.take('/api/composition/propose');
    assert.equal(q.body.prepare_offline_review,true);
    assert.equal(q.body.run_local_reviews,undefined);
    assert.equal(q.body.preview_review_prompts,undefined);
    p.window.proposeCapabilityPlan(false,false,true);
    assert.equal(p.calls.length,0);
    q.reply(offline); await tick();
    assert.equal(p.field('plan-offline-review').hidden,false);
    assert.equal(p.field('plan-offline-sequencing').value,offline.offline_review.sequencing);
    assert.equal(p.calls.length,0);
    p.field('plan-offline-sequencing-reply').value='manual reply';
    await p.load(3);
    assert.equal(p.field('plan-offline-review').hidden,true);
    assert.equal(p.field('plan-offline-sequencing').value,'');
    assert.equal(p.field('plan-offline-sequencing-reply').value,'');
    assert.equal(p.window._offlinePlanPair,null);
});

test('offline reply checked only on explicit click, at most one in flight, consumed and cleared', async () => {
    const p = panel(); await p.load();
    p.window.proposeCapabilityPlan(false,false,true);
    p.take('/api/composition/propose').reply(offline); await tick();
    p.field('plan-offline-sequencing-reply').value='order reply';
    p.field('plan-offline-verification-reply').value='check reply';
    assert.equal(p.calls.length,0);
    let pending=p.window.receiveOfflinePlanReviews();
    const q=p.take('/api/composition/receive-reviews');
    assert.deepEqual(q.body,{conversation_id:'A',batch_id:batch,sequencing:'order reply',verification:'check reply'});
    await p.window.receiveOfflinePlanReviews();
    assert.equal(p.calls.length,0);
    q.reply(checked); await pending;
    assert.match(p.field('plan-review-result').textContent,/Checked advisory only/);
    assert.equal(p.field('plan-offline-review').hidden,true);
    assert.equal(p.field('plan-offline-verification-reply').value,'');
    await p.window.receiveOfflinePlanReviews();
    assert.equal(p.calls.length,0);
});

test('invalid shape or delayed return cannot show false offline readiness', async () => {
    const p = panel(); await p.load();
    p.window.proposeCapabilityPlan(false,false,true);
    p.take('/api/composition/propose').reply({...offline,offline_review:{...offline.offline_review,
        verification:offline.offline_review.sequencing}});
    await tick();
    assert.equal(p.field('plan-offline-review').hidden,true);
    assert.equal(p.window._offlinePlanPair,null);
    p.window.proposeCapabilityPlan(false,false,true);
    p.take('/api/composition/propose').reply(offline); await tick();
    p.field('plan-offline-sequencing-reply').value='order reply';
    p.field('plan-offline-verification-reply').value='check reply';
    const pending=p.window.receiveOfflinePlanReviews();
    const q=p.take('/api/composition/receive-reviews');
    await p.load(4);
    q.reply(checked); await pending;
    assert.equal(p.field('plan-review-result').textContent,'');
    assert.equal(p.field('plan-offline-review').hidden,true);
});
