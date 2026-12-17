// Run with node --test tests/test_plan_application.js or --payload for the Python route test.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const src = fs.readFileSync(path.join(__dirname, '../project_guardian/ui_control_panel.py'), 'utf8');
const start = src.indexOf('        window.loadChatHistory = function(');
const end = src.indexOf('        window.refreshWalletAccounts = function(', start);
assert.ok(start > 0 && end > start);
const script = new vm.Script(src.slice(start, end).replaceAll('\\\\', '\\'));
const tick = () => new Promise(resolve => setImmediate(resolve));
const planned = [
    {capability: 'local.documents.search', expected_outcome: 'Find exhibition agreement', depends_on: []},
    {capability: 'local.documents.search', expected_outcome: 'Find installer confirmation', depends_on: [0]}
];
async function panel() {
    const elements = new Map(), calls = [];
    const field = () => ({value: '', textContent: '', style: {}, checked: false, appendChild() {}});
    const el = id => {
        if (!elements.has(id)) elements.set(id, field());
        return elements.get(id);
    };
    const w = {_activeConversationId: 'A', _escapeHtml: String};
    const fetch = (url, opts = {}) => new Promise(resolve => {
        calls.push({url, body: JSON.parse(opts.body || '{}'),
            reply: (data, status = 200) => resolve({ok: status < 400, status, json: async () => data})});
    });
    script.runInNewContext({window: w, fetch, addLog() {}, CONTAINED_DASHBOARD: true,
        restrictedReady: () => true, restrictedHeaders: () => ({}),
        document: {getElementById: el, createElement: field}});
    el('conversation-select').value = 'A';
    el('task-state-expected-revision').value = '0';
    el('plan-goal-input').value = 'Prepare an exhibition';
    w.proposeCapabilityPlan();
    calls.at(-1).reply({success: true, validated: {steps: planned}});
    await tick();
    return {w, el, calls};
}

async function payload() {
    const {w, calls} = await panel();
    w.applyValidatedPlanToTaskState();
    assert.equal(calls.at(-1).url, '/api/conversations/A/task-state');
    assert.equal(calls.length, 2);
    return calls.at(-1).body;
}
if (process.argv.includes('--payload')) {
    payload().then(body => process.stdout.write(JSON.stringify(body)));
} else {
    const {test} = require('node:test');
    test('Apply sends structure to the ordinary task route with no tool grants', async () => {
        const body = await payload();
        assert.deepEqual(body.validated_steps, planned);
        assert.equal(body.expected_revision, 0);
        assert.equal(body.outstanding_steps.length, 2);
        assert.equal(body.authorize_documents_search, undefined);
    });
    test('manual save never silently re-applies a previous plan', async () => {
        const {w, el, calls} = await panel();
        el('task-state-outstanding').value = 'Review';
        el('task-state-next-action').value = 'Review';
        w.saveTaskState();
        assert.equal(calls.at(-1).body.validated_steps, undefined);
        assert.deepEqual(calls.at(-1).body.outstanding_steps, ['Review']);
    });
    test('plan and revision must still belong to the active project', async () => {
        for (const change of [p => { p.w._activeConversationId = 'B'; },
            p => { p.el('task-state-expected-revision').value = '1'; },
            p => { p.el('plan-goal-input').value = 'Plan a reunion'; }]) {
            const p = await panel();
            change(p);
            p.w.applyValidatedPlanToTaskState();
            assert.equal(p.calls.length, 1);
        }
    });
    test('manual ranking refresh sends independent roots only', async () => {
        const {w, calls} = await panel();
        w.rankCapabilitiesForGoal();
        assert.deepEqual(calls.at(-1).body.candidates.map(s => s.expected_outcome), ['Find exhibition agreement']);
    });
    test('blocked dependent step is identified and cannot be checked off or run', async () => {
        const {w, el, calls} = await panel();
        const ids = ['step_aaaaaaaaaaaa', 'step_bbbbbbbbbbbb'];
        const load = w.loadTaskStatePanel('A');
        calls.at(-1).reply({success:true, blocked_plan_steps: [ids[1]], conversation:{
            conversation_id:'A', task_steps:planned.map((step, n) => ({
                ...step, step_id:ids[n], description:step.expected_outcome, status:'pending',
                prerequisite_step_ids:n ? [ids[0]] : []}))}});
        await load;
        const list = el('task-steps-list').innerHTML;
        assert.match(list, /Waiting for verified step 1/);
        assert.match(list, /executeBoundStep\('step_aaaaaaaaaaaa'\)/);
        assert.doesNotMatch(list, /(?:executeBoundStep|completeTaskStep)\('step_bbbbbbbbbbbb'\)/);
    });
    test('old ranking refresh cannot replace a newer proposal for the same goal', async () => {
        const {w, el, calls} = await panel();
        w.rankCapabilitiesForGoal();
        const oldRefresh = calls.at(-1);
        w.proposeCapabilityPlan();
        const root = {capability: 'calculator.labor', expected_outcome: 'Compute costs', depends_on: []};
        calls.at(-1).reply({success: true, recommended_capability: root.capability, capability_ranking:[root],
            validated: {steps: [root, {...planned[0], depends_on:[0]}]}});
        await tick();
        oldRefresh.reply({success:true, recommended_capability: planned[0].capability, alternatives: [planned[0]]});
        await tick();
        assert.match(el('plan-ranking-view').textContent, /calculator\.labor/);
        assert.doesNotMatch(el('plan-ranking-view').textContent, /local\.documents\.search/);
    });
    test('refresh cannot reuse an obsolete plan after changing the goal or revision', async () => {
        for (const key of ['plan-goal-input','task-state-expected-revision']) {
            const {w, el, calls} = await panel();
            el(key).value = '2';
            w.rankCapabilitiesForGoal();
            assert.equal(calls.length, 1);
        }
    });
    test('refresh while re-proposing does not submit fallback candidates', async () => {
        const {w, calls} = await panel();
        w.proposeCapabilityPlan();
        w.rankCapabilitiesForGoal();
        assert.equal(calls.length, 2);
    });
}
