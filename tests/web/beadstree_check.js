/* Real beads-tree-pane.js (claunch-e8nos): the session's beads tree pane over
   /api/sessions/<name>/beads/tree.

   What this holds the module to, one property at a time:

   * The forest is drawn in the depth order and indentation the daemon sent —
     the pane does not re-derive the hierarchy (a second implementation of
     that rule is how the pane and the board would drift apart).
   * Every row: status badge, issue id linking to the Beads page, the owner
     chip, the title. A child's issue wears `child` and the session's own
     wears `mine` — that distinction is the whole reason this pane exists
     beside the detail panel's list.
   * All text through textContent: an issue title is a session's writing and
     a title holding markup is drawn as markup-by-text, never as nodes.
   * The states: no board, the board unavailable, an empty forest, a cut
     forest, and a failed request.
   * The 5 s poll redraws only when the answer moved — a poll that brings the
     same forest leaves the DOM (and a reader's selection in it) alone.

   The harness began RED against the base commit (ea3fee182): the module did
   not exist there and neither did the button, so every assertion below would
   have failed on a missing element rather than passing on nothing. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const STATIC = path.join(__dirname, '..', '..', 'src', 'claude_launcher', 'web', 'static');

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attributes = {};
    this.className = '';
    this.textContent = '';
    this.href = '';
    this.title = '';
    this.dataset = {};
    this.parent = null;
  }
  append(...items) { for (const i of items) { if (i && typeof i === 'object') i.parent = this; this.children.push(i); } }
  appendChild(i) { this.append(i); return i; }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); this.parent = null; }
  contains(other) { for (let n = other; n; n = n.parent) if (n === this) return true; return false; }
  /* Every node under this one, in draw order. */
  all() {
    const out = [];
    const walk = (n) => { for (const c of n.children) { if (c && typeof c === 'object') { out.push(c); walk(c); } } };
    walk(this);
    return out;
  }
  text() {
    return [this.textContent, ...this.all().map(c => c.textContent)].join(' ');
  }
}

/* The daemon's answer, shaped as daemon/beads.py session_tree returns it: a
   flat list in draw order, each node carrying its depth. */
function payload(over) {
  return Object.assign({
    available: true, error: null, truncated: false,
    session: 'lead', issue: 'a', board: 'claunch', db: '/x/.beads/beads.db',
    root: '/x',
    sessions: [
      {name: 'lead', parent: null, status: 'busy'},
      {name: 'kid1', parent: 'lead', status: 'busy'},
      {name: 'kid2', parent: 'lead', status: 'idle'},
    ],
    nodes: [
      {id: 'a', title: 'the lead\'s round', status: 'in_progress', priority: 2,
       assignee: 'lead', owner: 'lead', mine: true, depth: 0},
      {id: 'b', title: 'kid1\'s slice', status: 'open', priority: 2,
       assignee: 'kid2', owner: 'kid1', mine: false, depth: 0},
      {id: 'b1', title: 'a sub-issue of it', status: 'blocked', priority: 3,
       assignee: null, owner: null, mine: true, depth: 1},
    ],
    edges: [{from: 'b1', to: 'b'}],
  }, over || {});
}

async function main() {
  const src = fs.readFileSync(path.join(STATIC, 'beads-tree-pane.js'), 'utf-8');
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf-8');
  const app = fs.readFileSync(path.join(STATIC, 'app.js'), 'utf-8');

  // ---- the pane is reachable at all --------------------------------------
  assert(html.includes('id="term-beadstreebtn"'), 'the header button is in the template');
  assert(html.includes('<script src="static/beads-tree-pane.js"></script>'),
         'the module is loaded by the page');
  assert(app.includes('btn: "term-beadstreebtn", title: "🗂 beads"'),
         'syncSplitPane and toolbar.js find the button through SPLIT_PANES');
  assert(app.includes('if (kind === "beadstree") { globalThis.BeadsTreePane?.mount(body, name); return rec; }'),
         'openSplit hands the body to the module');
  assert(app.includes('$("term-beadstreebtn").addEventListener("click", () => openHeaderPane("term-beadstreebtn", currentName));')
           && app.includes('"term-beadstreebtn": "beadstree"'),
         'pressing the button toggles the pane (through HEADER_PANES, claunch-1ltfz.2)');
  assert(app.includes('if (kind === "beadstree") globalThis.BeadsTreePane?.unmount();'),
         'closing the pane stops its poll');

  // ---- the module, driven by a stub request ------------------------------
  const requests = [];
  const sentOpts = [];
  const polls = [];
  let answer = payload();
  let failNext = null;
  const ctx = vm.createContext({
    document: {createElement: (tag) => new Element(tag)},
    api: async (url, opts) => {
      requests.push(url); sentOpts.push(opts);
      if (failNext) { const e = failNext; failNext = null; throw e; }
      return {ok: true, json: async () => answer};
    },
    setTimeout: (fn, ms) => { polls.push(fn); return 0; },   // inspected; run only where a case says so
    clearTimeout: () => {},
  });
  vm.runInContext(src, ctx, {filename: 'beads-tree-pane.js'});

  const Pane = ctx.BeadsTreePane;
  assert(Pane && typeof Pane.mount === 'function', 'the module exports mount');

  const host = new Element('div');
  Pane.mount(host, 'lead');
  await new Promise(r => setImmediate(r));      // one load resolved
  assert.deepStrictEqual(requests, ['/api/sessions/lead/beads/tree'],
                         'the pane asks the session\'s own tree route');
  // The read on open goes outside the page's read batch; the poll stays in
  // it (claunch-az31y.2).
  assert.strictEqual(sentOpts[0] && sentOpts[0].noBatch, true, 'the read on open goes outside the batch');
  polls.pop()();
  await new Promise(r => setImmediate(r));
  assert.strictEqual(requests.length, 2, 'the poll reads once');
  assert(!(sentOpts[1] && sentOpts[1].noBatch), 'the poll stays in the batch');
  requests.splice(0); sentOpts.splice(0);

  const pane = host.all().find(n => n.className === 'beads-tree-pane');
  assert(pane, 'the pane root is drawn');

  // ---- rows: id, status badge, owner chip, title, indent ----------------
  const rows = host.all().filter(n => n.className.startsWith('beads-tree-row'));
  assert.strictEqual(rows.length, 3, 'one row per node');
  assert.deepStrictEqual(rows.map(r => r.dataset.issue), ['a', 'b', 'b1']);

  const y = (r) => r.text();
  const chipOf = (r) => r.children.find(c => String(c.className).startsWith('beads-tree-owner'));
  assert(rows[0].dataset.owner === 'lead' && / mine/.test(' ' + chipOf(rows[0]).className),
         'the session\'s own issue wears the mine chip');
  assert(rows[1].dataset.owner === 'kid1' && / child/.test(' ' + chipOf(rows[1]).className),
         'a child session\'s issue wears the child chip');
  assert(rows[2].dataset.owner === '' && / none/.test(' ' + chipOf(rows[2]).className),
         'an issue no session here holds wears the none chip');
  assert(chipOf(rows[1]).textContent === 'kid1', 'the child chip names the session that holds it');
  assert(/in_progress/.test(y(rows[0])) && /badge/.test(rows[0].children[0].className),
         'the status badge rides every row');
  assert(/the lead's round/.test(y(rows[0])), 'the title is drawn');
  assert(rows[2].className.includes('beads-tree-d1'),
         'the daemon\'s depth becomes the indentation class, not a re-derived one');
  assert(/→ kid2/.test(y(rows[1])), 'an assignee that differs from the owner is named');

  const links = host.all().filter(n => n.tag === 'a' && n.className === 'beads-tree-id');
  assert.deepStrictEqual(links.map(a => a.href),
                         ['#/beads/a', '#/beads/b', '#/beads/b1'],
                         'every id links to the Beads page');

  // ---- text is text, never markup ---------------------------------------
  answer = payload({nodes: [
    {id: 'a', title: '<img src=x onerror=alert(1)>', status: 'open', priority: 2,
     assignee: 'lead', owner: 'lead', mine: true, depth: 0},
  ]});
  Pane.unmount();
  const host2 = new Element('div');
  Pane.mount(host2, 'lead');
  await new Promise(r => setImmediate(r));
  const img = host2.all().find(n => n.tag === 'img');
  assert.strictEqual(img, undefined, 'a title never becomes an element');
  assert(host2.all().some(n => n.textContent === '<img src=x onerror=alert(1)>'),
         'the markup is drawn as its text');

  // ---- the states -------------------------------------------------------
  answer = payload({available: false, error: "br is not installed", nodes: [], sessions: []});
  Pane.unmount();
  const host3 = new Element('div');
  Pane.mount(host3, 'lead');
  await new Promise(r => setImmediate(r));
  assert(/br is not installed/.test(host3.text()), 'an unavailable board says why');

  answer = payload({nodes: [], edges: [], sessions: [{name: 'lead', parent: null, status: 'idle'}]});
  Pane.unmount();
  const host4 = new Element('div');
  Pane.mount(host4, 'lead');
  await new Promise(r => setImmediate(r));
  assert(/no issues for this session or its children yet/.test(host4.text()),
         'an empty forest says so rather than drawing an empty box');
  assert(!host4.all().some(n => n.className === 'beads-tree-row'), 'and draws no row');

  answer = payload({truncated: true});
  Pane.unmount();
  const host5 = new Element('div');
  Pane.mount(host5, 'lead');
  await new Promise(r => setImmediate(r));
  assert(/the tree was cut/.test(host5.text()), 'a cut forest is said, not implied');

  answer = payload({error: 'no board: this directory is in no registered workspace', nodes: []});
  Pane.unmount();
  const host6 = new Element('div');
  Pane.mount(host6, 'lead');
  await new Promise(r => setImmediate(r));
  assert(/no board/.test(host6.text()) && host6.all().some(n => n.className === 'beads-tree-error'),
         'a board error is drawn as an error');

  failNext = new Error('daemon did not answer');
  Pane.unmount();
  const host7 = new Element('div');
  Pane.mount(host7, 'lead');
  await new Promise(r => setImmediate(r));
  assert(/daemon did not answer/.test(host7.text()), 'a failed request is drawn, not thrown');

  // ---- the poll redraws only when the answer moved ----------------------
  // A poll that brings the same forest must leave the DOM alone: the reader
  // may be dragging a selection through it. The pane keeps a fingerprint of
  // what it last drew and compares the payload against it.
  answer = payload();
  Pane.unmount();
  const host8 = new Element('div');
  Pane.mount(host8, 'lead');
  await new Promise(r => setImmediate(r));
  const drawnOnce = host8.children[0].children.slice();
  assert(drawnOnce.length > 0, 'the first draw put something in the box');
  const view = Pane._view();
  await view.open();
  assert.strictEqual(host8.children[0].children[0], drawnOnce[0],
                     'a poll that brings the same forest leaves the DOM alone');

  // …and a poll that brings a change does redraw.
  answer = payload({nodes: payload().nodes.map(n => n.id === 'a'
    ? Object.assign({}, n, {status: 'closed'}) : n)});
  await view.open();
  assert.notStrictEqual(host8.children[0].children[0], drawnOnce[0],
                        'a poll that brings a change redraws');
  assert(/closed/.test(host8.all().filter(n => n.className.startsWith('beads-tree-row'))[0].text()),
         'and the new state is what is drawn');

  Pane.unmount();
  console.log('ok');
}

main().catch(error => { console.error(error); process.exit(1); });
