// Run with: node --test tests/test_task_builder_activation.js
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname,
    '../project_guardian/ui/templates/task_builder.html'), 'utf8');
const start = template.indexOf('        async function submitTask(event) {');
const end = template.indexOf('        // Initialize on page load', start);
assert.ok(start >= 0 && end > start, 'actual template handler must be present');
const handler = template.slice(start, end);

async function submit({ requested = false, status = 200, payload, networkError = false }) {
    const alerts = [];
    const requests = [];
    const redirects = [];
    let prevented = 0;
    const fields = new Map([['task_id', 'TASK-SYNTHETIC'], ['task_type', 'RUN_ACCEPTANCE']]);
    if (requested) fields.set('activate_now', 'true');
    class FormData {
        constructor(target) { assert.equal(target, fields); this.fields = target; }
        get(name) { return this.fields.get(name) ?? null; }
    }
    const location = { set href(value) { redirects.push(value); } };
    const sandbox = {
        FormData, window: { location }, alert: (message) => alerts.push(message),
        fetch: async (url, options) => {
            requests.push({ url, options });
            if (networkError) throw new Error('synthetic network failure');
            return { ok: status >= 200 && status < 300, status, json: async () => payload };
        },
        event: { target: fields, preventDefault() { prevented++; } },
    };
    const result = await vm.runInNewContext(handler + '\nsubmitTask(event);', sandbox);
    assert.equal(result, false);
    assert.equal(prevented, 1);
    assert.equal(requests.length, 1, 'no retry or extra activation request');
    assert.equal(requests[0].url, '/tasks/create');
    assert.equal(requests[0].options.method, 'POST');
    assert.equal(requests[0].options.body.get('activate_now'), requested ? 'true' : null);
    assert.equal(alerts.length, 1);
    return { message: alerts[0], redirects };
}

const created = { status: 'created', task_id: 'TASK-SYNTHETIC' };

test('no requested activation preserves creation message and redirect', async () => {
    const result = await submit({ payload: { ...created, activation_status: 'not_requested' } });
    assert.equal(result.message, 'Task created: TASK-SYNTHETIC');
    assert.deepEqual(result.redirects, ['/']);
});

test('confirmed requested activation is explicitly reported', async () => {
    const result = await submit({ requested: true, payload: { ...created, activation_status: 'confirmed' } });
    assert.equal(result.message, 'Task created and activation confirmed: TASK-SYNTHETIC');
    assert.deepEqual(result.redirects, ['/']);
});

for (const activation of ['unconfirmed', undefined, 'unknown', 'not_requested', null]) {
    test(`requested activation ${String(activation)} does not imply confirmation`, async () => {
        const payload = { ...created };
        if (activation !== undefined) payload.activation_status = activation;
        const result = await submit({ requested: true, payload });
        assert.equal(result.message, 'Task saved: TASK-SYNTHETIC. Activation not confirmed. Check the current task on the dashboard.');
        assert.deepEqual(result.redirects, ['/']);
    });
}

for (const status of [409, 500]) {
    test(`HTTP ${status} preserves error and does not redirect`, async () => {
        const result = await submit({ requested: true, status, payload: { detail: 'synthetic error' } });
        assert.equal(result.message, 'Error: synthetic error');
        assert.deepEqual(result.redirects, []);
    });
}

test('network error is reported with no redirect or retry', async () => {
    const result = await submit({ requested: true, networkError: true });
    assert.equal(result.message, 'Error: synthetic network failure');
    assert.deepEqual(result.redirects, []);
});
