/* Work board page (workboard-page.js, claunch-7oy1d): the readings and the
   time-flow layout it draws -- spans, ages, deadlines, a session event's
   state, node classes, the flow bands and the relation edges -- without a
   browser. */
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
assert.match(page.clock(0), /^\d\d-\d\d \d\d:\d\d$/);
assert.strictEqual(page.clock(null), '');

// session event state word and dot class
assert.strictEqual(page.stateOf({ live: true, state: 'busy' }).cls, 'busy');
assert.strictEqual(page.stateOf({ live: true, status: 'busy' }).cls, 'busy');
assert.strictEqual(page.stateOf({ live: true, status: 'idle' }).text, '대기');
assert.strictEqual(page.stateOf({ live: true, state: 'starting' }).text, '시작 중');
assert.strictEqual(page.stateOf({ live: false, category: 'hold' }).text, '보류');
assert.strictEqual(page.stateOf({ live: false, state: 'failed' }).text, '실패');

// decision kinds and the classes a node carries
assert.ok(page.isDecision('gate') && page.isDecision('nudge') && !page.isDecision('session'));
const hotCls = page.nodeClass({ kind: 'gate', needs_user: true, interested: true, pinned: false }, false);
assert.match(hotCls, /\bhot\b/);
assert.match(hotCls, /\bneeds\b/);
assert.match(hotCls, /\binterested\b/);
assert.doesNotMatch(page.nodeClass({ kind: 'gate', needs_user: true, interested: true, parked: true }, false), /\bhot\b/);
assert.doesNotMatch(page.nodeClass({ kind: 'gate', needs_user: true, interested: true, for_parent: true }, false), /\bhot\b/);
assert.doesNotMatch(page.nodeClass({ kind: 'plan', needs_user: true, interested: false }, false), /\bhot\b/);
assert.match(page.nodeClass({ kind: 'session', live: true, status: 'busy', interested: false }, true), /\bselected\b/);
assert.match(page.nodeClass({ kind: 'session', live: true, status: 'busy' }, false), /\bst-busy\b/);

// ---- the time-flow layout ------------------------------------------------
const ev = (over) => ({
  id: '', kind: '', kind_label: '', issue: 'c-1', session: null, title: '', detail: '',
  at: 0, href: null, needs_user: false, urgent: false, pinned: false, parked: false,
  interested: false, ...over,
});
const ROW = {
  id: 'c-1', kind: 'epic', issue_id: 'c-1', title: 'epic',
  issue: { id: 'c-1', title: 'epic', status: 'in_progress', updated_at: 10 },
  issue_edges: [
    { from: 'c-2', to: 'c-1', type: 'parent-child' },
    { from: 'c-3', to: 'c-1', type: 'parent-child' },
    { from: 'c-3', to: 'c-2', type: 'blocks' },
  ],
  events: [
    ev({ id: 'issue:c-2', kind: 'issue', issue_id: 'c-2', parent_issue: 'c-1', at: 20, title: 'child 2' }),
    ev({ id: 'issue:c-3', kind: 'issue', issue_id: 'c-3', parent_issue: 'c-1', at: 30, title: 'child 3' }),
    ev({ id: 'issue:c-4', kind: 'issue', issue_id: 'c-4', parent_issue: 'c-3', at: 25, title: 'grandchild' }),
    ev({ id: 'session:s1', kind: 'session', session: 's1', issues: ['c-2'], at: 40, title: 's1' }),
    ev({ id: 'session:s1-a', kind: 'session', session: 's1-a', parent: 's1', issues: [], at: 50, title: 's1-a' }),
    ev({ id: 'gate:g', kind: 'gate', session: 's1', at: 60, needs_user: true, title: 'gate' }),
    ev({ id: 'plan:p', kind: 'plan', session: 's1', at: 70, needs_user: true, title: 'plan' }),
    ev({ id: 'thread:t', kind: 'thread', session: 's1', issues: ['c-2'], at: 80, title: 'thread' }),
    ev({ id: 'pin:s1:c-2', kind: 'pin', session: 's1', pin_issue: 'c-2', pinned: true, at: 90, title: 's1' }),
    ev({ id: 'message:m', kind: 'message', session: 's1', sessions: ['s1'], at: 95, title: 'm' }),
    ev({ id: 'session:s2', kind: 'session', session: 's2', issues: [], at: 45, title: 's2' }),
  ],
};
const lay = page.layoutRow(ROW);
assert.strictEqual(lay.root, 'epic:c-1');
assert.strictEqual(lay.nodes[0].key, 'epic:c-1');
assert.strictEqual(lay.nodes[0].col, 0);
assert.strictEqual(lay.columns, lay.nodes.length);
assert.strictEqual(lay.columns, 12);
// columns run oldest to newest, the newest on the right
const timed = lay.nodes.filter(n => n.kind !== 'epic');
for (let i = 1; i < timed.length; i++) {
  assert.ok(timed[i].col > timed[i - 1].col);
  assert.ok(timed[i].at >= timed[i - 1].at, `${timed[i].key} is out of time order`);
}
assert.strictEqual(timed[timed.length - 1].key, 'message:m');
assert.strictEqual(lay.nodes.find(n => n.key === 'gate:g').col, 7);
// every node has its own column
assert.strictEqual(new Set(lay.nodes.map(n => n.col)).size, lay.nodes.length);

// bands: the epic root band first, then one flow band per session lineage.
// Child issues do not make lanes; they join the band of the session that
// worked them, and unworked issues stay in the epic band along the time axis.
const bandOf = Object.fromEntries(lay.nodes.map(n => [n.key, n.band]));
assert.strictEqual(bandOf['epic:c-1'], 'band:c-1');
assert.strictEqual(bandOf['issue:c-2'], 'band:session:s1');  // worked by s1
assert.strictEqual(bandOf['session:s1'], 'band:session:s1');
assert.strictEqual(bandOf['session:s1-a'], 'band:session:s1'); // inherits spawn parent
assert.strictEqual(bandOf['gate:g'], 'band:session:s1');    // follows its session
assert.strictEqual(bandOf['plan:p'], 'band:session:s1');
assert.strictEqual(bandOf['thread:t'], 'band:session:s1');
assert.strictEqual(bandOf['pin:s1:c-2'], 'band:session:s1');
assert.strictEqual(bandOf['message:m'], 'band:session:s1');
assert.strictEqual(bandOf['issue:c-3'], 'band:c-1');        // no work: epic band
assert.strictEqual(bandOf['issue:c-4'], 'band:c-1');        // nested child with no work
assert.strictEqual(bandOf['session:s2'], 'band:session:s2'); // no issue, no parent
assert.deepStrictEqual(Array.from(lay.bands, b => b.key),
  ['band:c-1', 'band:session:s1', 'band:session:s2']);
assert.strictEqual(lay.bands[0].kind, 'root');
assert.deepStrictEqual(Array.from(lay.bands[0].nodes),
  ['epic:c-1', 'issue:c-4', 'issue:c-3']);
assert.strictEqual(lay.bands[1].kind, 'session');
assert.strictEqual(lay.bands[1].label, 's1');
assert.strictEqual(lay.bands[1].nodes.length, 8);
assert.strictEqual(lay.bands[2].kind, 'session');

// one session assigned to many flat child issues makes one band, not a lane
// per issue (the staircase case)
const flat = page.layoutRow({
  id: 'e-1', kind: 'epic', issue_id: 'e-1', title: 'epic', issue: { id: 'e-1', updated_at: 1 },
  issue_edges: [
    { from: 'k-1', to: 'e-1', type: 'parent-child' },
    { from: 'k-2', to: 'e-1', type: 'parent-child' },
    { from: 'k-3', to: 'e-1', type: 'parent-child' },
  ],
  events: [
    ev({ id: 'issue:k-1', kind: 'issue', issue_id: 'k-1', parent_issue: 'e-1', assignee: 'w', at: 2 }),
    ev({ id: 'issue:k-2', kind: 'issue', issue_id: 'k-2', parent_issue: 'e-1', assignee: 'w', at: 3 }),
    ev({ id: 'issue:k-3', kind: 'issue', issue_id: 'k-3', parent_issue: 'e-1', assignee: 'w', at: 4 }),
    ev({ id: 'session:w', kind: 'session', session: 'w', issues: ['k-1', 'k-2', 'k-3'], at: 5 }),
  ],
});
assert.deepStrictEqual(Array.from(flat.bands, b => b.key), ['band:e-1', 'band:session:w']);
assert.deepStrictEqual(Array.from(flat.bands[1].nodes),
  ['issue:k-1', 'issue:k-2', 'issue:k-3', 'session:w']);
assert.strictEqual(flat.bands[0].nodes.length, 1);

// edges: issue tree, dependency, work link, spawn, attachments
const edgeSet = new Set(lay.edges.map(e => `${e.from}>${e.to}:${e.type}`));
for (const want of [
  'epic:c-1>issue:c-2:parent',
  'epic:c-1>issue:c-3:parent',
  'issue:c-3>issue:c-4:parent',      // synthesized from parent_issue
  'issue:c-3>issue:c-2:dep',
  'issue:c-2>session:s1:works',
  'session:s1>session:s1-a:spawn',
  'session:s1>gate:g:attach',
  'session:s1>plan:p:attach',
  'issue:c-2>thread:t:thread',
  'session:s1>thread:t:attach',
  'issue:c-2>pin:s1:c-2:pin',
  'session:s1>pin:s1:c-2:attach',
  'session:s1>message:m:attach',
]) {
  assert.ok(edgeSet.has(want), `missing edge ${want}`);
}
// no edge points at a node that is not drawn
const keys = new Set(lay.nodes.map(n => n.key));
for (const e of lay.edges) assert.ok(keys.has(e.from) && keys.has(e.to));

// a session row has no root node; its root session opens the first band
const srow = {
  id: 'session:s9', kind: 'session', issue_id: null, issue: null, title: 'ended',
  issue_edges: [],
  events: [
    ev({ id: 'session:s9', kind: 'session', session: 's9', at: 5, title: 's9' }),
    ev({ id: 'gate:g9', kind: 'gate', session: 's9', at: 6, needs_user: true, title: 'gate' }),
  ],
};
const slay = page.layoutRow(srow);
assert.strictEqual(slay.root, null);
assert.strictEqual(slay.bands[0].key, 'band:session:s9');
assert.strictEqual(slay.bands[0].kind, 'root');
assert.deepStrictEqual(Array.from(slay.nodes, n => n.key), ['session:s9', 'gate:g9']);
assert.deepStrictEqual(Array.from(slay.edges, e => `${e.from}>${e.to}:${e.type}`),
  ['session:s9>gate:g9:attach']);
assert.deepStrictEqual(Array.from(page.layoutRow({ id: 'x', issue_id: null, events: [] }).nodes), []);

// a cyclic issue graph and a cyclic spawn lineage terminate
const cyc = page.layoutRow({
  id: 'c-0', kind: 'issue', issue_id: 'c-0', title: 'root', issue: { id: 'c-0', updated_at: 1 },
  issue_edges: [
    { from: 'a', to: 'b', type: 'parent-child' },
    { from: 'b', to: 'a', type: 'parent-child' },
  ],
  events: [
    ev({ id: 'issue:a', kind: 'issue', issue_id: 'a', at: 2 }),
    ev({ id: 'issue:b', kind: 'issue', issue_id: 'b', at: 3 }),
  ],
});
assert.strictEqual(cyc.nodes.length, 3);
assert.strictEqual(cyc.bands.length, 1);   // a cyclic branch has no work, so it stays in the root band
const scyc = page.layoutRow({
  id: 'session:p', kind: 'session', issue_id: null, title: 'cyc', issue_edges: [],
  events: [
    ev({ id: 'session:p', kind: 'session', session: 'p', parent: 'q', at: 1 }),
    ev({ id: 'session:q', kind: 'session', session: 'q', parent: 'p', at: 2 }),
  ],
});
assert.strictEqual(scyc.nodes.length, 2);
assert.strictEqual(scyc.bands.length, 1);

// a gate on a pinned row is interested; nodeClass marks it hot
const hotNode = page.nodeClass({ kind: 'gate', needs_user: true, interested: true }, false);
assert.match(hotNode, /\bhot\b/);

console.log('workboard_check: ok');
