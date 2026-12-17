// Offline: node --test tests/test_step_request_scope.js
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../project_guardian/ui_control_panel.py'), 'utf8');
function section(start, end) {
    const a = source.indexOf(start), b = source.indexOf(end, a);
    assert.ok(a >= 0 && b > a, start);
    return source.slice(a, b).replace(/\\\\/g, '\\');
}
const handlers = section('window._taskStateSnapshot = null;', 'window.bindLaborStep = function') +
    section('window.executeBoundStep = function', 'window.reopenTaskStep = function') +
    section('window._planValidated = null;', 'window.lookupSavedFacts = async function');
const grants = Array.from(source.matchAll(/id="(authorize-step-[^"]+)"/g), m => m[1]);
const tick = () => new Promise(resolve => setImmediate(resolve));
const first = 'step_aaaaaaaaaaaa', second = 'step_bbbbbbbbbbbb';
const proposal = reason => ({
    success:true, conversation_id:'A', step_id:first, expected_revision:2,
    evaluation:{met:false, category:'tool_ok_insufficient_evidence', reason},
    validated:{ok:true, objective:'Find the hourly rate', revision_reason:reason, executable:false,
        steps:[{capability:'local.documents.search', expected_outcome:'Find the quote'}]}
});

function dashboard() {
    const elements = new Map(), requests = [];
    const el = id => {
        if (!elements.has(id)) elements.set(id, {value:'', style:{}, checked:false, textContent:''});
        return elements.get(id);
    };
    const checked = () => grants.filter(id => el(id).checked);
    const fetch = (url, options) => new Promise((resolve, reject) => requests.push({
        url, body:options && JSON.parse(options.body), checked:checked(), reject,
        reply(data, status=200) {resolve({ok:status < 400, status, json:async () => data});}
    }));
    const w = {_activeConversationId:'A', _escapeHtml:String, refreshConversations:() => requests.push({url:'refresh'})};
    vm.runInNewContext(handlers, {window:w, document:{getElementById:el}, fetch});
    el('task-state-expected-revision').value = '2';
    el('documents-search-folder').value = '/synthetic';
    w.selectPlanStep(first);
    const authorize = () => {
        el('authorize-step-documents').checked = el('authorize-step-record').checked = true;
    };
    const propose = () => {
        w.proposeReplanForSelectedStep();
        const request = requests.shift();
        assert.equal(request.url, '/api/composition/propose-replan');
        return request;
    };
    return {w, el, requests, checked, authorize, propose};
}

test('all step grants are consumed before dispatch, including double click, HTTP and transport failures', async () => {
    assert.equal(grants.length, 9);
    for (const failure of ['rejected','network']) {
        const {w, el, requests, checked} = dashboard();
        grants.forEach(id => {el(id).checked = true;});
        el('allow-labor-calculator').checked = true;
        w.executeBoundStep(first);
        const sent = requests.shift();
        assert.deepEqual(sent.checked, []);
        assert.equal(Object.entries(sent.body).filter(([k,v]) => k.startsWith('authorize_') && v === true).length, 9);
        w.executeBoundStep(first);
        if (failure === 'network') sent.reject(new Error('offline'));
        else sent.reply({success:false, error:'evidence criteria unmet'}, 400);
        await tick();
        assert.deepEqual(checked(), []);
        assert.equal(el('allow-labor-calculator').checked, true);
        w.executeBoundStep(second);
        assert.equal(requests.length, 0);
    }
});

test('a fresh request sends only explicitly checked grants, with no automatic retry', async () => {
    const {w, el, authorize, requests, checked} = dashboard();
    el('authorize-step-record').checked = true;
    w.executeBoundStep(first);
    assert.deepEqual(checked(), []);
    assert.equal(requests.length, 0);
    authorize();
    w.executeBoundStep(first);
    const sent = requests.shift();
    assert.equal(sent.url, '/api/conversations/A/task-steps/' + first + '/execute');
    assert.deepEqual(Object.keys(sent.body).filter(k => sent.body[k] === true),
        ['authorize_documents_search','authorize_record_completion']);
    assert.equal(sent.body.documents_folder, '/synthetic');
    sent.reply({success:true, receipt:{match_count:1}, checkpoint:{revision:3}});
    await tick();
    assert.deepEqual(requests.map(r => r.url), ['/api/conversations/A','refresh']);
    assert.deepEqual(checked(), []);
});

test('late execution replies cannot refresh or overwrite a different conversation', async () => {
    for (const success of [true, false]) {
        const {w, el, authorize, requests} = dashboard();
        authorize();
        w.executeBoundStep(first);
        const sent = requests.shift();
        w._activeConversationId = 'B';
        el('task-state-save-status').textContent = 'B';
        if (success) sent.reply({success:true});
        else sent.reject(new Error('offline'));
        await tick();
        assert.equal(requests.length, 0);
        assert.equal(el('task-state-save-status').textContent, 'B');
    }
});

test('a proposal expires on reselection, refresh, revision change, or a new execution', async () => {
    for (const change of ['step','reload','revision','execution']) {
        const {w, el, authorize, propose, requests, checked} = dashboard();
        propose().reply(proposal('Old'));
        await tick();
        assert.match(el('plan-replan-view').textContent, /Old/);
        if (change === 'step') {
            w.selectPlanStep(second);
            w.selectPlanStep(first);
        } else if (change === 'reload') {
            authorize();
            const loaded = w.loadTaskStatePanel('A');
            const sent = requests.shift();
            assert.deepEqual(sent.checked, []);
            sent.reply({success:true, conversation:{conversation_id:'A', checkpoint_revision:2}});
            await loaded;
            w.selectPlanStep(first);
        } else if (change === 'revision') {
            el('task-state-expected-revision').value = '3';
        } else {
            authorize();
            w.executeBoundStep(first);
            requests.shift().reply({success:false}, 400);
            await tick();
        }
        w.applyProposedReplan();
        assert.equal(requests.length, 0, change);
        assert.deepEqual(checked(), []);
    }
});

test('out-of-order proposals and evaluations cannot replace the latest step review', async () => {
    const {w, el, authorize, propose, requests, checked} = dashboard();
    w.evaluateSelectedPlanStep();
    const evaluation = requests.shift(), old = propose(), latest = propose();
    assert.equal(latest.body.expected_revision, 2);
    const current = proposal('New query');
    latest.reply(current);
    await tick();
    old.reply(proposal('Old query'));
    evaluation.reply(proposal('Old evidence'));
    await tick();
    assert.match(el('plan-replan-view').textContent, /New query/);
    assert.equal(el('plan-eval-view').textContent, '');
    authorize();
    w.applyProposedReplan();
    w.applyProposedReplan();
    assert.deepEqual(checked(), []);
    const sent = requests.shift();
    assert.equal(sent.url, '/api/composition/apply-replan');
    assert.deepEqual(sent.body, {conversation_id:'A', step_id:first, expected_revision:2,
        validated:current.validated, evaluation:current.evaluation});
    w._activeConversationId = 'B';
    sent.reply({success:true});
    await tick();
    assert.equal(requests.length, 0);
});

test('pending, malformed, mismatched and superseded replies cannot enable Apply', async () => {
    for (const change of ['step','identity','refresh','superseded','missing','revision','empty','met','executable']) {
        const {w, propose, requests} = dashboard();
        const pending = propose();
        const data = proposal('Old');
        if (change === 'step') w.selectPlanStep(second);
        if (change === 'identity') data.step_id = second;
        if (change === 'refresh') {
            w.loadTaskStatePanel('A');
            requests.shift().reject(new Error('offline'));
        }
        if (change === 'superseded') propose().reject(new Error('offline'));
        if (change === 'missing') delete data.evaluation;
        if (change === 'revision') data.expected_revision = 1;
        if (change === 'empty') data.validated.steps = [];
        if (change === 'met') data.evaluation.met = true;
        if (change === 'executable') data.validated.executable = true;
        pending.reply(data);
        await tick();
        w.applyProposedReplan();
        assert.equal(requests.length, 0, change);
    }
});

test('current Apply only saves the reviewed plan and refreshes the same task, including after a failed search', async () => {
    const {w, el, authorize, requests, checked, propose} = dashboard();
    authorize();
    w.executeBoundStep(first);
    requests.shift().reply({success:false, error:'evidence criteria unmet'}, 400);
    await tick();
    const current = proposal('Try the catalog');
    propose().reply(current);
    await tick();
    authorize();
    w.applyProposedReplan();
    const sent = requests.shift();
    assert.equal(sent.url, '/api/composition/apply-replan');
    assert.deepEqual(sent.checked, []);
    assert.deepEqual(sent.body.validated, current.validated);
    sent.reply({success:true, authorization_inherited:false});
    await tick();
    const reload = requests.shift();
    assert.equal(reload.url, '/api/conversations/A');
    assert.equal(reload.body, undefined);
    reload.reply({success:true, conversation:{conversation_id:'A', checkpoint_revision:3,
        objective:current.validated.objective, task_steps:[]}});
    await tick();
    assert.equal(el('task-state-objective').textContent, current.validated.objective);
    assert.equal(el('task-state-expected-revision').value, '3');
    assert.equal(el('plan-selected-step').textContent, 'none');
    w.applyProposedReplan();
    assert.deepEqual(checked(), []);
    assert.equal(requests.length, 0);
});

test('a verified fallback still shows the operator review request', async () => {
    const {w, el, requests} = dashboard();
    w.evaluateSelectedPlanStep();
    requests.shift().reply({success:true, conversation_id:'A', step_id:first,
        evaluation:{met:true, review_required:true, reason:'The host assembled a verified fallback.'}});
    await tick();
    assert.match(el('plan-progress-status').textContent, /Review the saved result/);
    assert.match(el('plan-eval-view').textContent, /verified fallback/);
    w.applyProposedReplan();
    assert.equal(requests.length, 0);
});
