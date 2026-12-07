/* Work board page (workboard-page.js, claunch-29dda): the readings it draws
   -- spans, ages, deadlines, which rows of a tree are folded, the chain from
   a tree's root to a session -- without a browser. */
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

// A live tree: root (live) > a (ended) > a1 (live), root > b (ended) > b1 (ended).
const tree = { root: 'r', nodes: [
  { name: 'r', depth: 0, live: true, parent: null },
  { name: 'a', depth: 1, live: false, parent: 'r' },
  { name: 'a1', depth: 2, live: true, parent: 'a' },
  { name: 'b', depth: 1, live: false, parent: 'r' },
  { name: 'b1', depth: 2, live: false, parent: 'b' },
] };
// folded: the ended `a` stays because a live session is under it; the ended
// `b` branch is folded away whole
assert.deepStrictEqual(Array.from(page.visibleNodes(tree, false), n => n.name), ['r', 'a', 'a1']);
assert.deepStrictEqual(Array.from(page.visibleNodes(tree, true), n => n.name), ['r', 'a', 'a1', 'b', 'b1']);
// the root row is always kept, even when it has ended
const restingRoot = { nodes: [{ name: 'x', depth: 0, live: false }, { name: 'x1', depth: 1, live: false }] };
assert.deepStrictEqual(Array.from(page.visibleNodes(restingRoot, false), n => n.name), ['x']);

const board = { trees: [tree], resting: [{ root: 'q', nodes: [{ name: 'q', issue: 'c-2', depth: 0 }] }] };
tree.nodes[0].issue = 'c-1'; tree.nodes[2].issue = 'c-3'; tree.nodes[4].issue = 'c-1';
assert.deepStrictEqual(Array.from(page.issueIds(board)), ['c-1', 'c-3', 'c-2']);
assert.deepStrictEqual(Array.from(page.pathTo(board, 'r', 'a1')), ['r', 'a', 'a1']);
assert.deepStrictEqual(Array.from(page.pathTo(board, 'nope', 'z')), ['z']);

assert.strictEqual(page.stateOf({ live: true, status: 'busy' }).cls, 'busy');
assert.strictEqual(page.stateOf({ live: true, status: 'idle' }).text, '대기');
assert.strictEqual(page.stateOf({ live: false, category: 'hold' }).text, '보류');

console.log('workboard_check: ok');
