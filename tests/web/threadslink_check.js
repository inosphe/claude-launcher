/* References inside the session's threads pane (claunch-8aw16.7): a `th-…` or
   `m-…` link drawn in a message body no longer sends the reader off to the
   all-threads page.

   What has to hold:
     same      -- a thread of the session the pane is on opens IN the pane: the
                  conversation switches to it and the page's address is left
                  alone; an `m-…` reference, with its thread, scrolls to that
                  message after its page of the conversation is read.
     other     -- another session's thread opens in a window over the pane,
                  carrying the thread's title and owning session, and its 확대
                  button is the all-threads page for that thread with the
                  project in the address (`?project=…`; the message rides the
                  path when the reference named one).
     closed    -- a closed thread of this session is not in the list; the read
                  that says it is ours puts it in the pane instead of a window.
     other link-- a link the pane does not own (plain http) keeps its own
                  navigation: the handler stands aside.
   The daemon side is untouched -- /api/threads answers the thread with its
   `session` and the pane only reads it.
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
    // A real element mirrors data-* attributes onto dataset; the pane reads
    // message ids back from there.
    if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
  }
  // `a.href = …` is how the pane writes an address; a real anchor keeps it as
  // the attribute, which is where getAttribute reads it back.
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
  querySelectorAll(sel) {
    const cls = sel.replace(/^\./, '');
    return this.byClass(cls);
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const host = new Node('div');
const calls = [];
const sessions = [];
let listDoc = null;
const reads = new Map();          // thread id -> {thread, messages}
const sessionsDoc = [{ name: 's1', project: 'claunch' }, { name: 's2', project: 'gdc' }];

const ctx = vm.createContext({
  document: { hidden: false, addEventListener: () => {}, createElement: t => new Node(t) },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  URLSearchParams, Date, Math, Number, String, JSON, Object, Array, Set, Map, Promise,
  setInterval: () => 0, clearInterval: () => {}, setTimeout: (fn) => { if (fn) fn(); return 0; },
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  dispatchEvent: () => true,
  api: async (url) => {
    calls.push(String(url));
    let doc = {};
    if (String(url).startsWith('/api/threads?')) doc = listDoc;
    else if (String(url).startsWith('/api/sessions')) doc = sessionsDoc;
    else {
      const id = decodeURIComponent(String(url).replace('/api/threads/', '').split('?')[0]);
      doc = reads.get(id) || { error: `no thread ${id}` };
    }
    return { ok: !doc.error, status: doc.error ? 404 : 200, json: async () => doc };
  },
});
ctx.globalThis = ctx;
/* The page's markdown renderer, reduced to what this harness needs: a body of
   the form "LINK:<href>" draws one anchor, anything else is text. */
ctx.mdInto = (el, text) => {
  const s = String(text || '');
  const m = /^LINK:(.*)$/.exec(s);
  if (m) {
    const a = new Node('a');
    a.setAttribute('href', m[1]);
    a.textContent = m[1];
    a.parent = el;
    el.append(a);
  } else {
    el.append(Object.assign(new Node('span'), { _text: s }));
  }
};
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8'), ctx);
const pane = ctx.ThreadsPane;
const tick = () => new Promise(r => setImmediate(r));

const msg = (seq, id, thread, body, author = 'agent') =>
  ({ seq, id, thread, body, author, at: '2026-11-26T10:00:00+00:00' });
const trow = (id, session, extra = {}) => ({
  id, session, title: `title ${id}`, status: 'open', updated_at: '2026-11-26T10:00:00+00:00',
  last_seq: 2, agent_read: 2, user_read: 2, user_unread: 0, agent_unread: 0,
  open_asks: 0, open_ask_seq: null, open_ask_id: null, messages: 2, excerpt: 'x', last: null, ...extra,
});

(async () => {
  // s1's pane: two threads, the first open.
  const a = trow('th-a', 's1');
  const b = trow('th-b', 's1');
  listDoc = { threads: [a, b], open: 2, guest_threads: [], asks: [] };
  reads.set('th-a', {
    thread: { ...a, links: [], guests: [] },
    messages: [msg(1, 'm-aaaa1111', 'th-a', 'LINK:#/threads/tree/th-b'),
               msg(2, 'm-aaaa2222', 'th-a', 'plain text')],
    older: false,
  });
  reads.set('th-b', {
    thread: { ...b, links: [], guests: [] },
    messages: [msg(1, 'm-bbbb1111', 'th-b', 'in b')],
    older: true,
  });
  const x = trow('th-x', 's2');
  reads.set('th-x', {
    thread: { ...x, links: [], guests: [] },
    messages: [msg(1, 'm-xxxx1111', 'th-x', 'hello from s2')],
    older: false,
  });

  pane.mount(host, 's1', { api: ctx.api });
  await tick(); await tick(); await tick();
  assert.ok(host.querySelector('.th-pane'), 'the pane drew');

  /* --- other: a reference to s2's thread floats over the pane and its 확대
     button is the all-threads page with the project. */
  const bodyA = host.byClass('th-msg-body').find(el => el.byClass('th-msg-body').length === 0
    && el.querySelectorAll('a').length);
  const linkTo = (href) => {
    const a2 = new Node('a');
    a2.setAttribute('href', href);
    return a2;
  };
  const fire = (el, target) => {
    const ev = { target, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
    for (const fn of el.listeners.click || []) fn(ev);
    return ev;
  };
  // The conversation on screen is th-a (the first open one): its body holds
  // the th-b link. Following it stays inside the pane.
  const mainBody = host.byClass('th-msg-body')[0];
  const evSame = fire(mainBody, linkTo('#/threads/tree/th-b'));
  for (let i = 0; i < 10; i++) await tick();
  assert.strictEqual(evSame.defaultPrevented, true, 'a th- reference is taken by the pane');
  assert.ok(calls.some(c => c.startsWith('/api/threads/th-b')), 'the pane read the thread it was pointed at');
  assert.ok(!host.querySelector('.th-float'), 'a thread of this session does not float');
  assert.ok(host.byClass('th-msg').some(r => r.dataset.mid === 'm-bbbb1111'),
            'the conversation on screen is th-b now');

  // --- an m- reference inside this session jumps to the message.
  const bodyB = host.byClass('th-msg-body')[0];
  const evMsg = fire(bodyB, linkTo('#/threads/tree/th-a/m-aaaa2222'));
  await tick(); await tick(); await tick();
  assert.strictEqual(evMsg.defaultPrevented, true, 'an m- reference is taken by the pane');
  const jumped = host.byClass('th-msg').find(r => r.dataset.mid === 'm-aaaa2222');
  assert.ok(jumped, 'the thread holding the message is on screen');

  // --- other session: the window, its title, and the expand address.
  const evOther = fire(host.byClass('th-msg-body')[0], linkTo('#/threads/tree/th-x'));
  await tick(); await tick(); await tick(); await tick();
  assert.strictEqual(evOther.defaultPrevented, true, 'another session\'s reference is taken by the pane too');
  const win = host.querySelector('.th-float');
  assert.ok(win, 'another session\'s thread opens in a window over the pane');
  assert.ok(win.byClass('th-float-title')[0].textContent.includes('th-x'), 'the window names the thread');
  assert.strictEqual(win.byClass('th-float-session')[0].textContent, 's2', 'and the session that owns it');
  const grow = win.byClass('th-float-expand')[0];
  assert.strictEqual(grow.getAttribute('href'), '#/threads/tree/th-x?project=gdc',
                     'the expand button is the all-threads page, with the thread\'s project');

  // The message rides the path when the reference named one.
  fire(host.byClass('th-msg-body')[0], linkTo('#/threads/tree/th-x/m-xxxx1111'));
  await tick(); await tick(); await tick(); await tick();
  const grow2 = host.querySelector('.th-float').byClass('th-float-expand')[0];
  assert.strictEqual(grow2.getAttribute('href'), '#/threads/tree/th-x/m-xxxx1111?project=gdc',
                     'a message reference keeps the message in the expand address');

  // 닫기 takes the window down.
  host.querySelector('.th-float').byClass('th-float-close')[0]
    .listeners.click.forEach(fn => fn());
  await tick();
  assert.ok(!host.querySelector('.th-float'), '닫기 closes the window');

  // --- closed: not in the list, but the read says it is this session's.
  const closed = trow('th-c', 's1', { status: 'closed' });
  listDoc = { threads: [a, b], open: 2, guest_threads: [], asks: [] };
  reads.set('th-c', { thread: { ...closed, links: [], guests: [] },
                      messages: [msg(1, 'm-cccc1111', 'th-c', 'closed one')], older: false });
  const evClosed = fire(host.byClass('th-msg-body')[0], linkTo('#/threads/tree/th-c'));
  await tick(); await tick(); await tick(); await tick();
  assert.strictEqual(evClosed.defaultPrevented, true, 'the closed thread\'s reference is the pane\'s');
  assert.deepStrictEqual(calls.filter(c => c.includes('/api/threads/th-c')).length > 0, true,
                         'its read happened');
  assert.ok(!host.querySelector('.th-float'),
            'no window is left over a thread that turned out to be ours');

  // --- another link is not the pane's: the handler stands aside.
  const evHttp = fire(host.byClass('th-msg-body')[0], linkTo('https://example.com/x'));
  assert.strictEqual(evHttp.defaultPrevented, false, 'a plain link keeps its own navigation');

  pane.unmount();
  process.stdout.write('ok\n');
})().catch((e) => {
  console.error(e && e.stack || String(e));
  process.exit(1);
});
