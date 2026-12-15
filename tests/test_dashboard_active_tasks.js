const fs = require('fs');

const assert = (value, message) => { if (!value) throw Error(message); };
const elements = {};
const element = id => elements[id] || (elements[id] = {
  className: '',
  style: {},
  textContent: '',
});
global.document = {getElementById: element};

const source = fs.readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const start = source.indexOf('        function updateDashboard(data) {');
const end = source.indexOf('        // addLog function moved', start);
if (start < 0 || end < 0) throw Error('embedded updateDashboard caller not found');
eval(source.slice(start, end));

const render = data => {
  updateDashboard(data);
  return element('active-tasks').textContent;
};

assert(render({system: {tasks: {active_tasks: 0}, operational_stats: {total_tasks_processed: 17}}}) === '0',
  'explicit zero replaced by lifetime count: ' + element('active-tasks').textContent);
assert(render({system: {tasks: {active_tasks: 4}, operational_stats: {total_tasks_processed: 17}}}) === '4',
  'positive active count not rendered');
assert(render({system: {operational_stats: {total_tasks_processed: 17}}}) === 'Unavailable',
  'missing count used lifetime count: ' + element('active-tasks').textContent);
assert(render({loop: {running: true, paused: false, queue_size: 2}}) === 'Unavailable',
  'absent system left stale active count');

for (const value of [-1, 1.5, NaN, '3', null]) {
  assert(render({system: {tasks: {active_tasks: value}}}) === 'Unavailable',
    'invalid count rendered: ' + String(value));
}

assert(element('status-text').textContent === 'Connected (Limited)',
  'unrelated status rendering changed');
console.log('PASS dashboard active task count');
