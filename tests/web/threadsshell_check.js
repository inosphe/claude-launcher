/* A shell request's card in the threads pane (thread_shell_request,
   claunch-ontps).

   A session proposes input for its own shell (shell_suggest) and posts it in
   a thread, so the user sees it where they read the session. The daemon
   keeps the proposal's input and reason in `data.shell_request` and repeats
   them as text in the body. What this harness pins is the pane's side:

     card     -- the input, the reason and the session are drawn; the body's
                 text form is not drawn again, only the author's lead.
     state    -- the card reads the shell's queue: a waiting proposal offers
                 accept and reject, a decided one shows its state and offers
                 neither, one gone from the queue says so.
     decide   -- accept and reject are the cli pane's own user requests
                 (POST .../suggestions/<id>/<verb>, body "{}"), and the card
                 reads the queue again afterwards.
     stopped  -- a proposal can wait on a shell whose child has not started
                 (it starts with the cli pane's first viewer, and the daemon
                 refuses an accept until then). The card reads the shell's
                 status: while no child runs, accept is shown but disabled
                 and the note says to open the cli pane first.
     open     -- "cli 창 열기" opens the session's cli pane.
     started  -- while the proposal waits on a stopped shell the card reads
                 again after SHELL_RECHECK (one timer per card, not one per
                 read); once the pane has started the shell, accept comes on
                 and the note goes, and no further read is scheduled.
     refused  -- an accept the daemon still refuses (409: the shell exited in
                 between) shows the reason and how to start the shell.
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
  id, session, title: `title ${id}`, status: 'open', updated_at: '2026-12-15T10:00:00+00:00',
  last_seq: 3, agent_read: 3, user_read: 3, user_unread: 0, agent_unread: 0,
  open_asks: 0, open_ask_seq: null, open_ask_id: null, messages: 3, excerpt: 'x', last: null,
});
const msg = (seq, id, thread, body, extra = {}) =>
  ({seq, id, thread, body, author: 'agent', at: '2026-12-15T10:00:00+00:00', kind: 'message', ...extra});

const tid = 'th-0000b1';
const req = (sid, text, extra = {}) => ({session: 's1', suggestion: sid, text, ...extra});
const textForm = '**실행 요청** — `s1` 세션의 셸 (sh-aaaaaa)\n```sh\nclaunch daemon status\n```';
let queue = [
  {id: 'sh-aaaaaa', state: 'pending', text: 'claunch daemon status'},
  {id: 'sh-bbbbbb', state: 'accepted', text: 'ls'},
];
const posts = [];
let acceptAnswer = {status: 200, doc: {}};
const opened = [];
let exited = true;
let statusReads = 0;
// Timers the card sets to read again are held, and fired by advancing the
// clock; the pane's short timers (focus, highlight) run at once.
let clock = Date.parse('2026-12-15T10:00:00Z');
const timers = [];
class FakeDate extends Date {
  constructor(...a) { super(...(a.length ? a : [clock])); }
  static now() { return clock; }
}
const advance = async (ms) => {
  clock += ms;
  const due = timers.splice(0);
  for (const t of due) t.fn();
  await settle();
};

const ctx = vm.createContext({
  document: { hidden: false, addEventListener: () => {}, createElement: t => new Node(t) },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  location: {hash: ''},
  URLSearchParams, Date: FakeDate, Math, Number, String, JSON, Object, Array, Set, Map, Promise,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: (fn, ms) => {
    if (ms >= 1000) { timers.push({fn, ms}); return timers.length; }
    if (fn) fn();
    return 0;
  },
  CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
  dispatchEvent: () => true,
  openTalkFromRail: (session, pane) => opened.push([session, pane]),
  api: async (url, opts) => {
    const u = String(url);
    if (u.startsWith('/api/threads?')) {
      return {ok: true, status: 200, json: async () => ({
        session: 's1', threads: [trow(tid, 's1')], guest_threads: [], asks: [],
        open: 1, agent_seq: 3, hold: null, rev: 'r1',
      })};
    }
    if (u === '/api/sessions/s1/shell') {
      statusReads += 1;
      return {ok: true, status: 200, json: async () => ({id: 's1', pid: exited ? null : 42, exited, pending: 1})};
    }
    if (u === '/api/sessions/s1/shell/suggestions') {
      return {ok: true, status: 200, json: async () => ({suggestions: queue.map(r => ({...r}))})};
    }
    const m = u.match(/^\/api\/sessions\/s1\/shell\/suggestions\/(sh-[0-9a-f]+)\/(accept|reject)$/);
    if (m) {
      posts.push([m[1], m[2], opts && opts.method, opts && opts.body]);
      if (m[2] === 'accept' && acceptAnswer.status !== 200) {
        return {ok: false, status: acceptAnswer.status, json: async () => acceptAnswer.doc};
      }
      queue = queue.map(r => (r.id === m[1] ? {...r, state: m[2] === 'accept' ? 'accepted' : 'rejected'} : r));
      return {ok: true, status: 200, json: async () => ({suggestion: {}})};
    }
    return {ok: true, status: 200, json: async () => ({
      thread: trow(tid, 's1'),
      messages: [
        msg(1, 'm-00000020', tid, '확인이 필요합니다\n\n' + textForm,
            {data: {shell_request: req('sh-aaaaaa', 'claunch daemon status',
                                       {why: '데몬 상태 확인', lead: '확인이 필요합니다'})}}),
        msg(2, 'm-00000021', tid, textForm, {data: {shell_request: req('sh-bbbbbb', 'ls')}}),
        msg(3, 'm-00000022', tid, textForm, {data: {shell_request: req('sh-cccccc', 'pwd')}}),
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
const click = async (n) => { for (const fn of n.listeners.click || []) fn({}); await settle(); };

(async () => {
  pane.mount(host, 's1', {api: ctx.api});
  await settle();

  // card
  const cards = host.byClass('th-shell');
  assert.strictEqual(cards.length, 3, `three shell cards are drawn (got ${cards.length})`);
  const [waiting, decided, gone] = cards;
  assert.strictEqual(waiting.byClass('th-shell-text')[0].textContent, 'claunch daemon status', 'the input is drawn');
  assert.strictEqual(waiting.byClass('th-shell-text')[0].tagName, 'PRE', 'as preformatted text');
  assert.strictEqual(waiting.byClass('th-shell-why')[0].textContent, '이유: 데몬 상태 확인', 'the reason is drawn');
  assert.ok(waiting.byClass('th-shell-where')[0].textContent.includes('s1'), 'the session is named');
  assert.strictEqual(decided.byClass('th-shell-why').length, 0, 'a request without a reason draws none');
  const bubbles = host.byClass('th-msg');
  const first = bubbles.find(b => b.dataset.mid === 'm-00000020');
  const text = first.byClass('th-msg-body').map(b => b.textContent).join('');
  assert.ok(text.includes('확인이 필요합니다'), `the lead is drawn above the card (got ${text})`);
  assert.ok(!text.includes('```'), 'the body text form is not drawn beside the card');
  const second = bubbles.find(b => b.dataset.mid === 'm-00000021');
  assert.strictEqual(second.byClass('th-msg-body').length, 0, 'a request without a lead draws no body');

  // state
  const btn = (card, cls) => card.byClass(cls)[0];
  assert.strictEqual(btn(waiting, 'th-shell-state').textContent, '수락 대기');
  assert.ok(!btn(waiting, 'th-shell-accept').hidden && !btn(waiting, 'th-shell-reject').hidden,
            'a waiting proposal offers accept and reject');
  assert.strictEqual(btn(decided, 'th-shell-state').textContent, '수락됨');
  assert.ok(btn(decided, 'th-shell-accept').hidden && btn(decided, 'th-shell-reject').hidden,
            'a decided proposal offers no decision');
  assert.strictEqual(btn(gone, 'th-shell-state').textContent, '대기열에 없음');
  assert.ok(btn(gone, 'th-shell-accept').hidden, 'a proposal gone from the queue offers no decision');
  assert.ok(!btn(gone, 'th-shell-open').hidden, 'every card can open the cli pane');

  // stopped: no child runs yet
  assert.strictEqual(waiting.dataset.shell, 'stopped', 'the card read the shell status');
  assert.ok(btn(waiting, 'th-shell-accept').disabled, 'accept is disabled while the shell is not running');
  assert.ok(!btn(waiting, 'th-shell-reject').disabled, 'reject needs no running shell');
  const stoppedNote = btn(waiting, 'th-shell-note').textContent;
  assert.ok(stoppedNote.includes('셸이 실행 중이 아닙니다') && stoppedNote.includes('cli 창 열기'),
            `the note says to open the cli pane first (got ${stoppedNote})`);
  assert.strictEqual(btn(decided, 'th-shell-note').textContent, '', 'a decided proposal carries no such note');
  assert.strictEqual(timers.length, 1, `only the waiting card on a stopped shell reads again (got ${timers.length} timers)`);
  assert.strictEqual(timers[0].ms, 3000, 'after SHELL_RECHECK');

  // still stopped at the next read: one timer again, not more
  await advance(3000);
  assert.ok(btn(waiting, 'th-shell-accept').disabled, 'still disabled while the shell has not started');
  assert.strictEqual(timers.length, 1, 'the card keeps one pending read');

  // open
  await click(btn(waiting, 'th-shell-open'));
  assert.deepStrictEqual(opened, [['s1', 'cli']], 'the open button opens the session cli pane');

  // started: the pane started the shell; the next read turns accept on
  exited = false;
  const before = statusReads;
  await advance(3000);
  assert.ok(statusReads > before, 'the recheck read the shell status again');
  assert.strictEqual(waiting.dataset.shell, 'running');
  assert.ok(!btn(waiting, 'th-shell-accept').disabled && !btn(waiting, 'th-shell-accept').hidden,
            'accept comes on once the shell runs');
  assert.strictEqual(btn(waiting, 'th-shell-note').textContent, '', 'and the stopped note goes');
  assert.strictEqual(timers.length, 0, 'no further read is scheduled');

  // refused: the shell exited in between
  acceptAnswer = {status: 409, doc: {error: 'the shell is not running'}};
  await click(btn(waiting, 'th-shell-accept'));
  assert.deepStrictEqual(posts[0], ['sh-aaaaaa', 'accept', 'POST', '{}'], 'accept is the cli pane request');
  const note = btn(waiting, 'th-shell-note').textContent;
  assert.ok(note.includes('the shell is not running') && note.includes('cli 창을 열면'),
            `a refused accept says why and what to do (got ${note})`);
  assert.strictEqual(btn(waiting, 'th-shell-state').textContent, '수락 대기', 'and the proposal still waits');

  // decide
  acceptAnswer = {status: 200, doc: {}};
  await click(btn(waiting, 'th-shell-accept'));
  assert.deepStrictEqual(posts[1], ['sh-aaaaaa', 'accept', 'POST', '{}']);
  assert.strictEqual(btn(waiting, 'th-shell-state').textContent, '수락됨', 'the card reads the queue again');
  assert.ok(btn(waiting, 'th-shell-accept').hidden, 'and offers no second accept');
  assert.strictEqual(btn(waiting, 'th-shell-note').textContent, '', 'a successful accept leaves no note');

  console.log('threadsshell_check ok');
})().catch((e) => { console.error(e); process.exit(1); });
