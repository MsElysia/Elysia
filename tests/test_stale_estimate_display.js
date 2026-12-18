// Run: node tests/test_stale_estimate_display.js
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
function embedded(source) {
    const between = (start, end) => {
        const a = source.indexOf(start), b = source.indexOf(end, a);
        if (a < 0 || b < 0) throw new Error('missing embedded production caller');
        return source.slice(a, b);
    };
    // The Python template is a regular triple-quoted string; doubled backslashes
    // are rendered as single backslashes in the actual browser script.
    return (between('        function restrictedHeaders()', '        function setRestrictedStatus(') +
        between('        window._taskStateSnapshot = null;', '        window.bindLaborStep = function(') +
        between('        window.reopenTaskStep = function(', '        window.completeTaskStep = function('))
        .replace(/\\\\/g, '\\');
}

async function exercise(source, evaluate) {
    const elements = new Map(), requests = [], clipboard = [];
    const document = {getElementById(id) {
        if (!elements.has(id)) elements.set(id, {style: {}, textContent: '', value: '', disabled: false});
        return elements.get(id);
    }};
    const window = {_activeConversationId: 'a', _escapeHtml: text => String(text)};
    const navigator = {clipboard: {writeText(text) { clipboard.push(text); return Promise.resolve(); }}};
    const fetch = (url, options) => new Promise((resolve, reject) => {
        if (options.headers['X-Elysia-Identity'] !== 'dashboard-operator' ||
            options.headers['X-Elysia-Token'] !== 'synthetic-credential') throw new Error('missing operator credentials');
        requests.push({url, options, resolve, reject});
    });
    evaluate(embedded(source), window, document, navigator, fetch);
    const check = (condition, message) => {if (!condition) throw new Error(message);};
    const el = id => document.getElementById(id);
    const tick = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
    const nextRequest = () => {check(requests.length > 0, 'request missing'); return requests.shift();};
    const reply = (request, data, status = 200) => request.resolve({ok: status < 400, status, json: () => Promise.resolve(data)});
    const makeBundle = (amount, stale) => ({
        schema:'elysia.compose-bundle.v1', subtotal_usd:amount, components:{travel:amount},
        execution_id:'exec_' + 'a'.repeat(16), approved:false, stale,
    });
    const makeDraft = (text, stale) => ({
        schema:'elysia.compose-synthesis.v1', text, draft_sha256:'b'.repeat(64),
        execution_id:'exec_' + 'b'.repeat(16), approved:false, stale,
    });
    const conv = (id, bundle, draft) => ({success:true, conversation:{
        conversation_id:id, checkpoint_revision:2, outstanding_steps:[], task_steps:[],
        estimate_bundle:bundle, estimate_draft:draft,
    }});
    const load = async (bundle, draft, id = 'a') => {
        window.loadTaskStatePanel(id);
        reply(nextRequest(), conv(id,bundle,draft));
        await tick();
    };
    const deny = async () => {
        const n = clipboard.length;
        window.copyEstimateDraft(); await tick();
        check(clipboard.length === n, 'unavailable draft reached clipboard');
        check(window._estimateDraftText === '', 'unavailable draft remained cached');
    };
    const oldBundle = makeBundle('920.00', undefined);
    const oldDraft = makeDraft('OLD_DRAFT_MARKER', null);
    await load(oldBundle, oldDraft);
    check(el('estimate-bundle-view').textContent.includes('920.00'), 'valid legacy bundle not shown');
    check(el('estimate-draft-view').textContent === oldDraft.text, 'valid legacy draft not shown');
    window.copyEstimateDraft(); await tick();
    check(clipboard[0] === oldDraft.text, 'current draft copy failed');
    // Baseline RED must be the actual stale data exposure, not fixture setup.
    await load({...oldBundle, stale:true, stale_reason:'UNTRUSTED_OLD_REASON'}, {...oldDraft, stale:true});
    check(!el('estimate-bundle-view').textContent.includes('920.00'), 'stale amount rendered as verified');
    check(!el('estimate-draft-view').textContent.includes('OLD_DRAFT_MARKER'), 'stale draft rendered');
    check(!el('estimate-bundle-view').textContent.includes('UNTRUSTED_OLD_REASON'), 'stale reason exposed');
    check(el('estimate-bundle-title').textContent !== 'Verified estimate values', 'stale heading advertised verification');
    check(el('estimate-draft-copy').disabled, 'copy not disabled');
    await deny();
    const freshBundle = makeBundle('230.00', false), freshDraft = makeDraft('REBUILT_DRAFT', false);
    await load(freshBundle, {...oldDraft, stale:true});
    check(el('estimate-bundle-view').textContent.includes('230.00'), 'unaffected bundle suppressed');
    await deny();
    await load({...oldBundle, stale:true}, freshDraft);
    check(el('estimate-draft-view').textContent === freshDraft.text, 'unaffected draft suppressed');
    window.copyEstimateDraft(); await tick();
    check(clipboard.at(-1) === freshDraft.text, 'rebuilt draft copy failed');
    await load({...oldBundle, stale:'false'}, {...oldDraft, draft_sha256:'bad'});
    check(!el('estimate-bundle-view').textContent.includes('920.00'), 'malformed flag accepted');
    await deny();
    await load(null, null);
    await deny();
    await load(freshBundle, freshDraft);
    window.loadTaskStatePanel('a');
    let pending = nextRequest();
    check(!el('estimate-bundle-view').textContent && !el('estimate-draft-view').textContent, 'pending load retained old display');
    await deny();
    pending.reject(new Error('offline')); await tick();
    await deny();
    window.loadTaskStatePanel('a');
    let slow = nextRequest();
    window.loadTaskStatePanel('a');
    reply(nextRequest(), conv('a', {...oldBundle,stale:true}, {...oldDraft,stale:true})); await tick();
    reply(slow, conv('a', oldBundle, oldDraft)); await tick();
    await deny();
    window.loadTaskStatePanel('a'); slow = nextRequest();
    window._activeConversationId = 'b'; window.loadTaskStatePanel('b');
    reply(nextRequest(), conv('b', freshBundle, freshDraft)); await tick();
    reply(slow, conv('a',oldBundle,oldDraft)); await tick();
    check(el('estimate-draft-view').textContent === freshDraft.text, 'other conversation restored old draft');
    window.loadTaskStatePanel('a'); await tick();
    check(requests.length === 0 && el('estimate-draft-view').textContent === freshDraft.text, 'late other-conversation callback disturbed current display');
    window.loadTaskStatePanel('b');
    reply(nextRequest(), conv('a',oldBundle,oldDraft)); await tick(); await deny();
    window.loadTaskStatePanel('b');
    reply(nextRequest(), {success:false,error:'OLD_DRAFT_MARKER'}, 404); await tick(); await deny();
    window.loadTaskStatePanel('b');
    reply(nextRequest(), conv('b',freshBundle,freshDraft)); await tick();
    window.loadTaskStatePanel('b'); slow = nextRequest();
    window.reopenTaskStep('step_a'); const mutation = nextRequest();
    check(mutation.url.endsWith('/reopen'), 'reopen mutation missing');
    await deny();
    reply(slow,conv('b',freshBundle,freshDraft)); await tick(); await deny();
    window.loadTaskStatePanel('b'); await tick();
    check(requests.length === 0, 'refresh during correction was not fenced');
    reply(mutation,{success:true,checkpoint:{revision:3}}); await tick();
    reply(nextRequest(),conv('b',{...freshBundle,stale:true},{...freshDraft,stale:true})); await tick();
    await deny();
    await load(freshBundle,freshDraft,'b');
    window.reopenTaskStep('step_a'); nextRequest().reject(new Error('uncertain correction')); await tick(); await deny();
    await load(freshBundle,freshDraft,'b');
    window.loadTaskStatePanel(null); await deny();
    check(el('task-state-panel').style.display === 'none', 'no-conversation panel visible');
    return 'PASS stale estimate display/copy, legacy and rebuilt summaries, refresh/reopen fencing';
}

const source = fs.readFileSync(process.argv[2] || path.join(__dirname, '..', 'project_guardian', 'ui_control_panel.py'), 'utf8');
exercise(source, (script, window, document, navigator, fetch) => vm.runInNewContext(script, {window, document, navigator, fetch, CONTAINED_DASHBOARD: true, RESTRICTED_IDENTITY: 'dashboard-operator', RESTRICTED_TOKEN: 'synthetic-credential'})).then(console.log).catch(error => { console.error(error); process.exitCode = 1; });
