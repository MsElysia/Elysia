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
    section('window.clearDocumentBinding = function', 'window.bindAssembleStep = function') +
    section('window.executeBoundStep = function', 'window.reopenTaskStep = function');
const steps = ['step_aaaaaaaaaaaa', 'step_bbbbbbbbbbbb'].map((step_id, i) => ({
    step_id, description: 'Review files ' + i, status: 'pending'
}));
const grants = ['allow-documents-search', 'authorize-step-documents', 'authorize-step-record'];
const event = {preventDefault() {}};

async function panel() {
    const elements = new Map(), requests = [];
    function el(id) {
        if (!elements.has(id)) elements.set(id, {style:{}, value:'', checked:false, innerHTML:'',
            set textContent(v) { this.innerHTML = v; }, get textContent() { return this.innerHTML; }});
        return elements.get(id);
    }
    const field = name => el('document-binding-' + name);
    const dialog = el('document-binding'), form = field('form'), list = el('task-steps-list');
    dialog.showModal = () => { dialog.open = true; };
    dialog.close = () => { dialog.open = false; };
    form.reset = () => {
        for (const name of ['query','min','path','text']) {
            const tag = source.match(new RegExp('<input id="document-binding-' + name + '"[^>]*>'))[0];
            field(name).value = tag.match(/value="([^"]*)"/)?.[1] || '';
        }
    };
    const window = {};
    const fetch = (url, options) => new Promise((resolve, reject) => {
        requests.push({url, options, reject, reply(data, status = 200) {
            resolve({ok:status === 200, status, json:async () => data});
        }});
    });
    vm.runInNewContext(embedded, {window, document:{getElementById: el}, fetch});
    function replyState(id, task_steps = steps) {
        const req = requests.shift();
        assert.equal(req.url, '/api/conversations/' + id);
        assert.equal(req.options, undefined);
        req.reply({success:true, conversation:{conversation_id:id, checkpoint_revision:4, task_steps}});
    }
    async function load(id) {
        window._activeConversationId = id;
        const loaded = window.loadTaskStatePanel(id);
        replyState(id);
        await loaded;
    }
    function row(n) {
        const rows = [...list.innerHTML.matchAll(/data-step="([^"]+)" data-description="([^"]+)" data-generation="(\d+)" onclick="bindDocumentsStep\(this.dataset\)">Bind document search/g)];
        const [,step,description,generation] = rows[n];
        return {step,description,generation};
    }
    await load('A');
    return {window, el, field, requests, load, replyState, dialog, form, list, row,
        open:(n = 0) => window.bindDocumentsStep(row(n))};
}

for (const [profession, folder, args] of [
    ['accounting', 'C:\\private\\journals\\', {query:'quarterly receivables', min_matches:3, folder_label:'journals',
        required_substring:'net 30', expected_relative_path:'north/accruals.csv'}],
    ['maintenance', '/private/manuals/', {query:'pump <img src=x> & seals', min_matches:1, folder_label:'manuals'}],
    ['education', '', {query:'curriculum objectives', min_matches:1}]
]) test(profession + ' binds only reviewed fields, never a grant or an absolute root', async () => {
    const {window, el, field, requests, form, open, dialog, list, replyState} = await panel();
    el('documents-search-folder').value = folder;
    grants.forEach(id => {el(id).checked = true;});
    open();
    assert.equal(dialog.open, true);
    assert.equal(field('query').value, '');
    assert.equal(field('min').value, '1');
    assert.equal(requests.length, 0);
    field('query').value = '  ' + args.query + '  ';
    if (args.min_matches > 1) field('min').value = String(args.min_matches);
    field('path').value = args.expected_relative_path?.replace('/', '\\') || ' ';
    field('text').value = args.required_substring || ' ';
    const submit = form.onsubmit;
    const pending = submit(event);
    await submit(event);
    assert.equal(dialog.open, false);
    assert.equal(field('query').value, '');
    assert.equal(requests.length, 1);
    const request = requests.shift();
    assert.equal(request.url, '/api/conversations/A/task-steps/' + steps[0].step_id + '/bind');
    assert.equal(request.options.method, 'POST');
    assert.deepEqual(JSON.parse(request.options.body), {expected_revision:4, capability:'local.documents.search', arguments:args});
    grants.forEach(id => assert.equal(el(id).checked, false));
    request.reply({success:true});
    await pending;
    replyState('A', [{...steps[0], capability:'local.documents.search', arguments:args}]);
    await new Promise(resolve => setImmediate(resolve));
    assert.ok(list.innerHTML.includes(window._escapeHtml(args.query)));
    assert.ok(!list.innerHTML.includes('<img'));
    window.executeBoundStep(steps[0].step_id);
    el('authorize-step-documents').checked = el('authorize-step-record').checked = true;
    el('documents-search-folder').value = '';
    window.executeBoundStep(steps[0].step_id);
    assert.equal(requests.length, 0);
});

test('invalid input, missing step and cancel cannot bind', async () => {
    const {window, el, field, requests, form, open, dialog} = await panel();
    window.bindDocumentsStep({});
    for (const folder of ['relative', '/a/../b', 'C:\\']) {
        el('documents-search-folder').value = folder;
        open();
        assert.ok(!dialog.open);
    }
    el('documents-search-folder').value = '';
    open();
    for (const [key, val] of [['query',' '],['query','q'.repeat(201)],['min','0'],['min','13'],['min','1.2'],
        ['path','../escape'],['path','in\\..\\escape'],['path','C:\\absolute'],['path','/absolute'],['text','x'.repeat(121)]]) {
        form.reset();
        field('query').value = 'criteria';
        field(key).value = val;
        field('error').textContent = '';
        await form.onsubmit(event);
        assert.ok(field('error').textContent);
        assert.equal(dialog.open, true);
    }
    const stale = form.onsubmit;
    assert.match(source, /onclick="clearDocumentBinding\(\)">Cancel/);
    window.clearDocumentBinding();
    open(1);
    assert.equal(field('query').value, '');
    assert.equal(field('text').value, '');
    field('query').value = 'new';
    await stale(event);
    assert.equal(requests.length, 0);
});

test('switching conversations clears fields immediately and fences delayed callbacks and stale rows', async () => {
    const {window, el, field, requests, form, open, row, load, dialog, replyState} = await panel();
    el('documents-search-folder').value = '/private/sources';
    const oldRow = row(0);
    open();
    field('query').value = 'old';
    const pending = form.onsubmit(event);
    const old = requests.shift();
    open(1);
    field('query').value = 'other';
    const submit = form.onsubmit;
    window._activeConversationId = 'B';
    const loading = window.loadTaskStatePanel('B');
    assert.equal(dialog.open, false);
    assert.equal(field('query').value, '');
    assert.equal(el('documents-search-folder').value, '');
    replyState('B');
    await loading;
    window.bindDocumentsStep(oldRow);
    assert.equal(dialog.open, false);
    await load('A');
    open(1);
    field('query').value = 'fresh';
    await submit(event);
    old.reply({success:true});
    await pending;
    assert.equal(field('query').value, 'fresh');
    assert.equal(requests.length, 0);
    const newPending = form.onsubmit(event);
    const late = requests.shift();
    open();
    el('task-state-save-status').textContent = 'current';
    late.reject(new Error('offline'));
    await newPending;
    assert.equal(el('task-state-save-status').textContent, 'current');
    assert.equal(requests.length, 0);
});
