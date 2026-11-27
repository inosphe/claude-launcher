/* The person's favorite mark on the All-threads page (claunch-8aw16.12).

   What has to hold:
     star     -- every list row carries a ☆ (role=button, inside the row
                 button as a span) that is ★ when the index answer says
                 `favorite`; pressing it posts /favorite (or /unfavorite) to
                 this daemon, does not open the thread (the row's own click
                 is not fired), and the list is read again after the answer.
     filter   -- 「★ 즐겨찾기만」 redraws the list with only the marked
                 threads, across sessions, and asks the daemon for nothing;
                 a closed favorite stays in it (user decision d-closed); with
                 nothing marked the page says so.
     both     -- with 「안 읽은 것만」 on as well, a row has to pass both.
   The store's side (who may mark, the stamp, deletion) is
   tests/test_threads_favorite.py.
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
    this.value = '';
    this.disabled = false;
    this._classes = new Set();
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
  append(...nodes) { this.children.push(...nodes); }
  appendChild(n) { this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  setAttribute(k, v) { (this.attrs ||= {})[k] = String(v); }
  getAttribute(k) { return (this.attrs || {})[k] === undefined ? null : this.attrs[k]; }
  click() { this.listeners.click && this.listeners.click(); }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  all(pred, out = []) {
    for (const c of this.children) { if (pred(c)) out.push(c); c.all(pred, out); }
    return out;
  }
  byClass(cls) { return this.all(c => c.className.split(' ').includes(cls)); }
}
class Option extends Node {
  constructor(text, value) { super('option'); this._text = text; this.value = value; }
}

const view = new Node('div');
const calls = [];
const docListeners = {};
let reply = null;
const local = new Map();
const ctx = vm.createContext({
  document: {
    hidden: false,
    addEventListener: (type, fn) => { (docListeners[type] = docListeners[type] || []).push(fn); },
    createElement: tag => new Node(tag),
    getElementById: id => id === 'threads-view' ? view : null,
  },
  localStorage: {
    getItem: k => (local.has(k) ? local.get(k) : null),
    setItem: (k, v) => local.set(k, String(v)),
    removeItem: k => local.delete(k),
  },
  Option, URLSearchParams, Date, Math, Number, String, JSON, Object, Array,
  api: async (url, opts = {}) => { calls.push({ url, method: opts.method || 'GET' }); return { ok: true, status: 200, json: async () => reply(url, opts) }; },
});
ctx.globalThis = ctx;
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-history.js'), 'utf8'), ctx);
const pane = ctx.ThreadsPane;
const page = ctx.ThreadsHistoryPage;
const tick = () => new Promise(r => setImmediate(r));


const row = (id, session, { status = 'open', favorite = false, userUnread = 0, newPosts = 0 } = {}) => ({
  id, session, title: `title ${id}`, status, updated_at: '2026-11-26T10:00:00+00:00',
  last_seq: 2, agent_read: 2, user_read: 2, user_unread: userUnread, favorite,
  // A closed thread with nothing said since the close is folded out of the
  // list (claunch-8aw16.16); this file's subject is the mark, so its closed
  // row carries a new post and stays drawn. The fold itself is pinned in
  // threads-pane/threads-history checks.
  closed_seq: status === 'closed' && !newPosts ? 2 : 0, new_posts: newPosts,
  agent_unread: 0, open_asks: 0, open_ask_seq: null, open_ask_id: null,
  messages: 2, excerpt: 'last line', last: null,
});
const index = (threads, stamp) => ({
  threads, total: threads.length, truncated: false, stamp,
  sessions: [...new Set(threads.map(t => t.session))].map(session => ({
    session, threads: threads.filter(t => t.session === session).length, open: 1,
    updated_at: '2026-11-26T10:00:00+00:00',
  })),
  all_sessions: [...new Set(threads.map(t => t.session))].map(session => ({ session, threads: 1 })),
});

(async () => {
  const threads = [
    row('th-a', 's1', { favorite: true, userUnread: 1 }),
    row('th-b', 's2'),
    row('th-c', 's3', { status: 'closed', favorite: true, newPosts: 1 }),
    row('th-d', 's1', { userUnread: 2 }),
  ];
  let stamp = 1;
  reply = (url, opts) => {
    const u = String(url);
    if (u.startsWith('/api/threads/index')) return index(threads.map(t => ({ ...t })), `s${stamp}`);
    const m = /^\/api\/threads\/([^/?]+)\/(un)?favorite$/.exec(u);
    if (m) {
      const t = threads.find(x => x.id === m[1]);
      t.favorite = !m[2];
      stamp += 1;
      return { thread: { ...t } };
    }
    const id = (/^\/api\/threads\/([^/?]+)/.exec(u) || [])[1];
    const t = threads.find(x => x.id === id) || threads[0];
    return { thread: { ...t, messages: [], omitted: 0, more: 0 }, messages: [] };
  };
  page.open('tree', 'th-b');
  await tick(); await tick(); await tick();

  // --- star: the answer's mark is drawn on every row.
  const stars = () => Object.fromEntries(view.byClass('thh-trow').map(r =>
    [r.dataset.thread, r.byClass('thh-fav')[0]]));
  let s = stars();
  assert.deepStrictEqual(Object.keys(s).sort(), ['th-a', 'th-b', 'th-c', 'th-d'], 'every row is drawn');
  assert.strictEqual(s['th-a'].textContent, '★', 'a marked thread shows ★');
  assert.strictEqual(s['th-b'].textContent, '☆', 'an unmarked one shows ☆');
  assert.strictEqual(s['th-a'].getAttribute('role'), 'button', 'the star is a span with the button role');
  assert.strictEqual(s['th-a'].tagName, 'SPAN', 'not a button inside the row button');

  // pressing the star marks over the route and does not open the thread
  const from = calls.length;
  let opened = false;
  const bRow = view.byClass('thh-trow').find(r => r.dataset.thread === 'th-b');
  const rowClick = bRow.listeners.click;
  bRow.listeners.click = () => { opened = true; rowClick && rowClick(); };
  s['th-b'].listeners.click({ stopPropagation() {}, preventDefault() {} });
  await tick(); await tick(); await tick();
  const sent = calls.slice(from);
  assert.ok(sent.some(c => c.url === '/api/threads/th-b/favorite' && c.method === 'POST'),
            'the star posts /favorite');
  assert.ok(sent.some(c => String(c.url).startsWith('/api/threads/index')), 'and the list is read again');
  assert.ok(!opened, 'the star press does not open the thread');
  s = stars();
  assert.strictEqual(s['th-b'].textContent, '★', 'the row shows the mark the answer carried');

  // --- filter: only the marked threads, across sessions, closed included.
  const asked = calls.length;
  const only = view.byClass('thh-favonly')[0];
  assert.ok(only, 'the list offers 「★ 즐겨찾기만」');
  only.click();
  await tick();
  assert.strictEqual(calls.length, asked, 'the filter redraws; it asks the daemon for nothing');
  let shown = view.byClass('thh-trow').map(r => r.dataset.thread).sort();
  assert.deepStrictEqual(shown, ['th-a', 'th-b', 'th-c'], 'only the favorites, from three sessions');
  const closed = view.byClass('thh-trow').find(r => r.dataset.thread === 'th-c');
  assert.ok(closed.byClass('thh-closed').length, 'the closed favorite stays, marked closed');
  assert.ok(view.textContent.includes('즐겨찾기한 쓰레드 3개'), 'the page says what it is showing');

  // --- both filters: a row has to pass both.
  view.byClass('thh-unreadonly')[0].click();
  await tick();
  shown = view.byClass('thh-trow').map(r => r.dataset.thread);
  assert.deepStrictEqual(shown, ['th-a'], 'favorite and unread');
  view.byClass('thh-unreadonly')[0].click();
  await tick();

  // --- unmarking from inside the filter takes the row out once the answer is back.
  stars()['th-a'].listeners.click({ stopPropagation() {}, preventDefault() {} });
  await tick(); await tick(); await tick();
  assert.ok(calls.some(c => c.url === '/api/threads/th-a/unfavorite'), 'a ★ press posts /unfavorite');
  shown = view.byClass('thh-trow').map(r => r.dataset.thread).sort();
  assert.deepStrictEqual(shown, ['th-b', 'th-c'], 'the cleared thread leaves the view');

  // --- nothing marked: the page says so.
  for (const id of ['th-b', 'th-c']) {
    stars()[id].listeners.click({ stopPropagation() {}, preventDefault() {} });
    await tick(); await tick(); await tick();
  }
  assert.strictEqual(view.byClass('thh-trow').length, 0, 'no rows are left');
  assert.ok(view.textContent.includes('즐겨찾기한 쓰레드가 없습니다'), 'and the page says so');
  assert.ok(view.byClass('thh-favonly')[0], 'the toggle stays so the reader can come back');

  console.log('threadsfavorite_check: ok');
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
