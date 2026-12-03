/* A work report's card in the threads pane (thread_work_report,
   claunch-z9bx5).

   A session reports the work it watches -- what each item is, its issue, the
   sessions on it, a state and a note -- as one message. The daemon keeps the
   rows in `data.work_report` and repeats them as text in the body for readers
   that draw no card. What this harness pins is the pane's side:

     card     -- one card with one row per item, in the order given, each
                 with its state label, title and note.
     links    -- an issue id links to the board (#/beads/<id>) and a session
                 name to its page (#/s/<name>); a session of another daemon
                 (<session>@<daemon>) is text, not a link.
     body     -- the card stands in place of the body's text form: the rows
                 are not drawn twice, and only the author's lead is drawn
                 above the card.
     plain    -- a message without a report is drawn as before.

   The daemon side (validation, the text form, storage) is measured in
   tests/test_threads_store.py and tests/test_threads_api.py.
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
const trow = (id, session) => ({
  id, session, title: `title ${id}`, status: 'open', updated_at: '2026-12-03T10:00:00+00:00',
  last_seq: 3, agent_read: 3, user_read: 3, user_unread: 0, agent_unread: 0,
  open_asks: 0, open_ask_seq: null, open_ask_id: null, messages: 3, excerpt: 'x', last: null,
});
const msg = (seq, id, thread, body, extra = {}) =>
  ({seq, id, thread, body, author: 'agent', at: '2026-12-03T10:00:00+00:00', kind: 'message', ...extra});

const tid = 'th-0000a1';
const items = [
  {title: '서기 장부 회귀', state: 'doing', issue: 'gds6-acsq', sessions: ['s6451-dx'], note: '코딩 중'},
  {title: '데이터 명세 새로고침 버튼', state: 'review', issue: 'gds6-j4dd', sessions: ['s6451-dy', 's29@pcB']},
  {title: '메뉴 위계', state: 'landed', note: 'PR #266'},
];
const textForm = '**나머지 진행 상황** (3건)\n- [진행 중] 서기 장부 회귀 (gds6-acsq, s6451-dx) — 코딩 중';

const ctx = vm.createContext({
  document: { hidden: false, addEventListener: () => {}, createElement: t => new Node(t) },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  URLSearchParams, Date, Math, Number, String, JSON, Object, Array, Set, Map, Promise,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: (fn) => { if (fn) fn(); return 0; },
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  dispatchEvent: () => true,
  api: async (url) => {
    const u = String(url);
    if (u.startsWith('/api/threads?')) {
      return {ok: true, status: 200, json: async () => ({
        session: 's1', threads: [trow(tid, 's1')], guest_threads: [], asks: [],
        open: 1, agent_seq: 3, hold: null, rev: 'r1',
      })};
    }
    return {ok: true, status: 200, json: async () => ({
      thread: trow(tid, 's1'),
      messages: [
        msg(1, 'm-00000010', tid, 'a plain message'),
        msg(2, 'm-00000011', tid, '메뉴 위계가 착지했습니다.\n\n' + textForm,
            {data: {work_report: {heading: '나머지 진행 상황', items, lead: '메뉴 위계가 착지했습니다.'}}}),
        msg(3, 'm-00000012', tid, textForm, {data: {work_report: {items: items.slice(0, 1)}}}),
      ],
      has_older: false, agent_seq: 3, hold: null,
    })};
  },
});
ctx.globalThis = ctx;
ctx.mdInto = (el, text) => { el.append(Object.assign(new Node('span'), {_text: String(text || '')})); };
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8'), ctx);
const pane = ctx.ThreadsPane;
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 8; i++) await tick(); };

(async () => {
  pane.mount(host, 's1', {api: ctx.api});
  await settle();

  // card: two reports, two cards; the first has a row per item, in order.
  const cards = host.byClass('th-work');
  assert.strictEqual(cards.length, 2, `two work cards are drawn (got ${cards.length})`);
  const [card, bare] = cards;
  assert.ok(card.byClass('th-work-title')[0].textContent === '나머지 진행 상황', 'the card shows its heading');
  assert.ok(card.byClass('th-work-count')[0].textContent === '3건', 'the card counts its rows');
  const rows = card.byClass('th-work-item');
  assert.strictEqual(rows.length, 3, `one row per item (got ${rows.length})`);
  assert.deepStrictEqual(rows.map(r => r.byClass('th-work-what')[0].textContent),
                         ['서기 장부 회귀', '데이터 명세 새로고침 버튼', '메뉴 위계'], 'rows keep the given order');
  assert.deepStrictEqual(rows.map(r => r.byClass('th-work-state')[0].textContent),
                         ['진행 중', '리뷰 중', '착지됨'], 'each row shows its state label');
  assert.ok(rows[0].className.split(' ').includes('th-work-doing'), 'the row carries its state class');
  assert.strictEqual(rows[0].byClass('th-work-note')[0].textContent, '코딩 중', 'the note is drawn');
  assert.strictEqual(rows[1].byClass('th-work-note').length, 0, 'a row without a note draws none');

  // links: the issue to the board, a session to its page, a remote one as text.
  const issue = rows[0].byClass('th-work-issue')[0];
  assert.strictEqual(issue.href, '#/beads/gds6-acsq', `the issue links to the board (got ${issue.href})`);
  const sess = rows[1].byClass('th-work-session');
  assert.strictEqual(sess.length, 2, 'both sessions are named');
  assert.strictEqual(sess[0].tagName, 'A');
  assert.strictEqual(sess[0].href, '#/s/s6451-dy', `a session links to its page (got ${sess[0].href})`);
  assert.strictEqual(sess[1].tagName, 'SPAN', 'a session of another daemon is not a link');
  assert.strictEqual(sess[1].textContent, 's29@pcB');
  assert.strictEqual(rows[2].byClass('th-work-refs').length, 0, 'a row with no issue or session draws no refs line');

  // body: the lead is drawn, the text form of the rows is not drawn again.
  const bubbles = host.byClass('th-msg');
  const reported = bubbles.find(b => b.dataset.mid === 'm-00000011');
  const text = reported.byClass('th-msg-body').map(b => b.textContent).join('');
  assert.ok(text.includes('메뉴 위계가 착지했습니다.'), `the lead is drawn above the card (got ${text})`);
  assert.ok(!text.includes('[진행 중]'), 'the body text form of the rows is not drawn beside the card');
  const noLead = bubbles.find(b => b.dataset.mid === 'm-00000012');
  assert.strictEqual(noLead.byClass('th-msg-body').length, 0, 'a report without a lead draws no body');
  assert.strictEqual(bare.byClass('th-work-title')[0].textContent, '작업 현황', 'a card without a heading uses the default');

  // plain: a message without a report is untouched.
  const plain = bubbles.find(b => b.dataset.mid === 'm-00000010');
  assert.ok(plain.textContent.includes('a plain message'));
  assert.strictEqual(plain.byClass('th-work').length, 0);

  console.log('threadswork_check ok');
})().catch((e) => { console.error(e); process.exit(1); });
