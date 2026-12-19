// Run from the project root with node tests/test_synthesis_recovery_ui.js.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { test } = require('node:test');
const vm = require('node:vm');

// Decode Python string escapes exactly as the dashboard does, without importing Flask.
const python = process.env.PYTHON || process.env.CODEX_PRIMARY_RUNTIME_PYTHON ||
    (process.platform === 'win32' ? 'python' : 'python3');
const html = execFileSync(python, ['-c', `
import ast, pathlib, sys
tree = ast.parse(pathlib.Path("project_guardian/ui_control_panel.py").read_text(encoding="utf-8"))
template = next(ast.literal_eval(n.value) for n in tree.body
                if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "CONTROL_PANEL_TEMPLATE")
sys.stdout.buffer.write(template.encode("utf-8"))
`], {encoding: 'utf8'});
function embedded(start, end) {
    const a = html.indexOf(start), b = html.indexOf(end, a);
    assert(a >= 0 && b > a, 'missing embedded script ' + start);
    return html.slice(a, b);
}
const script = embedded('function restrictedHeaders()', 'function setRestrictedStatus(') +
    embedded('window._escapeHtml =', 'window.refreshTaskQueue =') +
    embedded('window._taskStateSnapshot = null;', 'window.reopenTaskStep =');
const cid = 'conv_fixture', eid = 'exec_0000000000000061';
const pending = {step_id: 'step_aaaaaaaaaaaa', capability: 'compose.synthesize',
    description: 'Summarize the budget', status: 'pending', execution_status: 'none', verification_status: 'none'};
const fallback = {source: 'host_fallback', model_attempts: 2, model_failures: ['output_rejected', 'output_rejected']};
const model = {source: 'local_model', model_attempts: 1, model_failures: []};
const reference = {execution_id: eid, result_type: 'composed_synthesis', stale: false};
const failed = {...pending, execution_status: 'failed', verification_status: 'failed',
    last_failure_category: 'incorrect_result',
    result_reference: {...reference, result: 'synthesize_failed', generation: fallback}};
function completed(generation) {
    return {...pending, status: 'completed', execution_status: 'succeeded', verification_status: 'verified',
        execution_receipt_id: eid, completion_source: 'operator_verified_execution',
        result_reference: {...reference, result: 'synthesize_verified', generation}};
}
const unsafe = '<img src=x onerror="throw 1">';
const rejection = {success: false, executed: true, verified: false, saved: true, advanced: false,
    checkpoint_saved: true, failure_recorded: true, execution_id: eid, error: 'Draft rejected ' + unsafe};
const tick = () => new Promise(resolve => setImmediate(resolve));

function dashboard() {
    const requests = [], elements = new Map(), htmlWrites = [];
    for (const [, id] of html.matchAll(/\bid="([^"]+)"/g)) {
        elements.set(id, {style: {}, value: '', checked: false, textContent: '',
            set innerHTML(value) { htmlWrites.push(value); this.html = value; },
            get innerHTML() { return this.html || ''; }});
    }
    const el = id => elements.get(id);
    const view = vm.createContext({
        document: {getElementById: el},
        CONTAINED_DASHBOARD: true, RESTRICTED_IDENTITY: 'dashboard-operator',
        RESTRICTED_TOKEN: 'synthetic-credential',
        refreshes: 0, refreshConversations() { this.refreshes++; },
        fetch: (url, opts) => {
            assert.equal(opts.headers['X-Elysia-Identity'], 'dashboard-operator');
            assert.equal(opts.headers['X-Elysia-Token'], 'synthetic-credential');
            return new Promise(resolve => requests.push({url, opts,
                reply: (data, status = 200) => resolve({ok: status < 400, status, json: async () => data})}));
        }
    });
    view.window = view;
    vm.runInContext(script, view);
    const steps = () => el('task-steps-list').innerHTML;
    const status = el('task-state-save-status');
    const synthesis = el('authorize-step-compose-synthesize'), record = el('authorize-step-record');
    function click() {
        const button = steps().match(/onclick="(executeBoundStep\([^"]+\))"/);
        assert(button, 'missing bound step action');
        vm.runInContext(button[1], view);
    }
    function submit() {
        synthesis.checked = record.checked = true;
        click();
        const req = requests.shift();
        assert.equal(req?.url, '/api/conversations/' + cid + '/task-steps/' + pending.step_id + '/execute');
        assert.equal(req.opts.method, 'POST');
        const body = JSON.parse(req.opts.body);
        assert.equal(body.expected_revision, 4);
        assert.deepEqual(Object.keys(body).filter(k => body[k] === true).sort(),
            ['authorize_compose_synthesize', 'authorize_record_completion']);
        return req;
    }
    async function answerGet(step, id = cid) {
        const req = requests.shift();
        assert.equal(req?.url, '/api/conversations/' + id, 'expected task state refresh');
        assert.equal(req.opts?.method || 'GET', 'GET');
        const done = step.status === 'completed';
        req.reply({success: true, conversation: {conversation_id: id, checkpoint_revision: done ? 5 : 4,
            task_steps: [step], advancement_needs_review: step.execution_status === 'failed',
            outstanding_steps: done ? [] : [step.description], next_safe_action: done ? '' : step.description}});
        await tick();
        assert.equal(requests.length, 0, 'unexpected request during render');
        assert.equal(el('task-state-panel').style.display, 'block');
        assert.match(steps(), /compose\.synthesize/);
    }
    async function load(step = pending, id = cid) {
        view._activeConversationId = id;
        view.loadTaskStatePanel(id);
        await answerGet(step, id);
    }
    function checkFailed() {
        assert.match(steps(), /draft failed/i);
        assert.match(steps(), /review.*replan/i);
        assert.doesNotMatch(steps(), /verified draft|\(completed\)/i);
        assert.doesNotMatch(el('task-state-review-note').textContent, /the completed step/i);
        assert.equal(el('task-state-expected-revision').value, '4');
        assert.equal(el('task-state-next-action').value, pending.description);
        assert.equal(el('estimate-draft-copy').disabled, true);
        assert(!htmlWrites.some(value => value.includes(unsafe)), 'server error used as HTML');
    }
    return {load, submit, click, answerGet, checkFailed, steps, status, synthesis, record, requests, view, htmlWrites};
}

test('one click consumes both grants before a response and prevents duplicate execution', async () => {
    const ui = dashboard();
    await ui.load();
    ui.click();
    ui.synthesis.checked = true;
    ui.click();
    assert.equal(ui.requests.length, 0, 'missing completion grant');
    const req = ui.submit();
    const checks = [ui.synthesis.checked, ui.record.checked];
    ui.click();
    assert.deepEqual([...checks, ui.requests.length], [false, false, 0]);
    req.reply({success: false, executed: false, saved: false, error: unsafe}, 400);
    await tick();
    assert.match(ui.status.textContent, /rejected/i);
    assert(!ui.htmlWrites.some(value => value.includes(unsafe)));
    ui.click();
    assert.equal(ui.requests.length, 0, 'rejection reused grants');
});

test('a recorded HTTP 400 refreshes the pending failure without executing again', async () => {
    const ui = dashboard();
    await ui.load();
    ui.submit().reply(rejection, 400);
    await tick();
    await ui.answerGet(failed);
    ui.checkFailed();
    ui.click();
    assert.equal(ui.requests.length, 0);
});

test('reloading a failed draft shows recovery guidance and allows a freshly authorized retry', async () => {
    const ui = dashboard();
    await ui.load(failed);
    ui.checkFailed();
    ui.record.checked = true;
    ui.click();
    assert.equal(ui.requests.length, 0, 'missing synthesis grant');
    ui.submit().reply({success: true, executed: true, verified: true, saved: true,
        receipt: {generation: model}, checkpoint: {revision: 5}});
    await tick();
    await ui.answerGet(completed(model));
    assert.match(ui.steps(), /verified draft.*local model/i);
    assert.doesNotMatch(ui.steps(), /draft failed|host fallback|executeBoundStep/i);
});

test('only verified, current drafts with known provenance identify a generation source', async () => {
    const ui = dashboard();
    for (const step of [completed(), completed({source: unsafe}),
        {...completed(model), verification_status: 'none'},
        {...completed(fallback), result_reference: {...completed(fallback).result_reference, stale: true}}]) {
        await ui.load(step);
        assert.doesNotMatch(ui.steps(), /host fallback|local model|<img/i);
    }
    await ui.load(completed(fallback));
    assert.match(ui.steps(), /verified draft.*host fallback/i);
    assert.doesNotMatch(ui.steps(), /local model/i);
    await ui.load(completed(model));
    assert.match(ui.steps(), /verified draft.*local model/i);
    assert.doesNotMatch(ui.steps(), /host fallback/i);
});

test('late recorded failures cannot alter a different or refreshed conversation', async () => {
    for (const id of ['conv_other', cid]) {
        const ui = dashboard();
        await ui.load();
        const req = ui.submit();
        await ui.load(completed(model), id);
        const current = ui.steps();
        ui.status.textContent = 'Current view';
        req.reply(rejection, 400);
        await tick();
        assert.equal(ui.status.textContent, 'Current view');
        assert.equal(ui.steps(), current);
        assert.equal(ui.requests.length, 0);
        assert.equal(ui.view.refreshes, 0);
    }
});

test('verified same-ID replay is labelled retained, not a new execution', async () => {
    const ui = dashboard();
    await ui.load();
    ui.submit().reply({success:true,saved:true,verified:true,executed:false,idempotent:true,advanced:false,
        receipt:{capability:'compose.synthesize',generation:model},checkpoint:{revision:5}});
    await tick();
    await ui.answerGet(completed(model));
    assert.match(ui.status.textContent,/retained.*no new execution/i);
    assert.match(ui.steps(),/verified draft.*local model/i);
});
