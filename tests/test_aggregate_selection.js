// Run offline with node --test tests/test_aggregate_selection.js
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
const embedded = section('window._escapeHtml = function', 'window.refreshTaskQueue = function') +
    section('window._taskStateSnapshot = null;', 'window.bindLaborStep = function') +
    section('window.bindComposeAggregateStep = function', 'window.executeBoundStep = function');
const amount = (n, description, value = '12.50') => ({
    step_id: 'step_' + n.toString(16).padStart(12, '0'), description, status:'completed',
    verification_status:'verified', capability:'calculator.labor', result_reference:{amount_usd:value, stale:false}
});
const target = {step_id:'step_aaaaaaaaaaaa', description:'Job <total>', status:'pending'};
const steps = [
    amount(1, 'Rate <img src=x>'), {...amount(2, 'Old subtotal', '25'), capability:'compose.aggregate_usd'},
    amount(3, 'Rate B'), amount(4, 'Other job', '0'),
    {...amount(5, 'Stale'), result_reference:{amount_usd:'77', stale:true}},
    {...amount(6, 'Unverified'), verification_status:'failed'}, amount(7, 'Bad value', 'NaN'),
    {...amount(8, 'Incomplete'), status:'pending'}, target
];
const event = {preventDefault() {}};
const grants = ['authorize-step-compose-aggregate', 'authorize-step-compose-synthesize', 'authorize-step-record'];

async function panel(taskSteps = steps) {
    const elements = new Map(), requests = [], window = {};
    function createElement(tag) {
        return {tag, style:{}, checked:false, value:'', children:[],
            append(...children) {this.children.push(...children);},
            set textContent(text) {this.text = text; this.children = [];},
            get textContent() {return this.text || '';}};
    }
    function el(id) {
        if (!elements.has(id)) elements.set(id, createElement(id));
        return elements.get(id);
    }
    const dialog = el('aggregate-binding'), form = el('aggregate-form');
    dialog.showModal = () => {dialog.open = true;};
    dialog.close = () => {dialog.open = false;};
    const fetch = (url, options) => new Promise((resolve, reject) => requests.push({
        url, options, reject, reply(data, status = 200) {resolve({ok:status < 400, status, json:async () => data});}
    }));
    vm.runInNewContext(embedded, {window, document:{getElementById:el, createElement}, fetch});
    function reply(id) {
        const request = requests.shift();
        assert.equal(request.url, '/api/conversations/' + id);
        assert.equal(request.options, undefined);
        request.reply({success:true, conversation:{conversation_id:id, checkpoint_revision:5, task_steps:taskSteps}});
    }
    async function load(id) {
        el('conversation-select').value = window._activeConversationId = id;
        const pending = window.loadTaskStatePanel(id);
        reply(id);
        await pending;
    }
    function row() {
        const [,step,generation] = el('task-steps-list').innerHTML.match(
            /data-step="([^"]+)" data-generation="(\d+)" aria-haspopup="dialog" onclick="bindComposeAggregateStep\(this.dataset\)"/);
        return {step,generation};
    }
    function summarize() {
        const [,step,generation] = el('task-steps-list').innerHTML.match(
            /data-step="([^"]+)" data-generation="(\d+)" aria-haspopup="dialog" onclick="bindComposeSynthesizeStep\(this.dataset\)"/);
        window.bindComposeSynthesizeStep({step,generation});
    }
    await load('A');
    return {window, el, dialog, form, load, reply, requests, row, summarize, open:() => window.bindComposeAggregateStep(row()),
        labels:() => el('aggregate-sources').children, status:el('aggregate-status')};
}

test('only explicitly selected IDs are bound, even with equal amounts, a subtotal and unrelated steps', async () => {
    const {open, el, dialog, form, requests, labels, reply} = await panel();
    grants.forEach(id => {el(id).checked = true;});
    open();
    assert.equal(dialog.open, true);
    grants.forEach(id => assert.equal(el(id).checked, false));
    assert.equal(el('aggregate-target').textContent, target.description + ' · ' + target.step_id);
    assert.equal(labels().length, 4);
    labels().forEach(({tag, children:[box, text]}, i) => {
        assert.equal(tag, 'label');
        assert.equal(box.type, 'checkbox');
        assert.equal(box.checked, false);
        assert.ok(text.includes(steps[i].description) && text.includes(steps[i].step_id));
        assert.ok(text.includes(steps[i].result_reference.amount_usd + ' USD'));
    });
    assert.match(labels()[1].children[1], /Subtotal/);
    labels()[2].children[0].checked = labels()[0].children[0].checked = true;
    assert.equal(requests.length, 0);
    const pending = form.onsubmit(event);
    await form.onsubmit(event);
    assert.equal(requests.length, 1);
    const {url, options, reply: respond} = requests.shift();
    assert.equal(url, '/api/conversations/A/task-steps/' + target.step_id + '/bind');
    assert.equal(options.method, 'POST');
    assert.deepEqual(JSON.parse(options.body), {expected_revision:5, capability:'compose.aggregate_usd',
        arguments:{source_step_ids:[steps[0].step_id,steps[2].step_id], component_labels:['item_1','item_2']}});
    respond({success:true});
    await pending;
    assert.equal(dialog.open, false);
    assert.equal(labels().length, 0);
    reply('A');
    assert.equal(requests.length, 0);
});

test('empty, excessive, cancelled and superseded selections cannot post', async () => {
    const items = Array.from({length:13}, (_, i) => amount(i, 'Line ' + i));
    const {window, open, dialog, form, requests, labels, status} = await panel([...items, target]);
    open();
    const initial = form.onsubmit;
    await initial(event);
    assert.match(status.textContent, /Choose/);
    labels().forEach(label => {label.children[0].checked = true;});
    await initial(event);
    labels()[0].children[0].checked = false;
    assert.match(source, /oncancel="clearAggregateBinding\(\)"/);
    assert.match(source, /onclick="clearAggregateBinding\(\)">Cancel/);
    window.clearAggregateBinding();
    assert.equal(dialog.open, false);
    await initial(event);
    open();
    assert.ok(labels().every(label => !label.children[0].checked));
    labels()[0].children[0].checked = true;
    const stale = form.onsubmit;
    open();
    await stale(event);
    assert.equal(requests.length, 0);
});

test('old rows, edited revisions, navigation and delayed responses cannot reuse a review', async () => {
    const {window, open, el, row, form, dialog, requests, labels, load, status} = await panel();
    const old = row();
    open();
    labels()[0].children[0].checked = true;
    const submit = form.onsubmit;
    el('task-state-expected-revision').value = '6';
    await submit(event);
    assert.equal(requests.length, 0);
    await load('B');
    assert.equal(dialog.open, false);
    await load('A');
    window.bindComposeAggregateStep(old);
    assert.equal(dialog.open, false);
    open();
    labels()[0].children[0].checked = true;
    await submit(event);
    assert.equal(requests.length, 0);
    const pending = form.onsubmit(event);
    const late = requests.shift();
    await load('B');
    open();
    status.textContent = 'Current review';
    late.reply({success:true});
    await pending;
    assert.equal(status.textContent, 'Current review');
    assert.equal(requests.length, 0);
});

test('rejected combinations can be corrected and a lost response is never treated as success', async () => {
    const {open, form, labels, status, dialog, requests} = await panel();
    open();
    labels()[0].children[0].checked = labels()[1].children[0].checked = true;
    const rejected = form.onsubmit(event);
    requests.shift().reply({success:false, error:'overlap <example>'}, 400);
    await rejected;
    assert.equal(dialog.open, true);
    assert.match(status.textContent, /overlap <example>/);
    labels()[0].children[0].checked = false;
    const retry = form.onsubmit(event);
    const request = requests.shift();
    assert.deepEqual(JSON.parse(request.options.body).arguments.source_step_ids, [steps[1].step_id]);
    request.reject(new Error('offline'));
    await retry;
    assert.match(status.textContent, /Refresh/);
    assert.equal(requests.length, 0);
});

test('a missing source or a stale server revision requires a fresh review', async () => {
    const empty = await panel([target]);
    empty.open();
    assert.match(empty.status.textContent, /verified USD/);
    await empty.form.onsubmit(event);
    assert.equal(empty.requests.length, 0);

    const {open, form, labels, status, requests, el, dialog} = await panel();
    el('conversation-select').value = 'B';
    open();
    assert.ok(!dialog.open);
    el('conversation-select').value = 'A';
    open();
    labels()[0].children[0].checked = true;
    const pending = form.onsubmit(event);
    requests.shift().reply({success:false, stale:true}, 409);
    await pending;
    assert.match(status.textContent, /Task changed/);
    await form.onsubmit(event);
    assert.equal(requests.length, 0);
});

test('pending and reopened dashboard totals can replace the previous sources without preselection', async () => {
    const ids = steps.slice(0, 3).map(step => step.step_id);
    for (const previous of [
        {arguments:{source_step_ids:ids, component_labels:['item_1','item_2','item_3']}},
        {arguments:{source_step_ids:ids}, result_reference:{amount_usd:'50', stale:true}}
    ]) {
        const total = {...target, capability:'compose.aggregate_usd', ...previous};
        const {open, el, form, labels, requests, reply} = await panel([...steps.slice(0, 3), total]);
        const html = el('task-steps-list').innerHTML;
        assert.equal(html.match(/bindComposeAggregateStep\(/g)?.length, 1);
        assert.match(html, /Change amounts/);
        assert.match(html, /Saved inputs · Rate &lt;img src=x&gt; .*Old subtotal.*Rate B/);
        assert.ok(!html.includes('<img src=x>'));
        assert.match(html, /Execute verified/);
        open();
        assert.match(el('aggregate-target').textContent, /replace/i);
        assert.equal(labels().length, 3);
        assert.ok(labels().every(label => !label.children[0].checked));
        await form.onsubmit(event);
        assert.equal(requests.length, 0);
        labels()[1].children[0].checked = true;
        const pending = form.onsubmit(event);
        const request = requests.shift();
        assert.equal(request.url, '/api/conversations/A/task-steps/' + target.step_id + '/bind');
        assert.deepEqual(JSON.parse(request.options.body).arguments, {source_step_ids:[ids[1]], component_labels:['item_1']});
        request.reply({success:true});
        await pending;
        reply('A');
        assert.equal(requests.length, 0);
    }
});

test('specialized bindings and completed totals are protected even if the handler is called directly', async () => {
    const id = steps[0].step_id;
    const specialized = [
        {components:[{step_id:id, field_id:'cost'}]}, {component_field_ids:['cost']},
        {line_items:{record_step_id:id}}, {domain_template:'event_budget'}, {bundle_label:'Custom'},
        {missing_categories:['Travel']}, {component_labels:['Materials']}, {other_option:true}
    ].map((extra, i) => ({...target, step_id:amount(i + 20).step_id, capability:'compose.aggregate_usd',
        arguments:{source_step_ids:[id], ...extra}}));
    specialized.push({...steps[1], arguments:{source_step_ids:[id]}});
    const {window, el, dialog, requests} = await panel([steps[0], ...specialized]);
    assert.doesNotMatch(el('task-steps-list').innerHTML, /bindComposeAggregateStep/);
    for (const step of specialized) {
        window.bindComposeAggregateStep({step:step.step_id, generation:String(window._taskStateLoadGeneration)});
        assert.ok(!dialog.open);
    }
    assert.equal(requests.length, 0);
});

const budgets = ['A','B'].flatMap((name, i) => [
    {...amount(10*i+1, 'Quote ' + name), capability:'local.documents.search',
        result_reference:{result_type:'document_evidence', top_relative_path:name+'.txt'}},
    amount(10*i+2, 'Staff ' + name, i ? '80.00' : '120.00'),
    {...amount(10*i+3, 'Budget ' + name, i ? '80.00' : '120.00'), capability:'compose.aggregate_usd'}
]);

test('summary binds only chosen evidence and subtotal, even when a different subtotal comes first', async () => {
    const {summarize, el, form, labels, requests, reply} = await panel([...budgets, steps[4], steps[5], target]);
    grants.forEach(id => {el(id).checked = true;});
    summarize();
    grants.forEach(id => assert.equal(el(id).checked, false));
    assert.equal(labels().length, 6);
    assert.ok(labels().every(label => !label.children[0].checked));
    assert.equal(requests.length, 0);
    await form.onsubmit(event);
    assert.equal(requests.length, 0);
    for (const i of [2,3,4,5]) labels()[i].children[0].checked = true;
    await form.onsubmit(event);
    assert.equal(requests.length, 0);
    labels()[2].children[0].checked = false;
    const pending = form.onsubmit(event);
    const request = requests.shift();
    assert.equal(request.url, '/api/conversations/A/task-steps/' + target.step_id + '/bind');
    assert.deepEqual(JSON.parse(request.options.body), {
        expected_revision:5, capability:'compose.synthesize',
        arguments:{mode:'summary', evidence_step_ids:[budgets[3].step_id,budgets[4].step_id],
            aggregate_step_id:budgets[5].step_id}
    });
    request.reply({success:true});
    await pending;
    reply('A');
});

test('summary accepts one subtotal alone or document evidence alone, and no previous selection', async () => {
    const bound = {...target, capability:'compose.synthesize',
        arguments:{mode:'summary', evidence_step_ids:[budgets[0].step_id], aggregate_step_id:budgets[2].step_id}};
    for (const i of [3,5]) {
        const {summarize, form, labels, requests, reply, el} = await panel([...budgets, bound]);
        assert.match(el('task-steps-list').innerHTML, /Saved inputs · Quote A .*Budget A/);
        summarize();
        assert.ok(labels().every(label => !label.children[0].checked));
        labels()[i].children[0].checked = true;
        const pending = form.onsubmit(event);
        const request = requests.shift();
        const expected = {mode:'summary', evidence_step_ids:[budgets[i].step_id]};
        if (i === 5) expected.aggregate_step_id = budgets[i].step_id;
        assert.deepEqual(JSON.parse(request.options.body).arguments, expected);
        request.reply({success:true});
        await pending;
        reply('A');
    }
});

test('summary cannot replace custom instructions, or reuse a selection after another review opens', async () => {
    for (const options of [{mode:'comparison'}, {mode:'draft'}, {banner:'Reviewed'}, {required_phrases:['keep']}]) {
        const custom = {...target, capability:'compose.synthesize',
            arguments:{mode:'summary',evidence_step_ids:[budgets[0].step_id],...options}};
        const {el, window, requests, dialog} = await panel([...budgets, custom]);
        assert.doesNotMatch(el('task-steps-list').innerHTML, /bindComposeSynthesizeStep/);
        window.bindComposeSynthesizeStep({step:target.step_id,generation:String(window._taskStateLoadGeneration)});
        assert.ok(!dialog.open);
        assert.equal(requests.length, 0);
    }
    const {summarize, open, labels, form, requests} = await panel([...budgets,target]);
    summarize();
    labels()[0].children[0].checked = true;
    const saved = form.onsubmit;
    open();
    await saved(event);
    assert.ok(labels().every(label => !label.children[0].checked));
    assert.equal(requests.length, 0);
});
