/* Work board page (workboard-page.js, claunch-7oy1d): the readings it draws
   -- spans, ages, deadlines, a session event's state, and which column each
   event kind lands in -- without a browser. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const src = fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/workboard-page.js'), 'utf8');
const ctx = vm.createContext({ globalThis: {}, Date, Number, String, Math, Set, Map, Array, Object });
ctx.globalThis = ctx;
vm.runInContext(src, ctx);
const page = ctx.WorkboardPage;

assert.strictEqual(page.span(0), '0초');
assert.strictEqual(page.span(59.4), '59초');
assert.strictEqual(page.span(60), '1분');
assert.strictEqual(page.span(3599), '59분');
assert.strictEqual(page.span(7200), '2시간');
assert.strictEqual(page.span(3 * 86400 + 5), '3일');
assert.strictEqual(page.ago(1000, 1120), '2분 전');
assert.strictEqual(page.ago(null, 1120), '');
assert.strictEqual(page.deadline(1300, 1000), '5분 후 마감');
assert.strictEqual(page.deadline(900, 1000), '마감 지남');
assert.strictEqual(page.deadline(undefined, 1000), '');

// session event state word and dot class
assert.strictEqual(page.stateOf({ live: true, state: 'busy' }).cls, 'busy');
assert.strictEqual(page.stateOf({ live: true, status: 'busy' }).cls, 'busy');
assert.strictEqual(page.stateOf({ live: true, status: 'idle' }).text, '대기');
assert.strictEqual(page.stateOf({ live: true, state: 'starting' }).text, '시작 중');
assert.strictEqual(page.stateOf({ live: false, category: 'hold' }).text, '보류');
assert.strictEqual(page.stateOf({ live: false, state: 'failed' }).text, '실패');

// the columns and the events each one takes
assert.deepStrictEqual(Array.from(page.KIND_COLUMNS, c => c.key),
  ['decisions', 'sessions', 'plan', 'issues', 'threads', 'messages', 'pins']);
const grouped = page.groupEvents([
  { id: 'gate:g', kind: 'gate' }, { id: 'nudge:n', kind: 'nudge' },
  { id: 'session:s', kind: 'session' }, { id: 'plan:s', kind: 'plan' },
  { id: 'issue:c', kind: 'issue' }, { id: 'thread:t', kind: 'thread' },
  { id: 'message:m', kind: 'message' }, { id: 'pin:s:c', kind: 'pin' },
  { id: 'unknown:x', kind: 'mystery' },
]);
assert.deepStrictEqual(Array.from(grouped.decisions, e => e.id), ['gate:g', 'nudge:n']);
assert.deepStrictEqual(Array.from(grouped.sessions, e => e.id), ['session:s']);
assert.deepStrictEqual(Array.from(grouped.plan, e => e.id), ['plan:s']);
assert.deepStrictEqual(Array.from(grouped.issues, e => e.id), ['issue:c']);
assert.deepStrictEqual(Array.from(grouped.threads, e => e.id), ['thread:t']);
assert.deepStrictEqual(Array.from(grouped.messages, e => e.id), ['message:m']);
assert.deepStrictEqual(Array.from(grouped.pins, e => e.id), ['pin:s:c']);
assert.deepStrictEqual(Array.from(page.groupEvents([]).sessions), []);

console.log('workboard_check: ok');
