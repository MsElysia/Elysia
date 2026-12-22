/* Exercise shipped controls without a browser download, live model or HTTP. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const raw = require('node:fs').readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const vm = require('node:vm');
const start = raw.indexOf('        window.clearLocalTotal =');
const end = raw.indexOf('        window.lookupSavedFacts =', start);
assert(start > 0 && end > start);

function setup() {
    const fields = new Map(), requests = [], downloads = [], revoked = [];
    const field = key => {
        if (!fields.has(key)) fields.set(key, {value:'', textContent:'', disabled:false, checked:false});
        return fields.get(key);
    };
    const byName = name => field('inclusion-' + name);
    const document = {getElementById:field,
        createElement: () => ({click() {downloads.push([this.download, this.href]);}})};
    const window = {_activeConversationId:'one', confirm:()=>false};
    field('conversation-select').value = 'one';
    vm.runInNewContext(raw.slice(start, end).replace(/\\\\/g, '\\'), {
        window, document, CONTAINED_DASHBOARD:true, restrictedReady:()=>true,
        URL:{createObjectURL:b => 'local-' + b, revokeObjectURL:u => revoked.push(u)},
        setTimeout:fn => fn(),
        containedWorkflowFetch:(path, opts)=>new Promise(resolve => requests.push({
            path, opts, body:JSON.parse(opts.body),
            reply(data) { resolve({ok:true, json:async()=>data}); },
            complete(ok) { resolve({ok, headers:{get:()=> 'attachment; filename=x'}, blob:async()=> 'file'}); }
        }))
    });
    window.resetLocalTotal();
    return {field, byName, window, requests, downloads, revoked};
}
const offer = {source:{source_id:'fixture',revision:2}, values:{total:'320',component:'10',rate:'20'}};
const result = {amount_usd:'6200.00', scenarios:[{quantity:'310',amount_usd:'6200.00',included:true}],
    review:{cases_passed:3, frontier_prompt:'Generic question'}, input_kind:'built_in',
    packet:'Public procedure', source:offer.source};

test('bind current review explicitly and keep private values out of the public fields', async()=>{
    const {window:w, byName:f, requests} = setup();
    w.resetLocalTotal(offer);
    assert.equal(f('bind').checked, false);
    f('bind').checked = true;
    w.bindLocalTotal();
    assert.equal(f('total').value, '320');
    assert.equal(f('total').disabled, true);
    f('present').value='yes';
    const pending = w.checkLocalTotal();
    const c = requests.shift();
    assert.equal(c.path, '/api/composition/check-inclusion');
    assert.equal(c.opts.redirect, 'error');
    assert.deepEqual(c.body, {method:'exclude_once',packet:null,included:true,
        reviewed:{conversation_id:'one',source:offer.source}});
    c.reply(result);
    await pending;
    assert.match(f('result').textContent,/6200\.00/);
    assert.equal(f('share').value, 'Public procedure');
    assert.equal(f('prompt').value, 'Generic question');
    w.resetLocalTotal();
    assert.equal(f('offer').hidden, true);
    for (const name of ['total','component','rate','packet','share','prompt','present'])
        assert.equal(f(name).value,'');
    assert.equal(f('total').disabled,false);
    assert.equal(f('result').textContent,'');
});

test('edits, later checks and navigation invalidate delayed responses', async()=>{
    const {window:w, byName:f, requests} = setup();
    for (const [k,v] of Object.entries(offer.values)) f(k).value = v;
    f('packet').value = 'peer-rule';
    const a = w.checkLocalTotal();
    assert.deepEqual(requests[0].body,{...offer.values, method:'exclude_once', included:null, packet:'peer-rule'});
    w.clearLocalTotal();
    const b = w.checkLocalTotal();
    requests.shift().reply(result);
    await a;
    assert.doesNotMatch(f('result').textContent,/6200/);
    w.resetLocalTotal();
    requests.shift().reply(result);
    await b;
    assert.equal(f('result').textContent,'');
    assert.equal(f('public').hidden,true);
    w.resetLocalTotal(offer);
    f('bind').checked = true;
    w.bindLocalTotal();
    w._activeConversationId='other';
    await w.checkLocalTotal();
    assert.equal(requests.length,0);
});

test('a local download needs confirmation every time and releases its object URL', async()=>{
    const {window:w, field, requests, downloads, revoked} = setup();
    await w.downloadCurrentFacts();
    assert.equal(requests.length,0);
    w.confirm = ()=>true;
    for (const ok of [false,true]) {
        const pending = w.downloadCurrentFacts();
        await w.downloadCurrentFacts();
        assert.equal(requests.length,1);
        const c = requests.shift();
        assert.equal(c.path,'/api/memory/export-current-facts');
        assert.deepEqual(c.body,{confirm:'download-current-facts'});
        assert.equal(c.opts.cache,'no-store');
        assert.equal(c.opts.redirect,'error');
        c.complete(ok);
        await pending;
        assert.equal(field('export-current-facts').disabled,false);
        assert.equal(downloads.length,Number(ok));
    }
    assert.deepEqual(downloads,[['elysia-current-facts.json','local-file']]);
    assert.deepEqual(revoked,['local-file']);
});
