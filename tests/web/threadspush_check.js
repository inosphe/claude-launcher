/* The threads pane reads a thread the moment the daemon says it has a new
   message (claunch-b3038).

   The daemon sends {"type":"thread","id","seq"} on the control socket
   (daemon/thread_push.py); app.js hands it to ThreadsPane.push. What has
   to hold:
     push       -- a frame for the thread on screen reads it at once, outside
                   the batch (`noBatch`), and the new message is drawn.
     draw-first -- that message is drawn while the list read beside it is
                   still out: the list answer (the whole list, since its rev
                   moved) does not hold the drawing up.
     coalesce   -- frames for that thread that arrive while the read is out
                   cause exactly one more read once it is answered.
     ignore     -- a frame for another thread, for a seq already held, while
                   the tab is hidden, or after unmount reads nothing.
     poll       -- the poll is unchanged: one timer, its reads in the batch.
*/
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

class Node {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.listeners = {};
    this._text = '';
    this._classes = new Set();
    this.attrs = {};
    this.style = {
      _v: {},
      setProperty(k, v) { this._v[k] = v; },
      removeProperty(k) { delete this._v[k]; },
      getPropertyValue(k) { return this._v[k] || ''; },
    };
    this.classList = {
      add: (c) => { for (const x of String(c).split(/\s+/).filter(Boolean)) this._classes.add(x); },
      remove: (c) => { this._classes.delete(c); },
      contains: (c) => this._classes.has(c),
      toggle: (c, on) => {
        const want = on === undefined ? !this._classes.has(c) : !!on;
        want ? this._classes.add(c) : this._classes.delete(c);
        return want;
      },
    };
  }
  get className() { return [...this._classes].join(' '); }
  set className(v) { this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean)); }
  get lastChild() { return this.children[this.children.length - 1] || null; }
  get firstChild() { return this.children[0] || null; }
  append(...nodes) { for (const n of nodes) { n.parent = this; this.children.push(n); } }
  appendChild(n) { n.parent = this; this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = nodes; for (const n of nodes) n.parent = this; }
  remove() {
    this._removed = true;
    const p = this.parent;
    if (p && p.children) p.children = p.children.filter(c => c !== this);
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
  }
  set href(v) { this.attrs.href = String(v); }
  get href() { return this.attrs.href || ''; }
  getAttribute(k) { return this.attrs[k] === undefined ? null : this.attrs[k]; }
  closest(sel) {
    if (sel === 'a[href]' && this.tagName === 'A' && this.attrs.href) return this;
    return this.parent && this.parent.closest ? this.parent.closest(sel) : null;
  }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  all(pred, out = []) {
    for (const c of this.children) { if (pred(c)) out.push(c); c.all(pred, out); }
    return out;
  }
  byClass(cls) { return this.all(c => c.className.split(' ').includes(cls)); }
  querySelectorAll(sel) { return this.byClass(sel.replace(/^\./, '')); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const host = new Node('div');
const calls = [];          // [url, opts]
const timers = [];
const docListeners = {};
const trow = (id, extra = {}) => ({
  id, session: 's1', title: `title ${id}`, status: 'open', updated_at: '2026-12-03T10:00:00+00:00',
  last_seq: 1, agent_read: 1, user_read: 1, user_unread: 0, agent_unread: 0,
  open_asks: 0, open_ask_seq: null, open_ask_id: null, messages: 1, excerpt: 'x', last: null, ...extra,
});
const msg = (seq, id, body) =>
  ({seq, id: `m-${id}-${seq}`, thread: id, body, author: 'agent', at: '2026-12-03T10:00:00+00:00'});
let rows = [trow('th-a'), trow('th-b')];
const msgs = {'th-a': [msg(1, 'th-a', 'hello')], 'th-b': [msg(1, 'th-b', 'other')]};

// While `stall` is set every read waits for it to resolve: a slow daemon.
let stall = null;
let release = null;
// While `listStall` is set only the list read waits for it.
let listStall = null;
const stallReads = () => { stall = new Promise(r => { release = r; }); };

const doc = {
  hidden: false,
  createElement: t => new Node(t),
  addEventListener: (type, fn) => { (docListeners[type] = docListeners[type] || []).push(fn); },
  removeEventListener: (type, fn) => {
    docListeners[type] = (docListeners[type] || []).filter(f => f !== fn);
  },
};
const ctx = vm.createContext({
  document: doc,
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  URLSearchParams, Date, Math, Number, String, JSON, Object, Array, Set, Map, Promise,
  setInterval: (fn) => { timers.push(fn); return timers.length; },
  clearInterval: () => {},
  setTimeout: (fn) => { if (fn) fn(); return 0; },
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  dispatchEvent: () => true,
  api: async (url, opts = {}) => {
    const u = String(url);
    calls.push([u, opts]);
    if (stall) await stall;
    if (u.startsWith('/api/threads?') && listStall) await listStall;
    if (u.startsWith('/api/threads?')) {
      const body = {session: 's1', threads: rows.map(r => ({...r})), guest_threads: [], asks: [],
                    open: rows.length, agent_seq: 1, hold: null};
      return {ok: true, status: 200, json: async () => body};
    }
    const [route, query] = u.replace('/api/threads/', '').split('?');
    const id = decodeURIComponent(route);
    const after = /(?:^|&)after=(\d+)/.exec(query);
    const all = msgs[id] || [];
    // copies: a pane that keeps an answer must not see a later push to it
    const out = (after ? all.filter(m => m.seq > Number(after[1])) : all).map(m => ({...m}));
    const t = rows.find(r => r.id === id) || trow(id);
    return {ok: true, status: 200,
            json: async () => ({thread: {...t, links: [], guests: []}, messages: out, has_older: false})};
  },
});
ctx.globalThis = ctx;
ctx.mdInto = (el, text) => { el.append(Object.assign(new Node('span'), {_text: String(text || '')})); };
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8'), ctx);
const pane = ctx.ThreadsPane;
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 8; i++) await tick(); };
const urls = () => calls.map(c => c[0]);
const unbatched = () => calls.filter(c => c[1] && c[1].noBatch).map(c => c[0]);
const bodies = () => host.byClass('th-msg').map(el => el.textContent.match(/(hello|while away|other)$/)?.[1] || el.textContent);
const fireVisible = () => { for (const fn of docListeners.visibilitychange || []) fn(); };

(async () => {
  pane.mount(host, 's1', {api: ctx.api});
  await settle();
  assert.deepStrictEqual(bodies(), ['hello'], 'th-a is on screen');
  assert.strictEqual(timers.length, 1, 'one poll timer');

  // --- push: a reply is stored; the frame reads th-a now, outside the batch.
  msgs['th-a'].push(msg(2, 'th-a', 'while away'));
  rows = rows.map(r => r.id === 'th-a' ? {...r, last_seq: 2} : r);
  calls.length = 0;
  pane.push({id: 'th-a', seq: 2});
  await settle();
  assert.ok(urls().includes('/api/threads/th-a?after=1&mark_read=1'), `the thread is read (got ${urls()})`);
  assert.deepStrictEqual(unbatched(), urls(), `every read of a push skips the batch (got ${JSON.stringify(calls)})`);
  assert.deepStrictEqual(bodies(), ['hello', 'while away'], 'the new message is drawn');

  // --- draw-first: the list read is slow; the pushed message is drawn anyway.
  let listGo;
  listStall = new Promise(r => { listGo = r; });
  msgs['th-a'].push(msg(3, 'th-a', 'list is slow'));
  rows = rows.map(r => r.id === 'th-a' ? {...r, last_seq: 3} : r);
  calls.length = 0;
  pane.push({id: 'th-a', seq: 3});
  await settle();
  assert.ok(urls().some(u => u.startsWith('/api/threads?')), `the list is read beside it (got ${urls()})`);
  assert.strictEqual(urls().filter(u => u.startsWith('/api/threads/th-a?')).length, 1,
                     `one read of the thread, shared with load (got ${urls()})`);
  assert.ok(host.textContent.includes('list is slow'),
            'the new message is on screen before the list answers');
  listStall = null;
  listGo();
  await settle();
  assert.strictEqual(host.textContent.split('list is slow').length - 1, 1, 'drawn once after the list answers');

  // --- ignore: a seq already held, another thread, a hidden tab.
  calls.length = 0;
  pane.push({id: 'th-a', seq: 3});
  pane.push({id: 'th-b', seq: 9});
  doc.hidden = true;
  pane.push({id: 'th-a', seq: 4});
  doc.hidden = false;
  await settle();
  assert.deepStrictEqual(urls(), [], `nothing is read (got ${urls()})`);

  // --- coalesce: three frames while the first read is out -> one more read.
  stallReads();
  calls.length = 0;
  pane.push({id: 'th-a', seq: 4});
  await settle();
  const first = calls.length;
  assert.ok(first >= 1, 'the first frame reads');
  pane.push({id: 'th-a', seq: 5});
  pane.push({id: 'th-a', seq: 6});
  pane.push({id: 'th-a', seq: 7});
  await settle();
  assert.strictEqual(calls.length, first, 'nothing more goes out while the read is out');
  const gate = release;
  stallReads();
  gate();
  await settle();
  assert.strictEqual(calls.length, first * 2, `exactly one more read after it (got ${urls()})`);
  const gate2 = release;
  stall = null;
  gate2();
  await settle();
  assert.strictEqual(calls.length, first * 2, 'and no third');
  assert.deepStrictEqual(unbatched(), urls(), 'all outside the batch');

  // --- poll: unchanged, in the batch.
  calls.length = 0;
  timers[timers.length - 1]();
  await settle();
  assert.ok(calls.length >= 1, 'the poll reads');
  assert.deepStrictEqual(unbatched(), [], 'a poll stays in the batch');

  // --- unmount: the frame no longer reaches the pane.
  pane.unmount();
  calls.length = 0;
  pane.push({id: 'th-a', seq: 99});
  await settle();
  assert.deepStrictEqual(urls(), [], 'an unmounted pane reads nothing');

  process.stdout.write('ok\n');
})().catch((e) => {
  console.error(e && e.stack || String(e));
  process.exit(1);
});
