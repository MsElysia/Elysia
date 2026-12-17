// Real embedded dashboard handlers. Synthetic DOM and transport, no live tools.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const src = fs.readFileSync(path.join(__dirname, '../project_guardian/ui_control_panel.py'), 'utf8');
const start = src.indexOf('        window._taskStateSnapshot = null;');
const end = src.indexOf('        window.bindDocumentsStep = function(', start);
assert.ok(start >= 0 && end > start);
const script = new vm.Script(src.slice(start, end).replaceAll('\\\\', '\\'));

const linked = {
    hourly_rate_usd: '46.75', painters: 5, days: 4, hours_per_day: 7,
    rate_source: {message_id: 'msg_abcdef123456', source_id: 'fact_0123456789abcdef',
        revision: 2, source_sha256: 'a'.repeat(64)}
};
const assistant = {role: 'assistant', message_id: linked.rate_source.message_id, labor_calculation: linked};
const step = {step_id: 'step_123abc123abc', status: 'pending', description: 'Crew cost'};
const conversation = {conversation_id: 'A', checkpoint_revision: 9, task_steps: [step], messages: [assistant]};

function panel() {
    const elements = new Map(), calls = [];
    const el = id => {
        if (!elements.has(id)) elements.set(id, {value: '', style: {}, textContent: '', checked: false});
        return elements.get(id);
    };
    const fetch = (url, options = {}) => new Promise(resolve => {
        calls.push({url, method: options.method || 'GET', body: JSON.parse(options.body || '{}'),
            reply: data => resolve({ok: true, status: 200, json: async () => ({success: true, conversation: data})})});
    });
    const w = {_activeConversationId: 'A', _escapeHtml: s => String(s).replaceAll('<', '&lt;')};
    script.runInNewContext({window: w, fetch, document: {getElementById: el}});
    el('conversation-select').value = 'A';
    el('task-state-expected-revision').value = '9';
    el('labor-review').hidden = true;
    const load = async (data, taskList = false) => {
        const pending = taskList ? w.loadTaskStatePanel('A') : w.bindLaborStep(step.step_id);
        assert.equal(calls.at(-1).url, '/api/conversations/A');
        assert.equal(calls.at(-1).method, 'GET');
        calls.at(-1).reply(data);
        await pending;
    };
    return {w, el, calls, load};
}

test('fixed inputs start blank, require review and carry no chat link or grants', async () => {
    const {w, el, calls, load} = panel();
    await load(conversation);
    assert.equal(el('labor-review').hidden, false);
    for (const key of ['rate', 'painters', 'days', 'hours']) {
        assert.ok(src.includes('id="labor-' + key + '"'));
        assert.equal(el('labor-' + key).value, '');
    }
    w.saveLaborInputs(false);
    assert.equal(calls.length, 1);
    el('labor-rate').value = '52.30';
    el('labor-painters').value = '4';
    el('labor-days').value = '1';
    el('labor-hours').value = '25';
    w.saveLaborInputs(false);
    assert.equal(calls.length, 1);
    el('labor-hours').value = '6';
    el('authorize-step-calculator').checked = el('authorize-step-record').checked = true;
    w.saveLaborInputs(false);
    w.saveLaborInputs(false);
    assert.equal(calls.length, 2);
    assert.equal(calls[1].url, '/api/conversations/A/task-steps/' + step.step_id + '/bind');
    assert.equal(calls[1].method, 'POST');
    assert.deepEqual(calls[1].body, {expected_revision: 9, capability: 'calculator.labor',
        arguments: {hourly_rate_usd: '52.30', painters: 4, days: 1, hours_per_day: 6}});
    assert.equal(el('authorize-step-record').checked || el('authorize-step-calculator').checked, false);
});

test('review uses the latest assistant calculation and only its explicit fields', async () => {
    const {w, el, calls, load} = panel();
    const unrelated = {...linked, hourly_rate_usd: '90'};
    el('task-state-outstanding').value = 'unsaved edit';
    await load({...conversation, messages: [
        {...assistant, labor_calculation: unrelated},
        {...assistant, labor_calculation: {...linked, token: 'untrusted', authorize_calculator: true}},
        {...assistant, role: 'user', labor_calculation: unrelated}
    ]});
    assert.equal(el('task-state-outstanding').value, 'unsaved edit');
    assert.match(el('labor-chat-preview').textContent, /revision 2.*46.75.*5 painters.*4 days.*7 hours/);
    assert.equal(el('labor-link').disabled, false);
    assert.equal(calls.length, 1);
    el('labor-rate').value = '30';
    w.saveLaborInputs(true);
    assert.deepEqual(calls.at(-1).body, {expected_revision: 9, capability: 'calculator.labor', arguments: linked});
    assert.equal(calls.length, 2);
});

test('unavailable links never fall back to an older answer or manual inputs', async () => {
    for (const msg of [{...assistant, rate_review_required: true}, {...assistant, message_id: 'other'}]) {
        const {w, el, calls, load} = panel();
        await load({...conversation, messages: [assistant, msg]});
        assert.equal(el('labor-link').disabled, true);
        w.saveLaborInputs(true);
        assert.equal(calls.length, 1);
    }
});

test('late reviews and changed revisions cannot send stale inputs', async () => {
    const {w, el, calls, load} = panel();
    await load(conversation);
    el('task-state-expected-revision').value = '10';
    w.saveLaborInputs(true);
    assert.equal(calls.length, 1);
    el('task-state-expected-revision').value = '9';
    const pending = w.bindLaborStep(step.step_id);
    el('labor-rate').value = '58';
    w._activateConversation('B');
    calls.at(-1).reply(conversation);
    await pending;
    w.saveLaborInputs(true);
    assert.equal(el('labor-rate').value, '');
    assert.equal(el('labor-review').hidden, true);
    assert.equal(el('labor-chat-preview').textContent, '');
    assert.equal(calls.length, 2);
});

test('review is rejected for a different project, step state or version', async () => {
    for (const changes of [{conversation_id: 'B'}, {checkpoint_revision: 10},
            {task_steps: [{...step, status: 'completed'}]}, {task_steps: []}]) {
        const {w, el, calls, load} = panel();
        await load({...conversation, ...changes});
        w.saveLaborInputs(true);
        assert.equal(el('labor-review').hidden, true);
        assert.equal(calls.length, 1);
    }
});

test('stale labor permits rebind or reopen only, and labels survive a refresh', async () => {
    const {el, load} = panel();
    const render = async changes => {
        await load({...conversation, task_steps: [{...step, capability: 'calculator.labor',
            arguments: linked, rate_review_required: true, ...changes}]}, true);
        return el('task-steps-list').innerHTML;
    };
    const pending = await render({});
    assert.match(pending, /revision 2.*46.75.*Recheck.*Change labor inputs/);
    assert.doesNotMatch(pending, /Execute verified|Mark complete/);
    const done = await render({status: 'completed'});
    assert.match(done, /completed.*Recheck.*Reopen step/);
    assert.doesNotMatch(done, /Change labor inputs|Execute verified/);
    const fixed = await render({rate_review_required: false, arguments: {...linked, rate_source: null}});
    assert.match(fixed, /Fixed rate.*46.75.*Change labor inputs.*Execute verified/);
    const malformed = await render({arguments: {...linked, hourly_rate_usd: '<img>'}});
    assert.doesNotMatch(malformed, /<img>/);
});

test('review preserves the authenticated project with no inherited authority', async () => {
    const {w, load, calls} = panel();
    const scoped = {...linked, rate_source: {...linked.rate_source, project_id: 'north_lab'}};
    await load({...conversation, messages: [{...assistant, labor_calculation: scoped}]});
    w.saveLaborInputs(true);
    assert.deepEqual(calls.at(-1).body, {
        expected_revision: 9, capability: 'calculator.labor', arguments: scoped
    });
});
