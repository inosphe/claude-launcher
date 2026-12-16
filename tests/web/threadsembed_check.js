/* An embedded message's card in the threads pane (claunch-8aw16.10).

   The user chose a live reference and asked that a card that cannot be
   resolved still lead to its place, so what this harness pins is:

     ok       -- the card shows the original's author, session and text,
                 and its anchor names that message's address.
     remote   -- another daemon's thread: title and session only, and the
                 anchor is still there.
     missing  -- the original is gone: the card says so and keeps the
                 anchor (「실패하는 경우에도 이동 가능한 링크는 만들어줘」).
     click    -- a plain click on a card of another session opens the
                 floating window (the 8aw16.7 rule), not a page change.

   The daemon side (references stored, cards resolved on read, list rev
   unchanged) is measured in tests/test_threads_api.py.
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
const trow = (id, session) => ({
  id, session, title: `title ${id}`, status: 'open', updated_at: '2026-11-27T10:00:00+00:00',
  last_seq: 2, agent_read: 1, user_read: 1, user_unread: 0, agent_unread: 0,
  open_asks: 0, open_ask_seq: null, open_ask_id: null, messages: 2, excerpt: 'x', last: null,
});
const msg = (seq, id, thread, body, extra = {}) =>
  ({seq, id, thread, body, author: 'agent', at: '2026-11-27T10:00:00+00:00', kind: 'message', ...extra});

/* The host thread of this pane's session, its message carrying the three
   card shapes a read resolves. */
const hostTid = 'th-0000a1';
const localTid = 'th-0000a1';          // the same session's other thread
const remoteTid = 'th-0000b2';
const embedCards = [
  {thread: localTid, id: 'm-00000001', status: 'ok', author: 'agent', session: 's1',
   title: 'Source', at: '2026-11-27T09:00:00+00:00', excerpt: 'the original text'},
  {thread: remoteTid, id: 'm-00000002', status: 'remote', session: 's9', title: 'Elsewhere'},
  {thread: 'th-0000c3', id: 'm-00000003', status: 'missing'},
  /* A plan item (claunch-8aw16.11): the card is the item, its head carries
     kind and state, and its link is the session page's plan pane on it. An
     item the plan no longer has keeps the link and shows the session only. */
  {plan: {session: 's2', item: 'p-read'}, status: 'ok', session: 's2',
   title: '기존 링크·포커스 경로 읽기', kind: 'step', state: 'doing', detail: 'app.js 파서'},
  {plan: {session: 's3', item: 'n-gone'}, status: 'missing', session: 's3'},
  /* A gds6 design decision (claunch-gi2ru): question, options with their
     consequence, the recommended one and the person's pick as gds6 holds
     them; buttons record a pick. A confirmed decision draws no buttons; one
     gds6 could not answer says why and keeps its delivery link. */
  {gds6: {ws: 'ws1', run: 'run-1', key: 'd1'}, status: 'ok', question: '저장 형식은?',
   rationale: '두 안이 있다', recommended: 'a', round: 3, state: 'open',
   options: [{id: 'a', label: 'JSON', consequence: '사람이 읽는다'}, {id: 'b', label: 'SQLite', consequence: '빠르다'}],
   pick: {option: 'b', by: 'person:kim', at: '2026-11-27T09:00:00+00:00'}, chosen: null,
   link: 'https://relay.example/w/ws1/plane/#/frames/fr-1?tab=delivery'},
  {gds6: {ws: 'ws1', run: 'run-1', key: 'd2'}, status: 'ok', question: '확정된 것', recommended: 'a',
   round: 1, state: 'answered', options: [{id: 'a', label: 'A'}], pick: null, chosen: {option: 'a', source: 'person'},
   link: ''},
  {gds6: {ws: 'ws1', run: 'run-1', key: 'd3'}, status: 'remote', why: 'timed out',
   link: 'https://relay.example/w/ws1/plane/#/frames/fr-3?tab=delivery'},
];
const posts = [];

const ctx = vm.createContext({
  document: { hidden: false, addEventListener: () => {}, createElement: t => new Node(t) },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  URLSearchParams, Date, Math, Number, String, JSON, Object, Array, Set, Map, Promise,
  setInterval: (fn) => { timers.push(fn); return timers.length; },
  clearInterval: () => {},
  setTimeout: (fn) => { if (fn) fn(); return 0; },
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  dispatchEvent: () => true,
  api: async (url, opts) => {
    const u = String(url);
    calls.push(u);
    if (u.includes('/cards/')) {
      const body = JSON.parse(opts.body);
      posts.push({u, method: opts.method, body});
      return {ok: true, status: 200, json: async () => ({result: 'recorded', previous: {option: 'b'},
        card: {...embedCards[5], pick: {option: body.option, by: 'person:me', at: ''}}})};
    }
    if (u.startsWith('/api/threads?')) {
      return {ok: true, status: 200, json: async () => ({
        session: 's1', threads: [trow(hostTid, 's1'), trow(localTid, 's1')], guest_threads: [], asks: [],
        open: 2, agent_seq: 2, hold: null, rev: 'r1',
      })};
    }
    const id = decodeURIComponent(u.replace('/api/threads/', '').split('?')[0]);
    if (id === hostTid || id === localTid) {
      const messages = id === hostTid
        ? [msg(1, 'm-00000010', hostTid, 'look at this', {embed_cards: embedCards}),
           msg(2, 'm-00000011', hostTid, 'second')]
        : [msg(1, 'm-00000001', localTid, 'the original text')];
      return {ok: true, status: 200, json: async () => ({
        thread: trow(id, 's1'), messages, has_older: false, agent_seq: 2, hold: null,
      })};
    }
    // a thread of another session, opened in the floating window
    return {ok: true, status: 200, json: async () => ({
      thread: trow(id, 's9'), messages: [msg(1, 'm-00000002', id, 'remote text')], has_older: false,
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
  const cards = host.byClass('th-embed');
  assert.strictEqual(cards.length, 8, `eight cards are drawn (got ${cards.length})`);

  const [okCard, remoteCard, missingCard, planCard, planMissing] = cards;
  assert.ok(okCard.href.includes('/m-00000001'), `the ok card names its message (got ${okCard.href})`);
  assert.ok(okCard.textContent.includes('the original text'), 'the ok card shows the original text');
  assert.ok(okCard.textContent.includes('s1'), 'the ok card names the session');

  assert.ok(remoteCard.href.includes(remoteTid) && remoteCard.href.includes('/m-00000002'),
            `the remote card keeps a link to its place (got ${remoteCard.href})`);
  assert.ok(remoteCard.textContent.includes('제목만'), 'the remote card says only the title is shown');
  assert.ok(!remoteCard.textContent.includes('remote text'), 'the remote card shows no text it never read');

  assert.ok(missingCard.href.includes('/m-00000003'),
            `a card whose original is gone still links to its place (got ${missingCard.href})`);
  assert.ok(missingCard.textContent.includes('찾을 수 없습니다'), 'the missing card says the original is gone');

  // A plan item's card (claunch-8aw16.11): the address of the session page's
  // plan pane on that item, the item's own title, kind and state, and the
  // detail the read resolved. Every card keeps a link (8aw16.10's rule).
  assert.strictEqual(planCard.href,
    '#/s/s2?pane=plan&item=p-read',
    `the plan card names the plan pane on its item (got ${planCard.href})`);
  assert.ok(planCard.textContent.includes('기존 링크·포커스 경로 읽기'), 'the plan card shows the item title');
  assert.ok(planCard.textContent.includes('단계') && planCard.textContent.includes('진행 중'),
            `the plan card shows kind and state (got ${planCard.textContent})`);
  assert.ok(planCard.textContent.includes('app.js 파서'), 'the plan card shows the resolved detail');

  assert.strictEqual(planMissing.href,
    '#/s/s3?pane=plan&item=n-gone',
    `a plan item the plan no longer has still links to the pane (got ${planMissing.href})`);
  assert.ok(planMissing.textContent.includes('찾을 수 없습니다'),
            'the missing plan card says the item is gone');
  assert.ok(planMissing.textContent.includes('s3'), 'the missing plan card still names the session');

  // A plain click on a card of another session opens the floating window
  // (the 8aw16.7 rule), and the read for it goes out with that thread's id.
  const before = calls.length;
  let prevented = 0;
  remoteCard.listeners.click[0]({ctrlKey: false, metaKey: false, shiftKey: false, altKey: false,
                                 target: remoteCard, preventDefault: () => { prevented += 1; }});
  await settle();
  assert.strictEqual(prevented, 1, 'the pane takes a plain click on the card');
  const opened = calls.slice(before).filter(c => c.includes(remoteTid));
  assert.ok(opened.length >= 1, `the card opened its thread (calls: ${calls.slice(before).join(' ')})`);

  // Ctrl-click is the browser's: the pane does not take it.
  const prevented2 = prevented;
  missingCard.listeners.click[0]({ctrlKey: true, metaKey: false, shiftKey: false, altKey: false,
                                  target: missingCard, preventDefault: () => { prevented += 1; }});
  await settle();
  assert.strictEqual(prevented, prevented2, 'a Ctrl-click is left to the browser');

  // The gds6 decision cards (claunch-gi2ru).
  const [g1, g2, g3] = cards.slice(5);
  assert.ok(g1.className.includes('th-embed-gds6'), `the gds6 card is its kind's (got ${g1.className})`);
  assert.ok(g1.textContent.includes('저장 형식은?') && g1.textContent.includes('두 안이 있다'),
            'the gds6 card shows the question and rationale');
  assert.ok(g1.textContent.includes('사람이 읽는다'), 'each option shows its consequence');
  assert.ok(g1.textContent.includes('회차 3') && g1.textContent.includes('답 대기'), 'round and state are shown');
  const links = g1.all(n => n.tagName === 'A');
  assert.strictEqual(links.length, 1, 'the card has one link, in its head');
  assert.strictEqual(links[0].href, 'https://relay.example/w/ws1/plane/#/frames/fr-1?tab=delivery');
  const buttons = g1.byClass('th-gds6-pick');
  assert.strictEqual(buttons.length, 2, 'an open decision draws a button per option');
  assert.ok(buttons[0].textContent.includes('권장') && buttons[1].textContent.includes('선택됨'),
            `the recommended and picked options are marked (got ${buttons.map(b => b.textContent)})`);
  assert.ok(g1.textContent.includes('person:kim'), 'who picked is shown');
  buttons[0].listeners.click[0]({stopPropagation: () => {}});
  await settle();
  assert.strictEqual(posts.length, 1, 'a click posts once');
  assert.strictEqual(posts[0].u, `/api/threads/${hostTid}/messages/m-00000010/cards/5`);
  assert.deepStrictEqual(posts[0].body, {action: 'pick', option: 'a', round: 3});
  assert.ok(g1.textContent.includes('기록했습니다: JSON') && g1.textContent.includes('이전 선택 SQLite'),
            `the card says what was recorded (got ${g1.textContent})`);
  assert.ok(g1.byClass('th-gds6-pick')[0].textContent.includes('선택됨'), 'the card is redrawn with the new pick');

  assert.strictEqual(g2.byClass('th-gds6-pick').length, 0, 'a confirmed decision draws no buttons');
  assert.ok(g2.textContent.includes('확정'), 'the confirmed decision says so');
  assert.ok(g3.textContent.includes('timed out'), 'an unanswered card says why');
  assert.strictEqual(g3.all(n => n.tagName === 'A')[0].href,
                     'https://relay.example/w/ws1/plane/#/frames/fr-3?tab=delivery', 'and keeps its link');

  pane.unmount();
  process.stdout.write('ok\n');
})().catch((e) => {
  console.error(e && e.stack || String(e));
  process.exit(1);
});
