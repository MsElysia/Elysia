/* Run the dashboard's actual handoff code with an in-memory browser directory.
   Desktop applications and timers are controlled by the test. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createHash, webcrypto} = require('node:crypto');
const vm = require('node:vm');
const path = require('node:path');

// Reuse the panel, task loader, renderer and coordinated fixtures. Leave the
// original test registrations to their own test file.
const harness = vm.compileFunction(
    fs.readFileSync(path.join(__dirname, 'test_plan_review_preview_ui.js'), 'utf8') +
    '\nreturn {panel,tick,coordinate,selected,evaluated,answerA,answerB,preparePair};',
    ['require', 'Date', 'setTimeout', 'clearTimeout', 'crypto']);

const roles = ['sequencing', 'verification'];
const expires_ms = 1900000900000;

async function setup({manual=false, facts=false, supported=true} = {}) {
    let now = 1900000000000, serial = 0;
    const timers = new Map(), files = new Map(), writes = [], picks = [];
    function schedule(callback, delay) {
        timers.set(++serial, {callback, delay});
        return serial;
    }
    const cancel = id => timers.delete(id);
    const fixtures = harness(
        id => id === 'node:test' ? {test() {}} : require(id),
        class extends Date { static now() { return now; } }, schedule, cancel, webcrypto);
    const {panel, tick, coordinate, selected, preparePair} = fixtures;
    const p = panel();
    // Independently derive the expected names from the original JSON bytes.
    const codes = roles.map(role => createHash('sha256').update(JSON.stringify({
        version:1, role, expires_ms, question:selected.offline_review[role]
    })).digest('hex').slice(0, 32));
    const filename = (i, suffix='') => 'elysia-' + roles[i] + '-' + codes[i] + suffix + '.json';
    const replyName = i => filename(i, '.reply');
    const copied = [];
    p.window.crypto = webcrypto;
    p.window.navigator = {clipboard:{async writeText(value) { copied.push(value); }}};
    const directory = {
        name: 'ElysiaReview', kind: 'directory',
        async getFileHandle(name, {create=false} = {}) {
            if (!files.has(name) && !create) throw new DOMException('not found', 'NotFoundError');
            if (!files.has(name)) files.set(name, '');
            return {
                name, kind: 'file',
                async getFile() { return new File([files.get(name)], name); },
                async createWritable() {
                    let draft = '';
                    return {
                        async write(data) { draft = await new Blob([data]).text(); },
                        async close() { files.set(name, draft); writes.push(name); },
                        async abort() {}
                    };
                }
            };
        }
    };
    p.window.setTimeout = schedule;
    p.window.clearTimeout = cancel;
    if (supported) p.window.showDirectoryPicker = async options => {
        picks.push(options);
        return directory;
    };
    await p.load();
    if (manual) await preparePair(p);
    else {
        p.field('plan-coordinate-facts').checked = facts;
        coordinate(p).reply(selected);
        await tick();
    }
    const send = p.field('plan-desktop-send'), stop = p.field('plan-desktop-stop');
    async function start(waitForPicker = true) {
        assert.equal(typeof send.onclick, 'function');
        assert(!send.disabled);
        const pending = send.onclick();
        if (waitForPicker) await pending;
        await tick();
    }
    async function poll() {
        assert.equal(timers.size, 1, 'one bounded watcher');
        const [id, {callback, delay}] = timers.entries().next().value;
        timers.delete(id);
        assert(delay >= 1000);
        now += delay;
        callback();
        await tick();
    }
    function answers() {
        files.set(replyName(0), fixtures.answerA);
        files.set(replyName(1), fixtures.answerB);
    }
    return {...fixtures, ...p, start, poll, send, stop, answers, files, writes, picks, timers,
        codes, filename, replyName, copied, advance: ms => { now += ms; }, status: p.field('plan-desktop-status')};
}

for (const facts of [false, true]) {
    test('desktop handoff sends two scoped questions and judges only the complete pair, facts=' + facts, async () => {
        const p = await setup({facts});
        assert.equal(p.picks.length, 0);
        assert.equal(p.files.size, 0);
        p.advance(20000);  // Sending must not restart the original 15-minute expiry.
        await p.start();
        assert.equal(p.picks.length, 1);
        assert.equal(p.picks[0].mode, 'readwrite');
        assert.deepEqual(p.writes.slice().sort(), [p.filename(0), p.filename(1)]);
        for (const [i, role] of roles.entries()) {
            const file = JSON.parse(p.files.get(p.filename(i)));
            assert.deepEqual(file, {version:1, role, expires_ms,
                question:p.selected.offline_review[role]});
            assert(p.status.textContent.includes(p.codes[i]));
        }
        p.files.set(p.replyName(1), p.answerB);
        await p.poll();
        assert.equal(p.calls.length, 0);
        p.files.set(p.replyName(0), p.answerA);
        await p.poll();
        const check = p.take('/api/composition/receive-reviews');
        assert.deepEqual(check.body, {conversation_id:'A', batch_id:p.selected.offline_review.batch_id,
            sequencing:p.answerA, verification:p.answerB, evaluate_with_local_ai:true,
            ...(facts ? {use_review_facts:true} : {})});
        await p.window.receiveOfflinePlanReviews();
        assert.equal(p.calls.length, 0);
        check.reply(p.evaluated);
        await p.tick();
        assert.match(p.field('plan-review-result').textContent, /Check step 1 first/);
        assert.equal(p.timers.size, 0);
        assert.equal(p.window._offlinePlanPair, null);
    });
}

test('no desktop transfer for manual questions, absent picker or a partially pasted reply', async () => {
    for (const options of [{manual:true}, {supported:false}, {}]) {
        const p = await setup(options);
        if (!options.manual && options.supported !== false)
            p.field('plan-offline-sequencing-reply').value = p.answerA;
        if (p.send.onclick && !p.send.disabled) await p.start();
        assert.equal(p.picks.length, 0);
        assert.equal(p.writes.length, 0);
        assert.equal(p.timers.size, 0);
        assert.equal(p.calls.length, 0);
    }
});

test('one active watch blocks mixed replies and Stop restores manual handoff', async () => {
    const p = await setup();
    await p.start();
    assert.equal(p.field('plan-offline-receive').disabled, true);
    assert.equal(p.field('plan-offline-paste').disabled, true);
    assert.equal(p.send.disabled, true);
    assert.equal(p.timers.size, 1);
    p.stop.onclick();
    assert.equal(p.timers.size, 0);
    assert.equal(p.field('plan-offline-receive').disabled, false);
    const box = p.field('plan-offline-paste');
    assert.equal(box.disabled, false);
    for (const answer of [p.answerA, p.answerB]) {
        box.value = answer;
        box.oninput();
        assert.equal(box.value, '');
    }
    const pending = p.window.receiveOfflinePlanReviews();
    const manual = p.take('/api/composition/receive-reviews');
    assert.equal(manual.body.sequencing, p.answerA);
    assert.equal(manual.body.verification, p.answerB);
    manual.reply(p.evaluated);
    await pending;
    assert.equal(p.timers.size, 0);
    assert.equal(p.calls.length, 0);
});

test('cancelled folder selection never starts a watcher or exposes the error', async () => {
    const p = await setup();
    p.window.showDirectoryPicker = async () => { throw new DOMException('PRIVATE', 'AbortError'); };
    await p.start();
    assert.equal(p.calls.length, 0);
    assert.equal(p.files.size, 0);
    assert.equal(p.timers.size, 0);
    assert(!p.status.textContent.includes('PRIVATE'));
});

test('no writes after switching tasks during the picker or when an old handler runs again', async () => {
    const p = await setup();
    const picker = p.window.showDirectoryPicker;
    let grant;
    p.window.showDirectoryPicker = options => new Promise(resolve => { grant = () => resolve(picker(options)); });
    const old = p.send.onclick;
    await p.start(false);
    await p.load(3);
    grant();
    await p.tick();
    p.window.showDirectoryPicker = picker;
    old();
    await p.tick();
    assert.equal(p.picks.length, 1);
    assert.equal(p.files.size, 0);
    assert.equal(p.timers.size, 0);
});

test('pre-existing question or reply files cannot be overwritten or accepted as fresh', async () => {
    for (const [i, suffix] of [[0,''],[1,''],[0,'.reply'],[1,'.reply']]) {
        const p = await setup();
        const name = p.filename(i, suffix);
        p.files.set(name, 'prior data');
        await p.start();
        assert.equal(p.files.get(name), 'prior data');
        assert(!p.writes.includes(name));
        assert.equal(p.timers.size, 0);
        assert.equal(p.calls.length, 0);
    }
});

test('malformed, oversized, duplicate-key, swapped or unrelated replies cannot trigger evaluation', async () => {
    for (const altered of [
        () => 'bad', p => ' '.repeat(768) + p.answerA, p => p.answerB,
        p => p.answerA.replace('"step": 1', '"step": 2, "step": 1'),
        p => p.answerA.replace('a'.repeat(32), 'd'.repeat(32)),
        p => p.answerA.replace('missing_input', 'run_program')
    ]) {
        const p = await setup();
        await p.start();
        p.answers();
        p.files.set(p.replyName(0), altered(p));
        await p.poll();
        assert.equal(p.calls.length, 0);
    }
});

test('stop, task change, question edit and deadline suppress late file events', async () => {
    for (const change of ['stop', 'reload', 'edit', 'expiry']) {
        const p = await setup();
        await p.start();
        const late = p.timers.values().next().value.callback;
        if (change === 'stop') p.stop.onclick();
        if (change === 'reload') await p.load(9);
        if (change === 'edit') p.field('plan-offline-verification').value += 'extra';
        if (change === 'expiry') p.advance(900000);
        p.answers();
        if (p.timers.size) await p.poll();
        else { late(); await p.tick(); }
        assert.equal(p.calls.length, 0, change);
        assert.equal(p.timers.size, 0, change);
    }
});

test('a missing or replaced question on disk invalidates both returned replies', async () => {
    for (const replacement of [null, 'changed prompt']) {
        const p = await setup();
        await p.start();
        p.answers();
        if (replacement === null) p.files.delete(p.filename(1));
        else p.files.set(p.filename(0), p.files.get(p.filename(0)).replace('Order question', replacement));
        await p.poll();
        assert.equal(p.calls.length, 0);
        assert.equal(p.timers.size, 0);
        assert.equal(p.field('plan-offline-sequencing-reply').value, '');
        assert.equal(p.field('plan-offline-verification-reply').value, '');
    }
});

test('clipboard instructions contain only the requested handoff code and no task data', async () => {
    const p = await setup({facts:true});
    await p.start();
    assert.deepEqual(p.copied, []);
    const buttons = [0, 1].map(i => p.field('plan-desktop-copy-' + i));
    for (const [i, button] of buttons.entries()) {
        assert(!button.disabled && !button.hidden);
        await button.onclick();
        assert.equal(p.copied.length, i + 1);
        const message = p.copied[i];
        assert.deepEqual(message.match(/[a-f0-9]{32}/g), [p.codes[i]]);
        assert.match(message, /get_review/);
        assert.match(message, /submit_review/);
        // 'request_id' names a required field. Its actual value must stay out.
        assert(message.includes(roles[i]) && !message.includes(roles[1-i]));
        assert.doesNotMatch(message, /fixture quotes|both totals|Order question|Check question|ElysiaReview/i);
    }
    const late = buttons[0].onclick;
    p.advance(900000);
    await late();
    assert.equal(p.copied.length, 2);
    assert.equal(p.calls.length, 0);
});
