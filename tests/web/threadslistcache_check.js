/* The threads pane's list poll and its change cursor (claunch-8aw16.9).

   The pane holds the list it last read and sends its `rev` back as `since`.
   What has to hold:
     cursor    -- the first read asks for the whole list (no `since`); every
                  poll after it carries the cursor of the copy on screen.
     unchanged -- an answer of `{rev, unchanged: true}` leaves the list on
                  screen alone: the same rows stay, nothing is re-read.
     changed   -- a full answer replaces the copy whole, so a thread the
                  daemon no longer lists (closed or deleted) leaves the pane
                  and a new one appears, with no row merge in between.
     old daemon-- a full answer without `rev` drops the cursor, so the next
                  poll is a plain read again.
     no copy   -- a short answer to a read that carried no cursor describes
                  nothing the pane holds; it reads the list again, in full.
     304       -- the daemon saying "your copy is current": rows and cursor
                  stay, no error banner, the next poll carries on.
   The daemon side is untouched here; tests/test_threads_api.py measures the
   cursor itself.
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
const calls = [];
const timers = [];
const trow = (id, session, extra = {}) => ({
  id, session, title: `title ${id}`, status: 'open', updated_at: '2026-11-26T10:00:00+00:00',
  last_seq: 1, agent_read: 1, user_read: 1, user_unread: 0, agent_unread: 0,
  open_asks: 0, open_ask_seq: null, open_ask_id: null, messages: 1, excerpt: 'x', last: null, ...extra,
});
const msg = (seq, id, thread, body) =>
  ({seq, id, thread, body, author: 'agent', at: '2026-11-26T10:00:00+00:00'});

// The daemon's answer, as this harness serves it: `rev` moves when the rows
// do, and a cursor equal to it is answered with the short form.
let rev = 'r1';
let rows = [trow('th-a', 's1')];
let sendRev = true;
// How many cursor-less reads to answer with the short form -- what a proxy or
// a stub in front of the daemon can do to a caller that holds no copy.
let shortBeforeFull = 0;
// One poll answered 304 (a revalidation the daemon or a proxy serves from the
// caller's own copy): no body, and not an error.
let answer304 = false;

const ctx = vm.createContext({
  document: { hidden: false, addEventListener: () => {}, createElement: t => new Node(t) },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  URLSearchParams, Date, Math, Number, String, JSON, Object, Array, Set, Map, Promise,
  setInterval: (fn) => { timers.push(fn); return timers.length; },
  clearInterval: () => {},
  setTimeout: (fn) => { if (fn) fn(); return 0; },
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  dispatchEvent: () => true,
  api: async (url) => {
    const u = String(url);
    calls.push(u);
    if (u.startsWith('/api/threads?')) {
      const since = /[?&]since=([^&]*)/.exec(u);
      const cursor = since ? decodeURIComponent(since[1]) : '';
      if (answer304) {
        answer304 = false;
        // `ok` is false for a 304 (fetch: not 2xx) and there is no body at
        // all -- json() throws here so a pane that parses it is caught.
        return {ok: false, status: 304, json: async () => { throw Error('a 304 has no body'); }};
      }
      if (!cursor && shortBeforeFull > 0) {
        shortBeforeFull--;
        return {ok: true, status: 200, json: async () => ({session: 's1', rev, unchanged: true})};
      }
      if (sendRev && cursor && cursor === rev) {
        return {ok: true, status: 200, json: async () => ({session: 's1', rev, unchanged: true})};
      }
      const doc = {
        session: 's1', threads: rows.map(r => ({...r})), guest_threads: [], asks: [],
        open: rows.filter(r => r.status !== 'closed').length, agent_seq: 1, hold: null,
      };
      if (sendRev) doc.rev = rev;
      return {ok: true, status: 200, json: async () => doc};
    }
    const id = decodeURIComponent(u.replace('/api/threads/', '').split('?')[0]);
    const t = rows.find(r => r.id === id) || trow(id, 's1');
    return {
      ok: true, status: 200,
      json: async () => ({thread: {...t, links: [], guests: []},
                          messages: [msg(1, 'm-' + id + '-1', id, 'hello')], has_older: false}),
    };
  },
});
ctx.globalThis = ctx;
/* The page's markdown renderer, reduced to what this harness needs. */
ctx.mdInto = (el, text) => { el.append(Object.assign(new Node('span'), {_text: String(text || '')})); };
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8'), ctx);
const pane = ctx.ThreadsPane;
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 8; i++) await tick(); };
const listCalls = () => calls.filter(c => c.startsWith('/api/threads?'));
const titles = () => host.byClass('.th-item-title'.slice(1)).map(el => el.textContent);

(async () => {
  // --- a short answer with no copy in hand: the daemon answers `unchanged`
  // to a read that carried no cursor (a proxy, or a daemon behind one, can do
  // this). The pane holds nothing for that answer to describe, so it must not
  // read it as an empty list -- it reads once more, in full, and draws it.
  shortBeforeFull = 1;
  pane.mount(host, 's1', {api: ctx.api});
  await settle();
  assert.ok(host.querySelector('.th-pane'), 'the pane drew');
  assert.deepStrictEqual(titles(), ['title th-a'],
                         'a short answer with no copy behind it does not empty the pane');
  assert.strictEqual(listCalls().length, 2,
                     `the pane read again after it (got ${listCalls().length} list calls)`);
  assert.ok(!/since=/.test(listCalls()[0]) && !/since=/.test(listCalls()[1]),
            'neither read carried a cursor: there was no copy to name one from');
  assert.strictEqual(rev, 'r1');

  // --- unchanged: the same cursor comes back with no rows, and the copy on
  // screen is left exactly as it was.
  timers[0]();
  await settle();
  const second = listCalls()[listCalls().length - 1];
  assert.ok(/since=r1/.test(second), `the poll carries the cursor it holds (got ${second})`);
  assert.deepStrictEqual(titles(), ['title th-a'], 'an unchanged answer keeps the drawn list');

  // --- changed: the daemon's rows moved (one gone, one new), so the pane
  // takes the whole new list -- nothing is merged row by row.
  rev = 'r2';
  rows = [trow('th-b', 's1')];
  timers[0]();
  await settle();
  assert.ok(/since=r1/.test(listCalls()[listCalls().length - 1]), 'the poll sent the cursor it held');
  assert.deepStrictEqual(titles(), ['title th-b'],
                         'a changed answer replaces the list: the gone thread leaves and the new one is drawn');

  // --- a 304 reached the pane: that says the copy it holds is current, so it
  // keeps the rows and the cursor and shows no error banner; the next poll goes
  // on as usual (claunch-8aw16.9 review, s7443-7).
  answer304 = true;
  timers[0]();
  await settle();
  assert.deepStrictEqual(titles(), ['title th-b'], 'a 304 keeps the rows on screen');
  assert.ok(!/HTTP 304/.test(host.textContent), 'a 304 is not drawn as an error');
  timers[0]();
  await settle();
  assert.ok(/since=r2/.test(listCalls()[listCalls().length - 1]),
            'the poll after a 304 still carries the cursor it kept');
  assert.deepStrictEqual(titles(), ['title th-b'], 'and the next answer is taken as usual');

  // --- an older daemon: a full answer without `rev` drops the cursor, so the
  // next poll is a plain read again.
  sendRev = false;
  timers[0]();
  await settle();
  timers[0]();
  await settle();
  assert.ok(!/since=/.test(listCalls()[listCalls().length - 1]),
            'with no cursor in hand the poll asks for the whole list');

  pane.unmount();
  process.stdout.write('ok\n');
})().catch((e) => {
  console.error(e && e.stack || String(e));
  process.exit(1);
});
