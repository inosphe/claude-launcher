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

// ---- dependency flattening ------------------------------------------------
// a transitive dependency is dropped and a linear chain becomes one edge
const chainRow = {
  id: 'r-1', kind: 'epic', issue_id: 'r-1', title: 'root', issue: { id: 'r-1', updated_at: 1 },
  issue_edges: [
    { from: 'a', to: 'r-1', type: 'parent-child' },
    { from: 'b', to: 'r-1', type: 'parent-child' },
    { from: 'c', to: 'r-1', type: 'parent-child' },
    { from: 'a', to: 'b', type: 'blocks' },
    { from: 'b', to: 'c', type: 'blocks' },
    { from: 'a', to: 'c', type: 'blocks' },
  ],
  events: [
    ev({ id: 'issue:a', kind: 'issue', issue_id: 'a', parent_issue: 'r-1', at: 2 }),
    ev({ id: 'issue:b', kind: 'issue', issue_id: 'b', parent_issue: 'r-1', at: 3 }),
    ev({ id: 'issue:c', kind: 'issue', issue_id: 'c', parent_issue: 'r-1', at: 4 }),
  ],
};
const cl = page.layoutRow(chainRow);
const deps = cl.edges.filter(e => e.type === 'dep');
assert.strictEqual(deps.length, 1);
assert.strictEqual(deps[0].from, 'issue:a');
assert.strictEqual(deps[0].to, 'issue:c');
assert.deepStrictEqual(Array.from(deps[0].via), ['issue:b']);
assert.ok(deps[0].chain);
assert.strictEqual(cl.edges.filter(e => e.type === 'parent').length, 3);

// a pair joined by two relation kinds draws one line (the higher-ranked type)
const dupRow = {
  id: 'd-1', kind: 'issue', issue_id: 'd-1', title: 'root', issue: { id: 'd-1', updated_at: 1 },
  issue_edges: [],
  events: [
    ev({ id: 'issue:x', kind: 'issue', issue_id: 'x', parent_issue: 'd-1', at: 2,
         assignee: 'w', sessions: ['w'] }),
    ev({ id: 'session:w', kind: 'session', session: 'w', issues: ['x'], at: 3 }),
  ],
};
const dl = page.layoutRow(dupRow);
const pairEdges = dl.edges.filter(e => e.from === 'issue:x' && e.to === 'session:w');
assert.strictEqual(pairEdges.length, 1);

// ---- orthogonal rounded routing ------------------------------------------
const routed = page.routeEdges(lay);
assert.strictEqual(routed.length, lay.edges.length);
const verticalXs = [];
for (const e of routed) {
  assert.ok(e.d.length > 0, e.from);
  assert.doesNotMatch(e.d, /C/, 'no bezier curves');
  assert.ok(e.hops.length >= 1);
  for (const hop of e.hops) {
    assert.ok(hop.length >= 2);
    for (let i = 1; i < hop.length; i++) {
      const a = hop[i - 1], b = hop[i];
      const sameX = Math.abs(a.x - b.x) < 0.01;
      const sameY = Math.abs(a.y - b.y) < 0.01;
      assert.ok(sameX || sameY, `segment not axis-aligned in ${e.from} -> ${e.to}`);
      if (sameX && !sameY) verticalXs.push(a.x);
    }
  }
}
// rounded corners: every multi-segment hop carries a quadratic corner
const multi = routed.find(e => e.hops.some(h => h.length > 2));
assert.ok(multi && /Q/.test(multi.d));
// each vertical track has its own x: no two vertical segments overlap
assert.strictEqual(new Set(verticalXs).size, verticalXs.length);
// a long edge (many columns / long Manhattan span) turns on a vertical track
// near the middle of its span, inside a column corridor (never over a node)
const longLayout = {
  root: 'epic:f-1', rootBand: 'band:f-1', columns: 8,
  bands: [{ key: 'band:f-1', nodes: [] }, { key: 'band:session:w', nodes: [] }],
  nodes: [
    { key: 'epic:f-1', col: 0, band: 'band:f-1' },
    { key: 'session:w', col: 7, band: 'band:session:w' },
  ],
  edges: [{ from: 'epic:f-1', to: 'session:w', type: 'works' }],
};
const fr = page.routeEdges(longLayout)[0];
assert.strictEqual(fr.hops[0].length, 4, 'a long edge is routed H-V-H');
const fx = fr.hops[0][1].x;
assert.strictEqual(fr.hops[0][2].x, fx);
const midCorridor = 3;   // floor((0 + 6) / 2)
const corridorLeft = page.GUTTER + midCorridor * page.COL_W + page.NODE_W;
assert.ok(fx >= corridorLeft && fx <= corridorLeft + 24 + 0.01,
  `vertical track ${fx} is not in the middle corridor`);

// a short edge turns near its source column
const shortLayout = {
  ...longLayout,
  nodes: [
    { key: 'epic:f-1', col: 0, band: 'band:f-1' },
    { key: 'session:w', col: 1, band: 'band:session:w' },
  ],
  edges: [{ from: 'epic:f-1', to: 'session:w', type: 'works' }],
};
const sr = page.routeEdges(shortLayout)[0];
const sx = sr.hops[0][1].x;
const srcCorridor = page.GUTTER + page.NODE_W;
assert.ok(sx >= srcCorridor && sx <= srcCorridor + 24 + 0.01,
  `a short edge turns next to its source (${sx})`);

// ---- the default flow lines: one time spine per band + entry connectors ----
const fg = page.flowGraph(lay);
assert.ok(fg.every(e => e.type === 'flow' || e.type === 'entry'));
const flowEdges = fg.filter(e => e.type === 'flow');
const entryEdges = fg.filter(e => e.type === 'entry');
const byKey = new Map(lay.nodes.map(n => [n.key, n]));
// every band's nodes are chained in time order (consecutive columns of the band)
for (const e of flowEdges) {
  const a = byKey.get(e.from), b = byKey.get(e.to);
  assert.strictEqual(a.band, b.band);
  assert.ok(b.col > a.col);
  const between = lay.nodes.filter(n => n.band === a.band && n.col > a.col && n.col < b.col);
  assert.strictEqual(between.length, 0, `${e.from} -> ${e.to} skips a band node`);
  assert.strictEqual(e.hops.length, 1);
  assert.strictEqual(e.hops[0].length, 2);
  assert.strictEqual(e.hops[0][0].y, e.hops[0][1].y);   // a straight horizontal spine
}
assert.strictEqual(flowEdges.length, 2 + 7);   // root band 3 nodes, s1 band 8 nodes
// one entry connector per non-root band, from the epic root to its first node
assert.strictEqual(entryEdges.length, lay.bands.length - 1);
for (const band of lay.bands.slice(1)) {
  const first = lay.nodes.filter(n => n.band === band.key).sort((p, q) => p.col - q.col)[0];
  const e = entryEdges.find(x => x.to === first.key);
  assert.ok(e, `no entry for ${band.key}`);
  assert.strictEqual(e.from, 'epic:c-1');
}
// the default view draws no exact relation lines (parent/dep/works/...)
assert.ok(!fg.some(e => ['parent', 'dep', 'works', 'spawn', 'thread', 'pin', 'attach'].includes(e.type)));
// a session row's root session is the entry anchor when there is no epic node
const sf = page.flowGraph(slay);
assert.deepStrictEqual(Array.from(sf, e => [e.from, e.to, e.type]),
  [['session:s9', 'gate:g9', 'flow']]);

// ---- waits, synchronisation and bottlenecks --------------------------------
assert.match(page.nodeClass({ kind: 'issue', waiting: true }, false), /\bwaiting\b/);
assert.match(page.nodeClass({ kind: 'issue', waiting: true, sync: true }, false), /\bsync\b/);
assert.match(page.nodeClass({ kind: 'issue', bottleneck: true }, false), /\bbottleneck\b/);
assert.doesNotMatch(page.nodeClass({ kind: 'issue' }, false), /\b(waiting|sync|bottleneck)\b/);

const WR = {
  id: 'w-0', kind: 'epic', issue_id: 'w-0', title: 'epic',
  issue: { id: 'w-0', title: 'epic', status: 'in_progress', updated_at: 10 },
  issue_edges: [
    { from: 'w-1', to: 'w-0', type: 'parent-child' },
    { from: 'w-2', to: 'w-0', type: 'parent-child' },
  ],
  waits: [
    { from: 'w-1', to: 'w-2', to_in_row: true },
    { from: 'w-2', to: 'w-0', to_in_row: true },
    { from: 'w-1', to: 'w-out', to_in_row: false },
  ],
  events: [
    ev({ id: 'issue:w-1', kind: 'issue', issue_id: 'w-1', parent_issue: 'w-0', at: 20, title: 'w1', waiting: true }),
    ev({ id: 'issue:w-2', kind: 'issue', issue_id: 'w-2', parent_issue: 'w-0', at: 30, title: 'w2', waiting: true, sync: true, bottleneck: true }),
  ],
};
const wl = page.layoutRow(WR);
// in-row waits become wait edges; the external blocker has no node here
assert.deepStrictEqual(Array.from(wl.waits, e => [e.from, e.to, e.type]),
  [['issue:w-1', 'issue:w-2', 'wait'], ['issue:w-2', 'epic:w-0', 'wait']]);
const wf = page.flowGraph(wl);
const waitEdges = wf.filter(e => e.type === 'wait');
assert.strictEqual(waitEdges.length, 2);
// wait rails sit off the band spine so they do not cover the flow line
const rootSpine = wf.find(e => e.type === 'flow' && e.from === 'epic:w-0');
const waitRail = waitEdges.find(e => e.from === 'issue:w-2');
assert.notStrictEqual(waitRail.hops[0][0].y, rootSpine.hops[0][0].y);

// ---- row filters: recent activity and long tail ----------------------------
const filterNow = 2_000_000_000;
const recentRow = { id: 'r1', last_activity_at: filterNow - 3600, activity_span: 0, active_days: 1 };
const oldRow = { id: 'r2', last_activity_at: filterNow - 40 * 86400, activity_span: 3600, active_days: 1 };
const longTail = { id: 'r3', last_activity_at: filterNow - 40 * 86400,
  activity_span: 20 * 86400, active_days: 5 };
// span long but seen on one day: not long tail
const oneDaySpan = { id: 'r4', last_activity_at: filterNow - 40 * 86400,
  activity_span: 20 * 86400, active_days: 1 };
const pinnedOld = { id: 'r5', pinned: true, last_activity_at: filterNow - 40 * 86400 };
const needsOld = { id: 'r6', needs_user: 2, last_activity_at: filterNow - 40 * 86400 };
assert.ok(page.isRecentRow(recentRow, filterNow, 7));
assert.ok(!page.isRecentRow(oldRow, filterNow, 7));
assert.ok(page.isLongTailRow(longTail));
assert.ok(!page.isLongTailRow(oneDaySpan));
assert.ok(page.rowMatchesFilter(recentRow, 'focus', 7, filterNow));
assert.ok(!page.rowMatchesFilter(oldRow, 'focus', 7, filterNow));
assert.ok(page.rowMatchesFilter(longTail, 'focus', 7, filterNow));
assert.ok(page.rowMatchesFilter(longTail, 'longtail', 7, filterNow));
assert.ok(!page.rowMatchesFilter(recentRow, 'longtail', 7, filterNow));
assert.ok(page.rowMatchesFilter(recentRow, 'recent', 7, filterNow));
assert.ok(!page.rowMatchesFilter(longTail, 'recent', 7, filterNow));
assert.ok(page.rowMatchesFilter(oldRow, 'all', 7, filterNow));
// pinned rows and rows with a user decision stay visible under every filter
assert.ok(page.rowMatchesFilter(pinnedOld, 'recent', 7, filterNow));
assert.ok(page.rowMatchesFilter(needsOld, 'longtail', 7, filterNow));

// ---- repeated session messages are stacked into one node -------------------
const MSG_BASE = {
  id: 'm-0', kind: 'issue', issue_id: 'm-0', title: 'messages',
  issue: { id: 'm-0', title: 'messages', status: 'in_progress', updated_at: 10 },
  issue_edges: [],
  events: [
    ev({ id: 'session:a', kind: 'session', session: 'a', issues: ['m-0'], at: 10, title: 'a' }),
    ev({ id: 'session:b', kind: 'session', session: 'b', issues: ['m-0'], at: 11, title: 'b' }),
    ev({ id: 'message:m1', kind: 'message', session: 'a', from_: 'a', to: ['b'],
      sessions: ['a', 'b'], at: 100, title: 'a → b', detail: 'one' }),
    ev({ id: 'message:m2', kind: 'message', session: 'a', from_: 'a', to: ['b'],
      sessions: ['a', 'b'], at: 200, title: 'a → b', detail: 'two' }),
    ev({ id: 'message:m3', kind: 'message', session: 'b', from_: 'b', to: ['a'],
      sessions: ['b', 'a'], at: 150, title: 'b → a', detail: 'three' }),
    ev({ id: 'message:m4', kind: 'message', session: 'a', from_: 'a', to: ['b', 'c'],
      sessions: ['a', 'b', 'c'], at: 120, title: 'a → b, c', detail: 'broadcast' }),
    ev({ id: 'message:m5', kind: 'message', session: 'b', from_: 'b', to: ['a'],
      sessions: ['a', 'b'], at: 300, title: 'b → a', detail: 'four' }),
  ],
};
const ml = page.layoutRow(MSG_BASE);
const mKeys = Array.from(ml.nodes, n => n.key);
assert.ok(mKeys.includes('msgstack:a|b'), 'repeated pair is one stack node');
for (const gone of ['message:m1', 'message:m2', 'message:m3', 'message:m5']) {
  assert.ok(!mKeys.includes(gone), `${gone} is inside the stack`);
}
assert.ok(mKeys.includes('message:m4'), 'a broadcast with several recipients stays on its own');
const stackNode = ml.nodes.find(n => n.key === 'msgstack:a|b');
assert.strictEqual(stackNode.event.stack, true);
assert.strictEqual(stackNode.event.stack_count, 4);
assert.deepStrictEqual(Array.from(stackNode.event.directions), ['a → b', 'b → a']);
assert.strictEqual(stackNode.event.title, 'a ↔ b');
assert.deepStrictEqual(Array.from(stackNode.event.members, m => m.detail),
  ['one', 'three', 'two', 'four']);
assert.strictEqual(stackNode.event.at, 300);           // newest message positions the node
assert.match(page.nodeClass(stackNode.event, false), /\bstacked\b/);
const stackAttach = Array.from(ml.edges
  .filter(e => e.to === 'msgstack:a|b' && e.type === 'attach'),
  e => e.from).sort();
assert.deepStrictEqual(stackAttach, ['session:a', 'session:b']);
// one direction only: the stack keeps the direction arrow as its title
const single = page.layoutRow({
  ...MSG_BASE, id: 'm-1', issue_id: 'm-1',
  events: MSG_BASE.events.filter(e => !['message:m3', 'message:m4', 'message:m5'].includes(e.id)),
});
const singleStack = single.nodes.find(n => n.key === 'msgstack:a|b').event;
assert.strictEqual(singleStack.stack_count, 2);
assert.deepStrictEqual(Array.from(singleStack.directions), ['a → b']);
assert.strictEqual(singleStack.title, 'a → b');

// ---- agent-created issues with no row ride the creator session event -------
const creatorRow = {
  id: 'epic-x', kind: 'epic', issue_id: 'epic-x',
  issue: { id: 'epic-x', title: 'epic', status: 'open' }, title: 'epic',
  events: [
    { id: 'session:s9', kind: 'session', kind_label: '세션', session: 's9',
      title: 's9', at: 50, state: 'running', status: 'busy', category: 'running',
      live: true, busy: true, issues: [], parent: null,
      created_issues: [
        { id: 'u-new', title: 'new lost', status: 'open', priority: 2,
          issue_type: 'task', assignee: '', created_by: 's9', created_at: 200,
          updated_at: 250, parent: null, root: 'u-new' },
        { id: 'u-old', title: 'old lost', status: 'open', priority: 3,
          issue_type: 'bug', assignee: '', created_by: 's9', created_at: 100,
          updated_at: 120, parent: null, root: 'u-old' },
      ] },
  ],
  issue_edges: [], waits: [], bottlenecks: [],
};
const crLayout = page.layoutRow(creatorRow);
assert.deepStrictEqual(Array.from(crLayout.nodes, n => n.key),
  ['epic:epic-x', 'session:s9', 'issue:u-old', 'issue:u-new']);
const oldNode = crLayout.nodes.find(n => n.key === 'issue:u-old');
const newNode = crLayout.nodes.find(n => n.key === 'issue:u-new');
const sessNode = crLayout.nodes.find(n => n.key === 'session:s9');
assert.strictEqual(oldNode.at, 100);
assert.strictEqual(newNode.at, 200);
assert.strictEqual(oldNode.band, sessNode.band);
assert.strictEqual(newNode.band, sessNode.band);
assert.strictEqual(crLayout.bands.length, 2);
assert.strictEqual(oldNode.event.issue_id, 'u-old');
assert.strictEqual(oldNode.event.href, '#/beads/u-old');
assert.strictEqual(oldNode.event.created_by_session, 's9');
assert.ok(oldNode.event.detail.includes('만든 세션 s9'));
assert.ok(crLayout.edges.some(e => e.from === 'session:s9' && e.to === 'issue:u-old'
  && e.type === 'attach'));
assert.ok(crLayout.edges.some(e => e.from === 'session:s9' && e.to === 'issue:u-new'
  && e.type === 'attach'));
assert.ok(!crLayout.edges.some(e => e.to === 'issue:u-old' && e.type === 'parent'));
// an issue already present as its own event is not duplicated
const withExisting = {
  ...creatorRow,
  events: creatorRow.events.concat([
    { id: 'issue:u-old', kind: 'issue', kind_label: '일감', issue_id: 'u-old',
      title: 'old lost', at: 100, status: 'open', assignee: '', sessions: [] },
  ]),
};
const crLayout2 = page.layoutRow(withExisting);
assert.strictEqual(crLayout2.nodes.filter(n => n.key === 'issue:u-old').length, 1);

// ---- virtual session-set groups --------------------------------------------
const grp = { id: 'grp:abc', key: ['s1', 's2'], sessions: ['s1', 's2'],
  source: 'creator', purity: 0.75, row_ids: ['r1', 'r3'] };
const groupedRows = [
  { id: 'r1', group: grp },
  { id: 'r2', group: null },
  { id: 'r3', group: grp },
];
const arranged = page.arrangeGroups(groupedRows, [grp]);
assert.deepStrictEqual(Array.from(arranged, s => s.kind), ['group', 'row']);
assert.deepStrictEqual(Array.from(arranged[0].rows, r => r.id), ['r1', 'r3']);
assert.strictEqual(arranged[0].group.id, 'grp:abc');
assert.strictEqual(arranged[1].row.id, 'r2');
// a group with fewer than two visible rows stays standalone
const oneVisible = page.arrangeGroups([{ id: 'r1', group: grp }], [grp]);
assert.deepStrictEqual(Array.from(oneVisible, s => s.kind), ['row']);
assert.strictEqual(oneVisible[0].row.id, 'r1');
// a row's group object works even when the board's group list is absent
const fallback = page.arrangeGroups(groupedRows, []);
assert.deepStrictEqual(Array.from(fallback, s => s.kind), ['group', 'row']);
assert.strictEqual(fallback[0].group.id, 'grp:abc');

// ---- closed rows start collapsed -------------------------------------------
assert.strictEqual(page.isClosedRow({ issue: { status: 'closed' } }), true);
assert.strictEqual(page.isClosedRow({ issue: { status: 'open' } }), false);
assert.strictEqual(page.isClosedRow({ issue: { status: 'in_progress' } }), false);
assert.strictEqual(page.isClosedRow({ kind: 'session', issue: null }), false);
assert.strictEqual(page.isClosedRow(null), false);

// ---- selected node relations carry concrete evidence events ----------------
const relRow = {
  id: 'e', kind: 'epic', issue_id: 'e',
  issue: { id: 'e', title: 'epic e', status: 'open' }, title: 'epic e',
  events: [
    { id: 'issue:c1', kind: 'issue', kind_label: '일감', issue_id: 'c1',
      title: 'child issue', at: 30, parent_issue: 'e', status: 'open',
      assignee: 's1', sessions: ['s1'] },
    { id: 'session:p1', kind: 'session', kind_label: '세션', session: 'p1',
      title: 'p1', at: 10, parent: null, issues: [], created_issues: [] },
    { id: 'session:s1', kind: 'session', kind_label: '세션', session: 's1',
      title: 's1', at: 20, parent: 'p1', issues: ['c1'], created_issues: [] },
    { id: 'thread:t1', kind: 'thread', kind_label: '스레드', title: 'talk',
      at: 40, session: 's1', issues: ['c1'] },
  ],
  issue_edges: [], waits: [], bottlenecks: [],
};
const relLayout = page.layoutRow(relRow);
const parentEdge = relLayout.edges.find(e => e.type === 'parent' && e.to === 'issue:c1');
assert.ok(parentEdge && Array.isArray(parentEdge.evidence));
assert.ok(parentEdge.evidence.some(ev => ev.eventId === 'issue:c1'));
const spawnEdge = relLayout.edges.find(e => e.type === 'spawn'
  && e.from === 'session:p1' && e.to === 'session:s1');
assert.ok(spawnEdge && spawnEdge.evidence.some(ev => ev.eventId === 'session:s1'));
const rels = page.relatedRelations(relLayout, 'session:s1');
const works = rels.find(r => r.type === 'works' && r.peerKey === 'issue:c1');
assert.ok(works && works.direction === 'in');
assert.ok(works.evidence.some(ev => ev.eventId === 'session:s1'));
const spawn = rels.find(r => r.type === 'spawn' && r.peerKey === 'session:p1');
assert.ok(spawn && spawn.direction === 'in');
assert.ok(spawn.evidence.some(ev => ev.eventId === 'session:s1'));
const attach = rels.find(r => r.type === 'attach' && r.peerKey === 'thread:t1');
assert.ok(attach && attach.direction === 'out');
assert.ok(attach.evidence.some(ev => ev.eventId === 'thread:t1'));
assert.ok(rels.some(r => r.type === 'flow' && r.evidence.length >= 2));
const rootRels = page.relatedRelations(relLayout, 'epic:e');
const rootParent = rootRels.find(r => r.type === 'parent' && r.peerKey === 'issue:c1');
assert.ok(rootParent && rootParent.direction === 'out');
assert.ok(rootParent.evidence.some(ev => ev.eventId === 'issue:c1'));
assert.ok(page.relatedRelations(relLayout, 'missing-node').length === 0);

// ---- favorites flag a node, a stacked member, and a page-built event id -----
const favGateRow = { ...ROW, _favorite_event_ids: new Set(['gate:g']) };
const favGateLayout = page.layoutRow(favGateRow);
const favGateNode = favGateLayout.nodes.find(n => n.key === 'gate:g');
assert.strictEqual(favGateNode.event.favorite, true);
assert.match(page.nodeClass(favGateNode.event, false), /\bfavorite\b/);
assert.ok(!favGateLayout.nodes.find(n => n.key === 'plan:p').event.favorite);
// a favorite on a stack's own id marks the stacked node
const favStackLayout = page.layoutRow({
  ...MSG_BASE, _favorite_event_ids: new Set(['msgstack:a|b']),
});
const favStackNode = favStackLayout.nodes.find(n => n.key === 'msgstack:a|b');
assert.strictEqual(favStackNode.event.favorite, true);
assert.match(page.nodeClass(favStackNode.event, false), /\bfavorite\b/);
// a member event already flagged by the board marks the stack too
const memberFlagged = MSG_BASE.events.map(
  e => e.id === 'message:m2' ? { ...e, favorite: true } : e);
const memberStack = page.layoutRow({ ...MSG_BASE, events: memberFlagged })
  .nodes.find(n => n.key === 'msgstack:a|b');
assert.strictEqual(memberStack.event.favorite, true);
// an issue created by a session is flagged by its page-built id
const createdFavRow = {
  ...creatorRow, _favorite_event_ids: new Set(['issue:u-new']),
};
const createdFavNode = page.layoutRow(createdFavRow)
  .nodes.find(n => n.key === 'issue:u-new');
assert.strictEqual(createdFavNode.event.favorite, true);
assert.strictEqual(page.nodeClass(createdFavNode.event, false).includes('favorite'), true);

// ---- one factory, many views: the session work pane makes its own instance ---
assert.strictEqual(typeof page.create, 'function');
const panePage = page.create({ pane: true, session: 's1' });
assert.strictEqual(panePage.layoutRow(relRow).columns, page.layoutRow(relRow).columns);
assert.strictEqual(typeof panePage.arrangeGroups, 'function');

console.log('workboard_check: ok');
