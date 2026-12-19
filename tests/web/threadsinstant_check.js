/* The threads pane brings itself up to date the moment it comes into view
   (claunch-az31y).

   The page gathers a tick's reads into one batch (app.js batchQueue) and the
   daemon answers a batch whole, path after path (daemon/api.py
   _control_read), so a read that joins the batch of a session page being
   entered waits for every other read of that page. What has to hold:
     mount      -- the first read of a pane coming into view goes out on its
                   own (`noBatch`): the list, and the thread beside it.
     held       -- a pane mounted on a session shown before already holds its
                   last list and thread (claunch-m793w); the read past the
                   last message held goes out with the list at mount, not
                   after the list answers, and is not sent a second time.
     poll       -- the polls after it stay in the batch: they are what the
                   page's connection budget (app.js HTTP_BUDGET) is spent on.
     visible    -- the browser tab shown again reads at once, outside the
                   batch; a hidden tab reads nothing; an unmounted pane does
                   not answer the event.
     select     -- a thread the person opens is read outside the batch too.
     slow       -- while the daemon is slow to answer, the pane does not
                   wait for it to draw (th-2319e5): a pane mounted on a
                   session with nothing kept stands with both halves and
                   their loading lines before the list answers, and a row
                   clicked whose conversation is not kept is marked at once
                   with the right half saying it is being read -- the list
                   does not take the whole width (`th-solo`) meanwhile.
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
  // --- mount: nothing held, so the list and the thread's last page go out
  // together, and both skip the batch.
  pane.mount(host, 's1', {api: ctx.api});
  assert.ok(urls().includes('/api/threads?session=s1'), `the list is read at mount (got ${urls()})`);
  await settle();
  assert.ok(host.querySelector('.th-pane'), 'the pane drew');
  assert.ok(calls.length >= 2, `the list and a thread were read (got ${urls()})`);
  assert.deepStrictEqual(unbatched(), urls(),
    `every read of the mount skips the batch (sent: ${JSON.stringify(calls)})`);
  const shown = urls().find(u => u.startsWith('/api/threads/'));
  assert.ok(/before=0/.test(shown), `a thread with nothing held is read from its end (got ${shown})`);

  // --- poll: the timer's reads join the batch.
  calls.length = 0;
  timers[timers.length - 1]();
  await settle();
  assert.ok(calls.length >= 1, 'the poll read the list');
  assert.deepStrictEqual(unbatched(), [], `a poll stays in the batch (got ${JSON.stringify(calls)})`);

  // --- visible: hidden first -- the event reads nothing while the tab is
  // hidden; shown again, it reads at once and outside the batch.
  calls.length = 0;
  doc.hidden = true;
  fireVisible();
  await settle();
  assert.deepStrictEqual(urls(), [], 'a hidden tab reads nothing');
  doc.hidden = false;
  fireVisible();
  assert.ok(urls().includes('/api/threads?session=s1'), 'the tab shown again reads the list at once');
  await settle();
  assert.deepStrictEqual(unbatched(), urls(), 'and outside the batch');

  // --- unmount: the event no longer reaches the pane.
  pane.unmount();
  calls.length = 0;
  fireVisible();
  await settle();
  assert.deepStrictEqual(urls(), [], 'an unmounted pane does not answer the event');
  assert.strictEqual((docListeners.visibilitychange || []).length, 0, 'and its listener is gone');

  // --- held: a reply came while the pane was away. Remounting draws the kept
  // thread first and, at mount, sends the read past the kept message beside
  // the list -- one round trip for what is new. It is not sent again after
  // the list answers.
  msgs['th-a'].push(msg(2, 'th-a', 'while away'));
  rows = rows.map(r => r.id === 'th-a' ? {...r, last_seq: 2} : r);
  calls.length = 0;
  pane.mount(host, 's1', {api: ctx.api});
  assert.deepStrictEqual(bodies(), ['hello'], 'the kept conversation is drawn before any answer');
  assert.deepStrictEqual(urls().slice().sort(),
    ['/api/threads/th-a?after=1&mark_read=1', '/api/threads?session=s1'].sort(),
    `the list and the read past the kept message leave together at mount (got ${urls()})`);
  assert.deepStrictEqual(unbatched(), urls(), 'both outside the batch');
  await settle();
  assert.strictEqual(urls().filter(u => u.startsWith('/api/threads/th-a?')).length, 1,
    `the read beside the list stands for the one after it (got ${urls()})`);
  assert.deepStrictEqual(bodies(), ['hello', 'while away'], 'the new reply is appended once');

  // --- held, nothing new: the early read comes back empty and nothing is
  // drawn twice.
  pane.unmount();
  calls.length = 0;
  pane.mount(host, 's1', {api: ctx.api});
  await settle();
  assert.deepStrictEqual(bodies(), ['hello', 'while away'], 'nothing is drawn twice');

  // --- select: a thread the person opens (a QA link) is read outside the batch.
  calls.length = 0;
  pane.select('th-b');
  await settle();
  assert.ok(urls().some(u => u.startsWith('/api/threads/th-b?')), `the opened thread is read (got ${urls()})`);
  assert.deepStrictEqual(unbatched(), urls(), 'outside the batch');
  assert.deepStrictEqual(bodies(), ['other'], 'and drawn');

  // --- slow, click: a row whose conversation is not kept is marked and
  // the right half held at once, before its read answers.
  rows = [...rows, trow('th-c')];
  msgs['th-c'] = [msg(1, 'th-c', 'third')];
  pane.unmount();
  pane.mount(host, 's1', {api: ctx.api});
  await settle();
  const rowOf = (id) => host.all(c => c.tagName === 'LI' && c.title && c.title.startsWith(id + ' '))[0];
  assert.ok(rowOf('th-c'), 'the new row is listed');
  stallReads();
  rowOf('th-c').listeners.click[0]();
  const root = () => host.querySelector('.th-pane');
  assert.ok(rowOf('th-c').classList.contains('on'), 'the clicked row is marked before any answer');
  assert.ok(!root().classList.contains('th-solo'), 'both halves stay while the conversation is read');
  assert.ok(host.querySelector('.th-convo-loading'), 'the right half says it is being read');
  assert.deepStrictEqual(bodies(), [], 'the conversation left behind is not shown under the new row');
  release(); stall = null;
  await settle();
  assert.ok(!host.querySelector('.th-convo-loading'), 'the loading line goes when the read answers');
  assert.ok(host.byClass('th-msg').some(el => /third$/.test(el.textContent)), 'and the conversation is drawn');

  // --- slow, first open: a session with nothing kept stands with both
  // halves before the list answers.
  pane.unmount();
  stallReads();
  pane.mount(host, 's2', {api: ctx.api});
  assert.ok(root(), 'the pane is laid out before any answer');
  assert.ok(!root().classList.contains('th-solo'), 'with both halves');
  assert.ok(host.querySelector('.th-list-loading'), 'the list half says it is being read');
  assert.ok(host.querySelector('.th-convo-loading'), 'and so does the conversation half');
  // claunch-dxodu: the loading halves are skeletons of what is coming, not a
  // bare line of text; the count is unknown, not zero.
  assert.ok(host.querySelector('.th-list-loading').byClass('th-skel-row').length >= 3,
            'the list half draws skeleton rows');
  assert.ok(host.querySelector('.th-convo-loading').byClass('th-skel-bubble').length >= 2,
            'the conversation half draws skeleton bubbles');
  assert.ok(host.querySelector('.th-convo-loading').byClass('th-skel-compose'),
            'and a skeleton composer');
  assert.deepStrictEqual(host.querySelectorAll('.th-side-tab').map(t => t.textContent), ['쓰레드 …'],
                         'while the list is read the tab count is unknown, not 0');
  assert.strictEqual(host.querySelector('.th-meta').byClass('th-skel').length, 1,
                     'the head meta is a skeleton bar rather than a loading line');
  release(); stall = null;
  await settle();
  assert.ok(!host.querySelector('.th-list-loading'), 'the list replaces its loading line');
  assert.strictEqual(host.querySelectorAll('.th-side-tab')[0].textContent, `쓰레드 ${rows.length}`,
                     'the tab shows the count once the list is known');
  assert.ok(host.byClass('th-msg').length >= 1, 'and the first thread is drawn');

  // --- slow, remount with the list kept and the thread not: both halves.
  pane.unmount();
  stallReads();
  // th-d is new since the kept list: nothing of it is held
  rows = [...rows, trow('th-d')];
  msgs['th-d'] = [msg(1, 'th-d', 'fourth')];
  pane.focus('s2', 'th-d');
  pane.mount(host, 's2', {api: ctx.api});
  assert.ok(!root().classList.contains('th-solo'), 'a kept list beside an unkept thread keeps both halves');
  assert.ok(host.querySelector('.th-convo-loading'), 'the thread\'s half says it is being read');
  assert.ok(!host.querySelector('.th-list-loading'), 'the kept list is drawn');
  release(); stall = null;
  await settle();
  assert.ok(host.byClass('th-msg').some(el => /fourth$/.test(el.textContent)), 'and the thread is drawn once read');

  pane.unmount();
  process.stdout.write('ok\n');
})().catch((e) => {
  console.error(e && e.stack || String(e));
  process.exit(1);
});
