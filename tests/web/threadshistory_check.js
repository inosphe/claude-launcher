/* All threads page (threads-history.js, claunch-8k02k): the request it makes
   for a page and its filters, what it draws for each thread, and the pager;
   and its view modes (claunch-zny1o): tree (sessions > threads list panel and
   the picked thread), newest (the thread list and only the newest thread),
   feed (the cards). And the composer under the thread shown in tree and
   newest (claunch-1qj0b): text and images posted the way the session's
   threads pane posts them. And a thread started from a message
   (claunch-vkkmp.1.1.1): the button beside 답장 hands the quote to the
   session's pane and moves the address there, posting nothing, and the
   thread draws the message it came from above its conversation. */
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
    // The scroll boxes the page reads: the list panel's scroll is saved and
    // put back (claunch-jfb6u), and a first entry sets the page scroller's
    // (claunch-8aw16.5). A real box clamps scrollTop to scrollHeight itself,
    // so the test sets both and reads what the page wrote.
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    // Real class bookkeeping: a gate card's fold is read back off
    // `classList.contains("folded")` (claunch-jljmw), so a stub whose add and
    // remove do nothing would make the fold look applied either way. The page
    // sets `className` directly, so both spellings share one set.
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
  set className(v) {
    this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean));
  }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(n) { this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  setAttribute(k, v) { (this.attrs ||= {})[k] = String(v); }
  getAttribute(k) { return (this.attrs || {})[k] === undefined ? null : this.attrs[k]; }
  // The message jump (claunch-6t2m1.1.1) scrolls a bubble the way the ask jump
  // does: `querySelectorAll` finds the bubbles under the conversation box and
  // `scrollIntoView` is where the reader is put. Both are recorded so the test
  // can tell "the page decided to scroll" from "the page drew a pin and did
  // nothing". Nothing else in this harness calls them.
  querySelectorAll(sel) {
    const cls = String(sel || "").replace(/^\./, "");
    return this.all(c => c.className.split(' ').includes(cls));
  }
  scrollIntoView() { this.scrolled = (this.scrolled || 0) + 1; }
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
let reply = null;
const local = new Map();   // the page's localStorage
const ctx = vm.createContext({
  document: { createElement: tag => new Node(tag), getElementById: id => id === 'threads-view' ? view : null },
  localStorage: {
    getItem: k => (local.has(k) ? local.get(k) : null),
    setItem: (k, v) => local.set(k, String(v)),
    removeItem: k => local.delete(k),
  },
  Option, URLSearchParams, Date, Math, Number, String, JSON, Object, Array,
  api: async url => { calls.push(url); return { ok: true, status: 200, json: async () => reply(url) }; },
});
ctx.globalThis = ctx;
// The dashboard loads threads-pane.js first; the page borrows its helpers.
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-history.js'), 'utf8'), ctx);
const page = ctx.ThreadsHistoryPage;
const tick = () => new Promise(r => setImmediate(r));

const thread = (id, session, status, messages, omitted = 0) => ({
  id, session, title: `title ${id}`, status, updated_at: '2026-10-14T10:00:00+00:00', omitted,
  messages: messages.map(([author, body, extra], i) => ({
    seq: i + 1, thread: id, author, body, at: '2026-10-14T10:00:00+00:00', ...(extra || {}),
  })),
});
const sessions = [{ session: 's1', threads: 2 }, { session: 's2', threads: 1 }];

(async () => {
  // A check that never reaches the end must not read as a pass. Several
  // blocks here hold a read open and release it later; a promise awaited
  // while nothing else is pending lets Node empty the event loop and exit
  // 0 with no output at all (review s7443-c). This timer keeps the process
  // alive until the last line clears it, so a stall fails instead.
  const watchdog = setTimeout(() => { console.error('harness did not finish'); process.exit(1); }, 60000);
  // First page: two threads, three pages in all.
  reply = () => ({ threads: [
    thread('th-a', 's1', 'open', [['user', 'hello'], ['agent', 'hi back'], ['guest', 'try B'],
                                  ['system', 'guest s3 ended']], 4),
    thread('th-b', 's2', 'closed', []),
  ], total: 5, page: 1, per_page: 2, pages: 3, sessions });
  page.open('feed');
  assert.ok(view.textContent.includes('Loading'));
  await tick();
  assert.deepStrictEqual(calls, ['/api/threads/history?page=1']);
  const cards = view.byClass('thh-thread');
  assert.deepStrictEqual(cards.map(c => c.dataset.thread), ['th-a', 'th-b']);
  const msgs = cards[0].byClass('thh-msg');
  assert.deepStrictEqual(msgs.map(m => m.className),
                         ['thh-msg thh-user', 'thh-msg thh-agent', 'thh-msg thh-guest', 'thh-msg thh-system']);
  assert.ok(msgs[0].textContent.includes('hello') && msgs[1].textContent.includes('s1'));
  assert.ok(msgs[2].textContent.includes('(guest)') && !msgs[2].textContent.includes('s1'));  // claunch-p9wes
  // claunch-p9wes.1: a daemon notice says so instead of passing as the session's.
  assert.ok(msgs[3].textContent.includes('daemon') && msgs[3].textContent.includes('guest s3 ended'));
  assert.ok(!msgs[3].textContent.includes('s1'));
  assert.ok(cards[0].textContent.includes('4 older message(s) not shown'));
  assert.ok(cards[1].textContent.includes('no messages yet'));
  assert.strictEqual(cards[0].byClass('thh-sess')[0].href, '#/s/s1');
  // The thread's own id is on the card, so it can be named without opening it.
  assert.deepStrictEqual(cards.map(c => c.byClass('thh-id').map(s => s.textContent)),
                         [['th-a'], ['th-b']]);
  const pagers = view.byClass('thh-pager');
  assert.strictEqual(pagers.length, 2);                       // above and below the list
  const [newer, , older] = pagers[0].children;
  assert.ok(newer.disabled && !older.disabled);
  assert.ok(pagers[0].textContent.includes('page 1 / 3 · 5 threads'));

  // Older page.
  reply = () => ({ threads: [thread('th-c', 's1', 'open', [['user', 'old']])],
    total: 5, page: 2, per_page: 2, pages: 3, sessions });
  older.listeners.click();
  await tick();
  assert.strictEqual(calls.at(-1), '/api/threads/history?page=2');
  assert.deepStrictEqual(view.byClass('thh-thread').map(c => c.dataset.thread), ['th-c']);

  // A session filter goes back to page 1 and is sent along; so is status.
  const select = view.byClass('thh-session')[0];
  assert.deepStrictEqual(select.children.map(o => o.value), ['', 's1', 's2']);
  reply = () => ({ threads: [], total: 0, page: 1, per_page: 20, pages: 1, sessions });
  select.value = 's2';
  select.listeners.change();
  await tick();
  assert.strictEqual(calls.at(-1), '/api/threads/history?page=1&session=s2');
  assert.ok(view.textContent.includes('No threads.'));
  const status = view.byClass('thh-status')[0];
  assert.strictEqual(status.value, '');
  status.value = 'closed';
  status.listeners.change();
  await tick();
  assert.strictEqual(calls.at(-1), '/api/threads/history?page=1&session=s2&status=closed');

  // Past the last page (the result shrank under it): the last page is asked for.
  page.state.page = 4;
  let n = 0;
  reply = url => (++n === 1
    ? { threads: [], total: 3, page: 4, per_page: 2, pages: 2, sessions }
    : { threads: [thread('th-z', 's1', 'open', [])], total: 3, page: 2, per_page: 2, pages: 2, sessions });
  page.load();
  await tick(); await tick();
  assert.match(calls.at(-1), /page=2/);
  assert.deepStrictEqual(view.byClass('thh-thread').map(c => c.dataset.thread), ['th-z']);

  // Message ids and the message a reply answers (claunch-vkkmp.1): every
  // message shows its id -- the same `.th-msg-id` badge the session pane draws
  // -- and a reply draws the origin above its own text, resolved from the
  // thread's own messages because this page's history carries no
  // `reply_to_message`. An origin outside the page falls back to the id alone.
  reply = () => ({ threads: [
    thread('th-m', 's1', 'open', [
      ['user', 'first line\nsecond', { id: 'm-11111111' }],
      ['agent', 'answer', { id: 'm-22222222', reply_to: 'm-11111111' }],
      ['agent', 'orphan reply', { id: 'm-33333333', reply_to: 'm-9zzzzzzz' }],
      ['system', 'no id here'],
    ]),
  ], total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.state.page = 1;
  page.load();
  await tick();
  const [mcard] = view.byClass('thh-thread');
  const mmsgs = mcard.byClass('thh-msg');
  assert.deepStrictEqual(mmsgs.map(m => (m.byClass('th-msg-id')[0] || { textContent: null }).textContent),
                         ['m-11111111', 'm-22222222', 'm-33333333', null]);
  assert.deepStrictEqual(mmsgs.map(m => m.dataset.mid),
                         ['m-11111111', 'm-22222222', 'm-33333333', undefined]);
  const quote = mmsgs[1].byClass('th-quote')[0];
  assert.strictEqual(quote.byClass('th-quote-id')[0].textContent, 'm-11111111');
  assert.strictEqual(quote.byClass('th-quote-who')[0].textContent, 'user · ');
  assert.ok(quote.byClass('th-quote-text')[0].textContent.includes('first line'));
  assert.strictEqual(quote.byClass('th-quote-go').length, 1);      // the origin is on screen
  const orphan = mmsgs[2].byClass('th-quote')[0];
  assert.strictEqual(orphan.byClass('th-quote-id')[0].textContent, 'm-9zzzzzzz');
  assert.ok(orphan.byClass('th-quote-text')[0].textContent.includes('원문이 이 페이지의 최근 메시지에 없음'));
  assert.strictEqual(orphan.byClass('th-quote-go').length, 0);
  assert.strictEqual(mmsgs[0].byClass('th-quote').length, 0);      // a plain message quotes nothing

  // An embedded message (claunch-8aw16.10): the page draws the cards from the
  // shared pane renderer, so the session pane and this page are one renderer.
  // All three resolved shapes are drawn, and each card keeps an address to
  // its place -- one whose original cannot be read still links there (the
  // user's 「실패하는 경우에도 이동 가능한 링크는 만들어줘」).
  reply = () => ({ threads: [
    thread('th-e', 's1', 'open', [
      ['user', 'quoting', { id: 'm-44444444', embed_cards: [
        { thread: 'th-a1b2c3', id: 'm-11111111', status: 'ok', author: 'agent', session: 's1',
          title: 'Source', at: '2026-10-14T10:00:00+00:00', excerpt: 'the original text' },
        { thread: 'th-a1b2c3', id: 'm-22222222', status: 'remote', session: 's9', title: 'Elsewhere' },
        { thread: 'th-a1b2c3', id: 'm-33333333', status: 'missing' },
      ] }],
    ]),
  ], total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.state.page = 1;
  page.load();
  await tick();
  const [embeded] = view.byClass('thh-thread');
  const [carrying] = embeded.byClass('thh-msg');
  const ecards = carrying.byClass('th-embed');
  assert.strictEqual(ecards.length, 3,
                     `three embed cards are drawn on the all-threads page (got ${ecards.length})`);
  assert.deepStrictEqual(ecards.map(a => a.className),
                         ['th-embed th-embed-ok', 'th-embed th-embed-remote', 'th-embed th-embed-missing']);
  assert.deepStrictEqual(ecards.map(a => a.href), [
    '#/threads/tree/th-a1b2c3/m-11111111',
    '#/threads/tree/th-a1b2c3/m-22222222',
    '#/threads/tree/th-a1b2c3/m-33333333',
  ]);
  assert.ok(ecards[0].textContent.includes('the original text'), 'the ok card shows the original text');
  assert.ok(ecards[0].byClass('th-embed-at').length === 1, 'the ok card shows when the original was written');
  assert.ok(ecards[1].textContent.includes('Elsewhere'), 'the remote card names its title');
  assert.ok(ecards[1].textContent.includes('제목만'), 'the remote card says only the title is shown');
  assert.ok(!ecards[1].textContent.includes('the original text'), 'the remote card shows no text it never read');
  assert.ok(ecards[2].textContent.includes('찾을 수 없습니다'), 'the missing card says the original is gone');

  // An error is shown, and a closed page does not redraw.
  reply = () => ({ error: 'boom' });
  ctx.api = async url => { calls.push(url); return { ok: false, status: 500, json: async () => reply(url) }; };
  page.load();
  await tick();
  assert.ok(view.byClass('wf-warning')[0].textContent.includes('boom'));
  page.stop();
  const before = view.children;
  page.load();
  await tick();
  assert.strictEqual(view.children, before);

  // ---- view modes (claunch-zny1o) ----
  const row = (id, session, status, updated, excerpt = '') =>
    ({ id, session, title: `title ${id}`, status, updated_at: updated, messages: excerpt ? 1 : 0, excerpt });
  const index = {
    threads: [
      row('th-3', 's2', 'open', '2026-10-15T10:03:00+00:00', 'latest'),
      row('th-2', 's1', 'closed', '2026-10-15T10:02:00+00:00', 'two'),
      row('th-1', 's1', 'open', '2026-10-15T10:01:00+00:00', 'one'),
    ],
    sessions: [
      { session: 's2', threads: 1, open: 1, updated_at: '2026-10-15T10:03:00+00:00' },
      { session: 's1', threads: 2, open: 1, updated_at: '2026-10-15T10:02:00+00:00' },
    ],
    all_sessions: [{ session: 's2', threads: 1 }, { session: 's1', threads: 2 }],
    total: 3, truncated: false,
  };
  // th-2 is quiet with a *known* zero, which is what the daemon answers for a
  // local closed thread (claunch-8aw16.16). An unknown count is null and
  // folds nothing (claunch-b4myo, the new_posts block below).
  index.threads.find(t => t.id === 'th-2').new_posts = 0;
  // Like the store: a session filter narrows threads and their groups, never all_sessions.
  const indexFor = url => {
    const only = new URLSearchParams(url.split('?')[1] || '').get('session');
    if (!only) return index;
    return { ...index, threads: index.threads.filter(t => t.session === only),
      sessions: index.sessions.filter(g => g.session === only) };
  };
  const conversation = id => ({
    thread: { ...index.threads.find(t => t.id === id) },
    messages: [{ seq: 1, thread: id, author: 'user', body: `body of ${id}`, at: '2026-10-15T10:00:00+00:00' }],
    more: false,
  });
  ctx.api = async url => {
    calls.push(url);
    const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
    const data = url.startsWith('/api/threads/index') ? indexFor(url) : m ? conversation(m[1]) : { error: 'unexpected ' + url };
    return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
  };
  page.state.session = ''; page.state.status = '';
  const settle = async () => { await tick(); await tick(); await tick(); };
  const modeTabs = () => view.byClass('thh-mode');

  // The modes are told apart: one tab each, the current one marked, and its own route.
  assert.strictEqual(page.route('tree', 'th-1'), '#/threads/tree/th-1');
  assert.strictEqual(page.route('newest'), '#/threads/newest');

  // tree (the default): sessions with their threads under them, nothing picked yet.
  calls.length = 0;
  page.open();
  await settle();
  assert.strictEqual(page.state.view, 'tree');
  assert.deepStrictEqual(calls, ['/api/threads/index']);
  assert.deepStrictEqual(modeTabs().map(t => [t.dataset.view, t.className.includes('active')]),
    [['tree', true], ['newest', false], ['feed', false]]);
  assert.strictEqual(view.byClass('thh-tree').length, 1);
  const groups = view.byClass('thh-group');
  assert.deepStrictEqual(groups.map(g => g.dataset.session), ['s2', 's1']);
  // A closed thread with nothing said since the close waits under the list
  // (claunch-8aw16.16): the group's rows are the open ones, and the folded
  // section at the bottom of the list carries the closed one.
  assert.deepStrictEqual(groups[1].byClass('thh-trow').map(r => r.dataset.thread), ['th-1']);
  const fold = view.byClass('thh-closed-toggle');
  assert.strictEqual(fold.length, 1, 'the closed thread waits behind one toggle');
  assert.ok(fold[0].textContent.includes('닫힌 쓰레드 1개'), 'the toggle counts them');
  fold[0].listeners.click();
  await settle();
  assert.deepStrictEqual(view.byClass('thh-closed-kids')[0].byClass('thh-trow').map(r => r.dataset.thread),
                         ['th-2'], 'opening it draws the closed thread');
  view.byClass('thh-closed-toggle')[0].listeners.click();
  await settle();
  assert.strictEqual(view.byClass('thh-closed-kids').length, 0, 'and shutting it folds them away again');
  assert.ok(groups[1].byClass('thh-srow')[0].textContent.includes('2 thread(s) · 1 open'));
  // Each list row carries its thread's id, not only the title.
  assert.deepStrictEqual(groups[1].byClass('thh-trow').map(r => r.byClass('thh-id')[0].textContent),
                         ['th-1']);
  assert.ok(view.byClass('thh-detail')[0].textContent.includes('Pick a thread'));

  // Picking a thread reads only that one; the list is not fetched again.
  calls.length = 0;
  groups[1].byClass('thh-trow')[0].listeners.click();
  await settle();
  assert.deepStrictEqual(calls, ['/api/threads/th-1?before=0&limit=20&mark_read=1']);
  const shown = view.byClass('thh-detail')[0];
  assert.strictEqual(shown.dataset.thread, 'th-1');
  assert.strictEqual(shown.byClass('thh-id')[0].textContent, 'th-1');   // the head names the thread
  assert.ok(shown.textContent.includes('body of th-1'));
  assert.ok(view.byClass('thh-trow').find(r => r.dataset.thread === 'th-1').className.includes('active'));

  // A session row folds its threads away and back.
  view.byClass('thh-group')[1].byClass('thh-srow')[0].listeners.click();
  assert.strictEqual(view.byClass('thh-group')[1].byClass('thh-trow').length, 0);
  view.byClass('thh-group')[1].byClass('thh-srow')[0].listeners.click();
  assert.strictEqual(view.byClass('thh-group')[1].byClass('thh-trow').length, 1);   // th-2 is folded

  // Back to a thread read before: its kept conversation shows at once, with
  // no Loading… in between, and is read again behind it (claunch-m793w).
  // th-2 is closed, so it is reached through the folded section
  // (claunch-8aw16.16) and goes back into it before the next pick.
  view.byClass('thh-closed-toggle')[0].listeners.click();
  await settle();
  view.byClass('thh-closed-kids')[0].byClass('thh-trow')[0].listeners.click();   // th-2
  await settle();
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2');
  view.byClass('thh-closed-toggle')[0].listeners.click();
  await settle();
  calls.length = 0;
  view.byClass('thh-group')[1].byClass('thh-trow')[0].listeners.click();   // th-1 again
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-1', 'the kept conversation, before the read answers');
  assert.ok(view.byClass('thh-detail')[0].textContent.includes('body of th-1'));
  await settle();
  assert.deepStrictEqual(calls, ['/api/threads/th-1?before=0&limit=20&mark_read=1']);
  // Leaving the page and coming back shows the list and the thread at once too.
  page.stop();
  calls.length = 0;
  page.open('tree', 'th-1');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-1', 'kept across leaving the page');
  assert.strictEqual(view.byClass('thh-group').length, 2);
  await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index', '/api/threads/th-1?before=0&limit=20&mark_read=1']);
  // Coming back on another thread read before: open() itself draws that
  // thread's kept conversation, before the list is read (claunch-m793w.1).
  page.stop();
  page.open('tree', 'th-2');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2', 'kept th-2 drawn by open()');
  await settle();

  // A conversation opens at its end (claunch-8aw16.5): an entry that names no
  // message lands on the newest one. The scroll is the page's own scroller
  // (#threads-view); the conversation grows downward inside it, so its bottom
  // is the last message. The read answers asynchronously, so the position is
  // decided by the render that draws the conversation, not by the "Loading…"
  // paint that comes before it (s7450's note on the plan).
  view.scrollHeight = 900;
  view.clientHeight = 300;
  view.scrollTop = 0;
  page.open('tree', 'th-3');   // not read in this page yet: nothing kept to draw
  assert.ok(view.textContent.includes('Loading'), 'the conversation is not drawn until the read answers');
  assert.strictEqual(view.scrollTop, 0, 'the Loading paint decides nothing');
  await settle();
  assert.strictEqual(view.scrollTop, 900, 'the first entry lands on the newest message');

  // A redraw of that entry keeps the reader's place (claunch-br084.1): the
  // one-shot mark is spent, so the poll and the redraws it causes do not drag
  // the page back to the end.
  view.scrollTop = 120;
  page.render();
  assert.strictEqual(view.scrollTop, 120, 'a redraw keeps the scroll');

  // An address that names a message goes to that message, not to the end
  // (claunch-6t2m1.1.1): the message it names is the one that was asked for.
  view.scrollTop = 0;
  page.open('tree', 'th-1', 'm-deadbeef');
  await settle();
  assert.strictEqual(view.scrollTop, 0, 'a message address is not sent to the bottom');

  // Back to a thread this page read before: the kept copy paints at once, and
  // the read behind it answers with newer messages and so a taller
  // conversation. The mark has to survive that first paint and land on the
  // height the read drew -- if the kept paint spent it, the newest message
  // stays below the fold (claunch-8aw16.5 rework, review s7443-c).
  view.scrollHeight = 900;
  view.scrollTop = 0;
  page.open('tree', 'th-1');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-1',
                     'the kept copy paints before the read answers');
  assert.strictEqual(view.scrollTop, 900, 'the kept copy is put at its own end first');
  view.scrollHeight = 1200;    // the read answers with messages below the kept ones
  await settle();
  assert.strictEqual(view.scrollTop, 1200, 'the end is the height the read drew');
  view.scrollHeight = 900;
  view.scrollTop = 0;

  // A read still in flight does not decide the end (review s7443-c, second
  // round): the page polls the list every few seconds, and a tick that finds
  // the list changed redraws while that read is out. That redraw must not
  // spend the mark at the height of the conversation drawn from the kept
  // copy -- the read behind it answers with messages below those.
  view.scrollHeight = 900;
  view.scrollTop = 0;
  const unheldPoll = ctx.api;
  let releasePoll;
  const heldPoll = new Promise(r => { releasePoll = r; });
  // The list moved: its rows come back newer than the ones the page holds, so
  // poll()'s list-changed branch redraws instead of skipping as "unchanged".
  const movedIndex = {...index, threads: index.threads.map(t => ({...t,
    updated_at: t.id === 'th-1' ? '2026-10-15T10:09:00+00:00' : t.updated_at}))};
  ctx.api = async url => {
    if (url.startsWith('/api/threads/th-')) return heldPoll.then(() => unheldPoll(url));
    if (url.startsWith('/api/threads/index')) return {ok: true, status: 200, json: async () => movedIndex};
    return unheldPoll(url);
  };
  page.open('tree', 'th-1');    // the kept copy paints; its read is held
  assert.strictEqual(view.scrollTop, 900, 'the kept copy is put at its own end before the read answers');
  // The tick redraws on the list change and then reads the stale conversation,
  // so it cannot be awaited before the held read is released: the redraw lands
  // first, and the await below is the tick's own read coming back.
  const polled = page.poll();
  await tick();
  // The height is the kept copy's either way, so the mark itself is what
  // says the redraw left the position for the read to spend (review s7443-c).
  assert.strictEqual(page.state.bottomNext, true, 'the poll redraw leaves the mark unspent');
  view.scrollHeight = 1500;     // the held read answers with messages below the kept ones
  releasePoll();
  await polled;
  await settle();
  ctx.api = unheldPoll;
  assert.strictEqual(view.scrollTop, 1500, 'the end is the height the held read drew');
  view.scrollHeight = 900;
  view.scrollTop = 0;

  // Picking another thread in the list, and switching mode, are first entries
  // too (s7450's note): each opens the conversation it shows at its end.
  page.open('tree', 'th-2');
  await settle();
  assert.strictEqual(view.scrollTop, 900, 'another thread picked while one is open opens at its end');
  view.scrollTop = 0;
  page.open('newest', 'th-1');
  await settle();
  assert.strictEqual(view.scrollTop, 900, 'a mode switch opens at its end too');
  // Back to how this block found the page: tree, th-2 picked.
  page.open('tree', 'th-2');
  await settle();

  // newest: the whole thread list stays (flat, with sessions), and only the newest shows.
  calls.length = 0;
  modeTabs()[1].listeners.click();
  await settle();
  assert.strictEqual(page.state.view, 'newest');
  assert.deepStrictEqual(calls, ['/api/threads/th-3?before=0&limit=20&mark_read=1']);
  assert.strictEqual(view.byClass('thh-tree').length, 0);
  const flat = view.byClass('thh-flat')[0];
  // th-2 is closed and quiet, so newest folds it under the list too
  // (claunch-8aw16.16): the flat list is the open ones.
  assert.deepStrictEqual(flat.byClass('thh-trow').map(r => r.dataset.thread), ['th-3', 'th-1']);
  assert.strictEqual(flat.byClass('thh-badge').length, 1);
  assert.ok(flat.byClass('thh-trow')[0].textContent.includes('newest'));
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-3');
  assert.strictEqual(view.byClass('thh-msg').length, 1);         // one conversation, not every thread's

  // Refresh in newest follows whichever thread is newest now.
  index.threads.unshift(row('th-4', 's1', 'open', '2026-10-15T10:04:00+00:00', 'newer'));
  calls.length = 0;
  view.byClass('thh-controls')[0].children.find(c => c.textContent === 'Refresh').listeners.click();
  await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index', '/api/threads/th-4?before=0&limit=20&mark_read=1']);
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-4');
  // The newest changes back to one read before: the kept conversation is
  // drawn while its read is still out (claunch-m793w.1).
  const th4 = index.threads.shift();
  const unheld = ctx.api;
  let release;
  const held = new Promise(r => { release = r; });
  ctx.api = async url => (url.startsWith('/api/threads/th-') ? held.then(() => unheld(url)) : unheld(url));
  view.byClass('thh-controls')[0].children.find(c => c.textContent === 'Refresh').listeners.click();
  await settle();
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-3', 'kept th-3, read still out');
  assert.ok(view.byClass('thh-detail')[0].textContent.includes('body of th-3'));
  release();
  await settle();
  ctx.api = unheld;
  index.threads.unshift(th4);

  // A row in newest opens that thread IN newest (claunch-8aw16.3): the click
  // used to send the reader to tree (go("tree", t.id)) and newest's target()
  // always drew threads[0], so a pick made in newest could not stay. The
  // user's report was "누르면 다시 이 선택지로 돌아간다"; the committed harness
  // pinned the old behaviour, so this block is the reproduction of what it
  // actually did -- the mode changed under the reader.
  // th-2 is closed, so it is drawn in the folded section (claunch-8aw16.16)
  // -- opened here to press it, and the point of the block is the mode.
  view.byClass('thh-closed-toggle')[0].listeners.click();
  await settle();
  view.byClass('thh-closed-kids')[0].byClass('thh-trow')
    .find(r => r.dataset.thread === 'th-2').listeners.click();
  await settle();
  assert.strictEqual(page.state.view, 'newest', 'the mode stays newest');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2', 'the pressed thread is shown');
  // The badge marks the newest thread, which is no longer the one shown.
  const flatRows = () => view.byClass('thh-flat')[0].byClass('thh-trow');
  assert.deepStrictEqual(flatRows().filter(r => r.byClass('thh-badge').length).map(r => r.dataset.thread),
                         ['th-4']);
  assert.deepStrictEqual(flatRows().filter(r => r.className.includes('active')).map(r => r.dataset.thread),
                         ['th-2'], 'the shown thread is the active row');
  // A refresh that brings a newer thread does not take the pick away.
  index.threads.unshift(row('th-5', 's2', 'open', '2026-10-15T10:05:00+00:00', 'newest now'));
  calls.length = 0;
  view.byClass('thh-controls')[0].children.find(c => c.textContent === 'Refresh').listeners.click();
  await settle();
  // The refresh re-reads the picked thread, not the newer one (a Refresh is a
  // load: the list and the shown conversation).
  assert.deepStrictEqual(calls, ['/api/threads/index', '/api/threads/th-2?before=0&limit=20&mark_read=1']);
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2', 'the pick survives a refresh');
  // The router re-opens the page on the address the click wrote (#/threads/newest/th-2).
  page.stop();
  page.open('newest', 'th-2');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2', 'restored from the address');
  await settle();
  // A fresh open of that address reads the list and still shows the pick --
  // not the thread the list heads with (before this round nothing could be
  // picked here at all, so the address could not carry one).
  assert.ok(page.state.index, 'the list was read for the open');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2', 'still the pick after the list arrived');
  // The newest tab drops newest's pick and follows the newest thread again —
  // and it does NOT take the tree pick with it (s7450's PARENT REVIEW @
  // 5c097404d: while newest cleared `state.selected`, tree X -> newest tab ->
  // tree tab came back as go("tree", "") and X was gone).
  assert.strictEqual(page.state.selected, 'th-2', 'the tree pick is still there');
  modeTabs()[1].listeners.click();
  await settle();
  assert.strictEqual(page.state.selected, 'th-2', 'the newest tab leaves the tree pick alone');
  assert.strictEqual(page.state.newestPick, '', 'and clears only its own pick');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-5');
  // Back through the tree tab: the tree pick is still the thread shown there.
  modeTabs()[0].listeners.click();
  await settle();
  assert.strictEqual(page.state.view, 'tree');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2', 'the tree pick survives the round trip');
  modeTabs()[1].listeners.click();
  await settle();
  // th-5 was only here to make the list move under a pick; the sections below
  // expect th-4 as the newest.
  index.threads.shift();
  // The user's address was …/#/threads/newest?project=default. That query is
  // cut by app.js's parseHash (`h.split("?")[0]`) before the view and id are
  // read, so it never reaches this page or the pick; and `go()` sees the query
  // make the two hashes differ, so the click takes the router path and the
  // address is what carries the pick across the re-open (checked above with a
  // query-less hash, so the same address is read back here).
  ctx.location = { hash: '#/threads/newest?project=default' };
  view.byClass('thh-trow').find(r => r.dataset.thread === 'th-1').listeners.click();
  assert.strictEqual(ctx.location.hash, '#/threads/newest/th-1',
                     'the click writes the pick into the address; the query is not consulted');
  page.open('newest', 'th-1');            // what the router does with that address
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-1', 'read back from the address');
  await settle();
  ctx.location = undefined;

  // The tree view keeps its own pick; the filters are sent to the index.
  page.open('tree', 'th-2');
  await settle();
  assert.strictEqual(page.state.view, 'tree');
  assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-2');
  calls.length = 0;
  const sel = view.byClass('thh-session')[0];
  assert.deepStrictEqual(sel.children.map(o => o.value), ['', 's2', 's1']);
  sel.value = 's1';
  sel.listeners.change();
  await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index?session=s1', '/api/threads/th-2?before=0&limit=20&mark_read=1']);
  // The other sessions stay pickable after the filter narrowed the list.
  assert.deepStrictEqual(view.byClass('thh-group').map(g => g.dataset.session), ['s1']);
  assert.deepStrictEqual(view.byClass('thh-session')[0].children.map(o => o.value), ['', 's2', 's1']);
  assert.strictEqual(view.byClass('thh-session')[0].value, 's1');

  // ---- a closed thread with posts since the close stays in the list ----
  // (claunch-8aw16.16, review finding): every fixture above carries only the
  // quiet closed thread (th-2), so the renderer's 「새 글 N」 chip and the rule
  // that keeps such a thread OUT of the folded section were never exercised
  // on this page. th-n2 took two messages after it was closed; th-n3 is quiet.
  // th-n4 is closed with no count at all (new_posts null, claunch-b4myo): a
  // remote thread whose host never sent its seqs. Unknown is not zero, so it
  // stays in the list too -- folding it would hide posts nobody counted.
  const npRow = (id, extra = {}) =>
    ({ id, session: 's1', title: `title ${id}`, status: 'open',
       updated_at: '2026-10-15T10:06:00+00:00', messages: 1, excerpt: id, ...extra });
  const npIndex = {
    threads: [
      npRow('th-n1'),
      npRow('th-n2', { status: 'closed', new_posts: 2 }),
      npRow('th-n3', { status: 'closed', new_posts: 0 }),
      npRow('th-n4', { status: 'closed', new_posts: null }),
    ],
    sessions: [{ session: 's1', threads: 4, open: 1, updated_at: '2026-10-15T10:06:00+00:00' }],
    all_sessions: [{ session: 's1', threads: 4 }],
    total: 4, truncated: false,
  };
  ctx.api = async url => {
    calls.push(url);
    const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
    const data = url.startsWith('/api/threads/index') ? npIndex
      : m ? { thread: { ...npIndex.threads.find(t => t.id === m[1]) },
              messages: [{ seq: 1, thread: m[1], author: 'user', body: `body of ${m[1]}`,
                           at: '2026-10-15T10:00:00+00:00' }], more: false }
      : { error: 'unexpected ' + url };
    return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
  };
  // stop() first: open() on an already-listed page keeps the index it has,
  // and this block needs the one above.
  page.stop();
  page.open('tree', 'th-n1');
  await settle();
  // This block starts shut and puts the fold back as it found it: a later
  // section reads a folded row and depends on it being open.
  const foldWasOpen = view.byClass('thh-closed-kids').length > 0;
  if (foldWasOpen) {
    view.byClass('thh-closed-toggle')[0].listeners.click();
    await settle();
  }
  assert.deepStrictEqual(view.byClass('thh-closed-toggle').map(b => b.textContent),
                         ['닫힌 쓰레드 1개 펼치기 ▾'],
                         'only the quiet closed thread is folded');
  const treeLive = view.byClass('thh-tree')[0].byClass('thh-trow');
  assert.deepStrictEqual(treeLive.map(r => r.dataset.thread), ['th-n1', 'th-n2', 'th-n4'],
                         'tree: a closed thread with new posts is a list row, and so is one whose count is unknown');
  const np2 = treeLive.find(r => r.dataset.thread === 'th-n2');
  assert.deepStrictEqual(np2.byClass('thh-newposts').map(s => s.textContent), ['새 글 2'],
                         'tree: the row says how many came after the close');
  assert.deepStrictEqual(treeLive.find(r => r.dataset.thread === 'th-n4').byClass('thh-newposts'), [],
                         'tree: an unknown count draws no chip -- it is not a zero and not a number');
  view.byClass('thh-closed-toggle')[0].listeners.click();
  await settle();
  assert.deepStrictEqual(view.byClass('thh-closed-kids')[0].byClass('thh-trow').map(r => r.dataset.thread),
                         ['th-n3'], 'the quiet one is the thread under the fold');
  view.byClass('thh-closed-toggle')[0].listeners.click();
  await settle();
  modeTabs()[1].listeners.click();
  await settle();
  const flatLive = view.byClass('thh-flat')[0].byClass('thh-trow');
  assert.deepStrictEqual(flatLive.map(r => r.dataset.thread), ['th-n1', 'th-n2', 'th-n4'],
                         'newest: the closed thread with new posts stays in the flat list, and the unknown-count one too');
  assert.deepStrictEqual(flatLive.find(r => r.dataset.thread === 'th-n2')
                           .byClass('thh-newposts').map(s => s.textContent),
                         ['새 글 2'], 'newest: the chip is drawn on the flat row too');
  if (foldWasOpen && !view.byClass('thh-closed-kids').length) {
    view.byClass('thh-closed-toggle')[0].listeners.click();
    await settle();
  }

  // feed is the card list again, from the history route.
  page.state.session = '';
  calls.length = 0;
  reply = () => ({ threads: [thread('th-a', 's1', 'open', [['user', 'hello', { id: 'm-1' }]])], total: 1, page: 1, per_page: 20, pages: 1, sessions });
  ctx.api = async url => { calls.push(url); return { ok: true, status: 200, json: async () => reply(url) }; };
  modeTabs()[2].listeners.click();
  await settle();
  assert.deepStrictEqual(calls, ['/api/threads/history?page=1']);
  assert.strictEqual(view.byClass('thh-split').length, 0);
  assert.deepStrictEqual(view.byClass('thh-thread').map(c => c.dataset.thread), ['th-a']);
  // The feed answers where the message is read (claunch-8aw16.8): each card
  // carries the messages' reply actions and ends in its own composer. That is
  // the rule this harness used to pin the other way ("feed stays read-only",
  // claunch-zny1o); the user asked for the reply on this page, in both modes.
  assert.deepStrictEqual(view.byClass('thh-compose').map(c => c.dataset.thread), ['th-a']);
  assert.strictEqual(view.byClass('th-act-reply').length, 1, 'the card offers 답장 on its message');
  // Each message also says where its thread lives: the session page's
  // threads pane at that message, not this page again.
  const paneLink = view.byClass('thh-pane-link')[0];
  assert.ok(paneLink, 'the message links to its session page');
  assert.ok(String(paneLink.href).includes('#/s/s1?pane=threads&item=th-a'),
            `the address names the session and the thread (${paneLink.href})`);
  assert.ok(String(paneLink.href).includes('mid='), 'and the message inside it');

  // Images the user attached stay on the record (claunch-shl2r): an images-only
  // message draws its pictures, each linked to the full one, and no empty body.
  const pic = thread('th-p', 's1', 'open', [['user', '']]);
  pic.messages[0].images = [{ name: 'ab.png', type: 'image/png' }];
  reply = () => ({ threads: [pic], total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.open('feed');
  await settle();
  const pmsg = view.byClass('thh-msg')[0];
  assert.strictEqual(pmsg.byClass('thh-body').length, 0);
  const links = pmsg.byClass('th-image');
  assert.strictEqual(links.length, 1);
  assert.strictEqual(links[0].href, 'api/threads/th-p/images/ab.png');
  assert.strictEqual(links[0].children[0].src, links[0].href);

  // An agent's ask (claunch-etw0s): the read-only pages show the answer
  // state as a chip -- waiting, then the user's answer with its note.
  const askThread = (answer) => ({
    id: 'th-ask', session: 's1', title: 'Landing?', status: 'open',
    updated_at: '2026-10-14T10:00:00+00:00', omitted: 0,
    messages: [{ seq: 1, thread: 'th-ask', author: 'agent', kind: 'ask', body: '이대로 진행?',
                 at: '2026-10-14T10:00:00+00:00',
                 data: { type: 'approve', choices: [], answer } }],
  });
  reply = () => ({ threads: [askThread(null)], total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.open('feed');
  await settle();
  const waiting = view.byClass('thh-msg')[0];
  assert.ok(waiting.byClass('thh-ask-waiting').length === 1
            && waiting.textContent.includes('답변 대기'), 'an unanswered ask says 답변 대기');
  assert.strictEqual(waiting.byClass('thh-answer').length, 0);
  // The buttons the ask is answered with sit on the card itself
  // (claunch-6djkn.2): this page draws 세션 패널과 같은 컨트롤을 붙인다.
  const askBtns = waiting.byClass('th-ask-btn');
  assert.deepStrictEqual(askBtns.map((b) => b.textContent), ['승인', '거절'],
                         'the unanswered ask carries its answers');
  assert.strictEqual(waiting.byClass('th-ask-note').length, 1, 'and its note box');
  assert.strictEqual(waiting.byClass('th-ask-withdraw').length, 1, 'and the way to call it off');
  calls.length = 0;
  askBtns[0].listeners.click();
  // While the answer is out only the pressed button reads 「전송 중…」; the
  // other stays disabled under its name (claunch-5pyem.1).
  const pressedNow = view.byClass('thh-msg')[0].byClass('th-ask-btn');
  assert.deepStrictEqual(pressedNow.map((b) => [b.textContent, b.disabled]),
                         [['전송 중…', true], ['거절', true]],
                         'the pressed button shows the pending state on the card');
  await settle();
  assert.ok(calls.includes('/api/threads/th-ask/asks/1/answer'),
            'the card answers through the same route the pane posts');
  reply = () => ({ threads: [askThread({ decision: 'approve', text: 'go', at: '2026-10-14T10:01:00+00:00' })],
    total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.open('feed');
  await settle();
  const answered = view.byClass('thh-msg')[0];
  assert.ok(answered.byClass('thh-ask-answered').length === 1
            && answered.textContent.includes('사용자 답변 · 승인'), 'the answered ask shows the decision');
  assert.ok(answered.textContent.includes('go') && answered.byClass('thh-answer').length === 1,
            'the answer note lands under the question');
  assert.strictEqual(answered.byClass('th-ask-btn').length, 0,
                     'an answered ask offers nothing more to press');

  // A failed answer on the full page (claunch-5pyem.1 rework): the page reports
  // the failure in its notice, and the note typed before the press stays in
  // the card's box after the page re-reads the thread.
  {
    reply = () => ({ threads: [askThread(null)], total: 1, page: 1, per_page: 20, pages: 1, sessions });
    page.open('feed');
    await settle();
    const openCard = view.byClass('thh-msg')[0];
    const note = openCard.byClass('th-ask-note')[0];
    note.value = 'keep me';
    note.listeners.input();
    const realApi = ctx.api;
    ctx.api = async (url, opts) => {
      if (url === '/api/threads/th-ask/asks/1/answer') {
        return { ok: false, status: 500, json: async () => ({ error: 'answer refused' }) };
      }
      return realApi(url, opts);
    };
    openCard.byClass('th-ask-btn')[0].listeners.click();
    await settle();
    ctx.api = realApi;
    const after = view.byClass('thh-msg')[0].byClass('th-ask-note')[0];
    assert.ok(after, 'the card is still open after a failed answer');
    assert.strictEqual(after.value, 'keep me', 'the note survives a failed answer on the full page');
  }

  // A held 「nudge 끄기」 on the full page (claunch-5pyem.1 rework): the stop
  // posts on its own `nudge:` key, so the card's busy must read that key too
  // or the pressed stop shows no sign while the answers stay pressable.
  {
    const nudgeThread = () => ({
      id: 'th-nudge', session: 's1', title: 'Nudge', status: 'open',
      updated_at: '2026-10-14T10:00:00+00:00', omitted: 0,
      messages: [{ seq: 1, thread: 'th-nudge', author: 'agent', kind: 'ask', body: '계속 알릴까요?',
                   at: '2026-10-14T10:00:00+00:00',
                   data: { type: 'approve', choices: [], answer: null,
                           nudge: { count: 2, next_at: 12, last_at: 11 } } }],
    });
    reply = () => ({ threads: [nudgeThread()], total: 1, page: 1, per_page: 20, pages: 1, sessions });
    page.open('feed');
    await settle();
    const heldCard = view.byClass('thh-msg')[0];
    const realApi = ctx.api;
    let releaseStop = null;
    ctx.api = async (url, opts) => {
      if (url === '/api/threads/th-nudge/asks/1/nudge-stop') {
        await new Promise((r) => { releaseStop = r; });
        return { ok: true, status: 200, json: async () => ({ message: { seq: 1 } }) };
      }
      return realApi(url, opts);
    };
    const stopBtn = heldCard.byClass('th-ask-nudge-stop')[0];
    assert.ok(stopBtn && stopBtn.textContent === 'nudge 끄기', 'the card offers 「nudge 끄기」');
    stopBtn.listeners.click();
    await settle();
    const heldStop = view.byClass('thh-msg')[0].byClass('th-ask-nudge-stop')[0];
    assert.strictEqual(heldStop.textContent, '전송 중…', 'the pressed stop reads 「전송 중…」');
    assert.ok(heldStop.className.split(' ').includes('th-ask-btn-pressed'),
              'and carries the pressed mark');
    assert.deepStrictEqual(view.byClass('th-ask-btn').map((b) => [b.textContent, b.disabled]),
                           [['승인', true], ['거절', true]],
                           'the answers beside a held stop are disabled under their names');
    releaseStop();
    releaseStop = null;
    ctx.api = realApi;
    await settle();
    page.open('feed');
    await settle();
  }

  // An ask the user called off (claunch-c6wtt) is settled on the read-only
  // page too: its chip says which way, and a rediscuss comment shows under it.
  const withdrawnThread = (kind, text, by) => ({
    id: 'th-ask', session: 's1', title: 'Landing?', status: 'open',
    updated_at: '2026-10-14T10:00:00+00:00', omitted: 0,
    messages: [{ seq: 1, thread: 'th-ask', author: 'agent', kind: 'ask', body: '이대로 진행?',
                 at: '2026-10-14T10:00:00+00:00',
                 data: { type: 'approve', choices: [], answer: null,
                         withdrawal: { kind, text, at: '2026-10-14T10:01:00+00:00', by } } }],
  });
  reply = () => ({ threads: [withdrawnThread('rediscuss', '다시 설계해 주세요')],
    total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.open('feed');
  await settle();
  const reworked = view.byClass('thh-msg')[0];
  assert.ok(reworked.byClass('thh-ask-withdrawn').length === 1
            && reworked.textContent.includes('사용자 재논의 요청'), 'a withdrawn ask says so, not 답변 대기');
  assert.ok(reworked.textContent.includes('다시 설계해 주세요'), 'the rediscuss comment lands under it');
  assert.strictEqual(reworked.byClass('thh-ask-waiting').length, 0);
  reply = () => ({ threads: [withdrawnThread('cancel', null)],
    total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.open('feed');
  await settle();
  assert.ok(view.byClass('thh-msg')[0].textContent.includes('사용자 질문 취소'), 'a cancelled ask says so');
  // The asking session's own cancel (claunch-8aw16.14) names the agent and
  // shows its reason where the question was.
  reply = () => ({ threads: [withdrawnThread('cancel', '다른 경로로 답을 얻음', 'agent')],
    total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.open('feed');
  await settle();
  {
    const byAgent = view.byClass('thh-msg')[0];
    assert.ok(byAgent.textContent.includes('에이전트 질문 취소'), 'an agent cancel names the agent');
    assert.ok(!byAgent.textContent.includes('사용자 질문 취소'), 'and does not say the user did it');
    assert.ok(byAgent.textContent.includes('다른 경로로 답을 얻음'), 'its reason lands under it');
  }

  // A read that answers with no thread is an error, not a conversation
  // (claunch-6djkn.2 rework): every reader of `state.detail.thread` assumes a
  // detail has one, so such a body must not be stored. The page says so and
  // draws no conversation from it.
  {
    const bare = { id: 'th-bare', session: 's1', title: 'Bare', status: 'open',
                   updated_at: '2026-10-14T10:00:00+00:00', omitted: 0, messages: [] };
    reply = (url) => (url.startsWith('/api/threads/th-bare?')
      ? {}                                   // a 200 whose body has no thread
      : { threads: [bare], total: 1, page: 1, per_page: 20, pages: 1, sessions });
    page.open('tree', 'th-bare');
    await settle();
    assert.ok(view.byClass('wf-warning').some((n) => n.textContent.includes('returned no thread')),
              'a read with no thread is shown as an error');
    assert.strictEqual(view.byClass('thh-msg').length, 0,
                       'and no conversation is drawn from it');
  }

  // ---- the composer (claunch-1qj0b) ----
  const posts = [];
  let postReply = () => ({ status: 200, data: { delivered: true } });
  let staged = 0;
  const extra = {};   // messages a read serves after a post (per thread)
  ctx.api = async (url, opts = {}) => {
    calls.push(url);
    if (opts.method === 'POST') {
      posts.push({ url, type: opts.headers['Content-Type'], body: opts.body });
      if (url === '/api/threads/images') return { ok: true, status: 200, json: async () => ({ id: `img-${++staged}` }) };
      const r = postReply();
      return { ok: r.status < 400, status: r.status, json: async () => r.data };
    }
    const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
    const data = url.startsWith('/api/threads/index') ? indexFor(url)
      : m ? { ...conversation(m[1]), messages: conversation(m[1]).messages.concat(extra[m[1]] || []) }
        : { error: 'unexpected ' + url };
    return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
  };
  page.open('tree', 'th-1');
  await settle();
  const composer = () => view.byClass('thh-compose')[0];
  const textArea = () => composer().byClass('th-text')[0];
  const sendBtn = () => composer().byClass('th-send')[0];
  assert.strictEqual(composer().dataset.thread, 'th-1');
  assert.strictEqual(textArea().placeholder, 's1에게 보내기');

  // Enter sends the text; the composer empties and the thread is read again.
  textArea().value = '  hello there ';
  textArea().listeners.input();
  let prevented = false;
  calls.length = 0;
  textArea().listeners.keydown({ key: 'Enter', shiftKey: false, preventDefault: () => { prevented = true; } });
  assert.ok(prevented);
  assert.ok(sendBtn().disabled && sendBtn().textContent === '전송 중…');
  await settle();
  assert.deepStrictEqual(posts.map(p => [p.url, p.type]), [['/api/threads/th-1/messages', 'application/json']]);
  assert.deepStrictEqual(JSON.parse(posts[0].body), { text: 'hello there' });
  assert.deepStrictEqual(calls, ['/api/threads/th-1/messages', '/api/threads/th-1?before=0&limit=20&mark_read=1']);
  assert.strictEqual(textArea().value, '');
  assert.ok(!sendBtn().disabled);
  // The answer emptied the composer and the read that follows has not brought
  // the message back yet: it is drawn as a draft bubble and kept client-side,
  // so the window shows the message instead of nothing (claunch-gosgd).
  const drafts = () => view.byClass('thh-draft');
  assert.strictEqual(drafts().length, 1, 'the sent message is drawn as a draft bubble');
  assert.ok(drafts()[0].textContent.includes('hello there'), drafts()[0].textContent);
  assert.ok(drafts()[0].textContent.includes('임시 보관'));
  let kept = JSON.parse(local.get('claunch_threadsent'));
  assert.strictEqual(kept['th-1'].text, 'hello there', 'the draft is kept in localStorage');
  // The read that brings the message back settles it.
  extra['th-1'] = [{ seq: 2, thread: 'th-1', author: 'user', body: 'hello there',
                     at: '2026-10-15T10:01:00+00:00' }];
  page.loadDetail();
  await settle();
  assert.strictEqual(drafts().length, 0, 'the draft goes when the server read shows the message');
  assert.ok(!local.has('claunch_threadsent'), 'and the cached entry is removed');
  delete extra['th-1'];
  // A reload inside that window: the cached draft is drawn again.
  page.state.sent.delete('th-1');
  local.set('claunch_threadsent', JSON.stringify({ 'th-1': { text: 'still out', at: Date.now(), base: 1 } }));
  page.stop();
  page.open('tree', 'th-1');
  await settle();
  assert.strictEqual(drafts().length, 1, 'a reload before the read draws the cached draft');
  assert.ok(drafts()[0].textContent.includes('still out'));
  // An entry past SENT_TTL is forgotten instead of drawn.
  local.set('claunch_threadsent', JSON.stringify({ 'th-1': { text: 'stale', at: Date.now() - 11 * 60 * 1000, base: 1 } }));
  page.state.sent.delete('th-1');
  page.stop();
  page.open('tree', 'th-1');
  await settle();
  assert.strictEqual(drafts().length, 0, 'an expired draft is not drawn');
  assert.ok(!local.has('claunch_threadsent'), 'and the expired entry is removed');
  // Shift+Enter is a new line: nothing is sent.
  textArea().listeners.keydown({ key: 'Enter', shiftKey: true, preventDefault: () => assert.fail('sent') });
  // An empty composer sends nothing.
  posts.length = 0;
  sendBtn().listeners.click();
  await settle();
  assert.strictEqual(posts.length, 0);

  // A pasted screenshot waits under the box; a picked non-image is left out.
  const png = { name: 'shot.png', type: 'image/png' };
  let pasted = false;
  textArea().listeners.paste({ clipboardData: { items: [{ kind: 'file', type: 'image/png', getAsFile: () => png }] },
    preventDefault: () => { pasted = true; } });
  assert.ok(pasted);
  assert.strictEqual(composer().byClass('th-attach-item').length, 1);
  const input = composer().all(c => c.tagName === 'INPUT')[0];
  input.files = [{ name: 'notes.txt', type: 'text/plain' }, { name: 'b.webp', type: '' }];
  input.listeners.change();
  assert.strictEqual(composer().byClass('th-attach-item').length, 2);
  assert.ok(view.byClass('thh-notice')[0].textContent.includes('이미지가 아닌 파일 1개'));
  // × takes one back out.
  composer().byClass('th-attach-drop')[1].listeners.click();
  assert.strictEqual(composer().byClass('th-attach-item').length, 1);

  // A failed post keeps the text and the image for a retry and says why.
  textArea().value = 'see this';
  textArea().listeners.input();
  postReply = () => ({ status: 409, data: { error: 'thread is an operator thread' } });
  sendBtn().listeners.click();
  await settle();
  assert.deepStrictEqual(posts.map(p => [p.url, p.type]),
    [['/api/threads/images', 'image/png'], ['/api/threads/th-1/messages', 'application/json']]);
  assert.strictEqual(posts[0].body, png);
  assert.deepStrictEqual(JSON.parse(posts[1].body), { text: 'see this', images: ['img-1'] });
  assert.strictEqual(textArea().value, 'see this');
  assert.strictEqual(composer().byClass('th-attach-item').length, 1);
  assert.ok(view.byClass('thh-notice')[0].textContent.includes('operator thread'));

  // The retry goes through; a held delivery is said with the thread's session.
  posts.length = 0;
  postReply = () => ({ status: 200, data: { delivered: true, hold: 'draft' } });
  sendBtn().listeners.click();
  await settle();
  assert.deepStrictEqual(JSON.parse(posts[1].body), { text: 'see this', images: ['img-2'] });
  assert.strictEqual(textArea().value, '');
  assert.strictEqual(composer().byClass('th-attach-item').length, 0);
  assert.ok(view.byClass('thh-notice')[0].textContent.includes('s1 터미널 입력창'));

  // An images-only message is a message; the notice belongs to its thread.
  posts.length = 0;
  postReply = () => ({ status: 200, data: { delivered: true } });
  composer().listeners.drop({ dataTransfer: { items: [], files: [png] }, preventDefault() {} });
  sendBtn().listeners.click();
  // A drop while the post is out is not taken (the post sends what it had).
  composer().listeners.drop({ dataTransfer: { items: [], files: [png] }, preventDefault() {} });
  await settle();
  assert.strictEqual(composer().byClass('th-attach-item').length, 0);
  assert.deepStrictEqual(JSON.parse(posts[1].body), { text: '', images: ['img-3'] });
  // newest shows the composer too, for the newest thread.
  page.open('newest');
  await settle();
  assert.strictEqual(composer().dataset.thread, 'th-4');
  assert.strictEqual(textArea().placeholder, 's1에게 보내기');

  // ---- answering one message (claunch-vkkmp.1.1) ----
  // The bubble's 답장 names the message the next post answers; the post carries
  // it as `reply_to` the same way the session's threads pane does.
  {
    const talk = { thread: { ...index.threads.find(t => t.id === 'th-1') }, more: false,
      messages: [
        { id: 'm-aaaa1111', seq: 1, thread: 'th-1', author: 'user', body: 'first question',
          at: '2026-10-15T10:00:00+00:00' },
        { id: 'm-bbbb2222', seq: 2, thread: 'th-1', author: 'agent', body: 'first answer',
          at: '2026-10-15T10:01:00+00:00' },
        // A message without an id cannot be named, so it carries no button.
        { seq: 3, thread: 'th-1', author: 'agent', body: 'unnamed',
          at: '2026-10-15T10:02:00+00:00' },
      ] };
    const rposts = [];
    ctx.api = async (url, opts = {}) => {
      calls.push(url);
      if (opts.method === 'POST') {
        rposts.push({ url, body: JSON.parse(opts.body) });
        const r = postReply();
        return { ok: r.status < 400, status: r.status, json: async () => r.data };
      }
      const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
      const data = url.startsWith('/api/threads/index') ? indexFor(url)
        : m && m[1] === 'th-1' ? talk
          : m ? conversation(m[1]) : { error: 'unexpected ' + url };
      return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
    };
    postReply = () => ({ status: 200, data: { delivered: true } });
    page.open('tree', 'th-1');
    await settle();
    const buttons = () => view.byClass('th-act-reply');
    assert.strictEqual(buttons().length, 2, 'each named message carries 답장');
    assert.ok(buttons()[0].className.split(' ').includes('th-act'),
              "the pane's own button class draws it");
    buttons()[1].listeners.click();
    let chip = composer().byClass('th-reply-chip');
    assert.strictEqual(chip.length, 1, 'picking 답장 puts the chip on the composer');
    assert.strictEqual(chip[0].byClass('th-reply-id')[0].textContent, 'm-bbbb2222');
    assert.ok(chip[0].byClass('th-reply-to')[0].textContent.includes('s1에게 답장'));
    assert.strictEqual(page.state.refocus, '', 'the redraw took the refocus request');
    // × drops the target: the next post answers nobody.
    chip[0].byClass('th-reply-cancel')[0].listeners.click();
    assert.strictEqual(composer().byClass('th-reply-chip').length, 0, '× cancels the reply');
    // Picked again, the post names it and the chip goes once it is in.
    buttons()[0].listeners.click();
    assert.strictEqual(composer().byClass('th-reply-id')[0].textContent, 'm-aaaa1111');
    textArea().value = 'my answer';
    textArea().listeners.input();
    rposts.length = 0;
    sendBtn().listeners.click();
    await settle();
    assert.deepStrictEqual(rposts, [{ url: '/api/threads/th-1/messages',
      body: { text: 'my answer', reply_to: 'm-aaaa1111' } }],
      'the post names the message it answers');
    assert.strictEqual(composer().byClass('th-reply-chip').length, 0,
                       'the chip goes with the answer');
    // A failed post keeps the target, so the retry still answers that message.
    buttons()[1].listeners.click();
    textArea().value = 'again';
    textArea().listeners.input();
    postReply = () => ({ status: 500, data: { error: 'nope' } });
    rposts.length = 0;
    sendBtn().listeners.click();
    await settle();
    assert.deepStrictEqual(rposts.map(p => p.body.reply_to), ['m-bbbb2222']);
    assert.strictEqual(composer().byClass('th-reply-id')[0].textContent, 'm-bbbb2222',
                       'a failed answer keeps its target for the retry');
    assert.strictEqual(textArea().value, 'again');
    postReply = () => ({ status: 200, data: { delivered: true } });
    // The feed stays read-only: its cards carry no 답장.
    page.open('feed');
    await settle();
    assert.strictEqual(view.byClass('th-act-reply').length, 0,
                       'the feed has no composer, so no 답장 button');
    // Back to the list, so the poll section below starts from the same place
    // it always has (a listed view, not the feed).
    page.open('tree', 'th-1');
    await settle();
  }

  // ---- optimistic send (claunch-3higx) ----
  // The bubble goes up before the post is answered: the composer empties and
  // the draft is drawn synchronously, so a daemon under load cannot leave what
  // was sent nowhere on screen. The answer names the message it wrote, and the
  // read that follows settles the bubble by that key -- a same-text message
  // already in the thread does not settle a newer draft.
  {
    const out = [];          // posts still out: {resolve(message), reject(e)}
    const oposts = [];       // every message post the page made
    let serving = [];        // the messages a read answers with
    ctx.api = async (url, opts = {}) => {
      calls.push(url);
      if (opts.method === 'POST') {
        if (url === '/api/threads/images') return { ok: true, status: 200, json: async () => ({ id: 'img-x' }) };
        oposts.push({ url, body: opts.body });
        return new Promise((resolve, reject) => {
          out.push({
            resolve: message => resolve({ ok: true, status: 200, json: async () => ({ delivered: true, message }) }),
            reject,
          });
        });
      }
      const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
      const data = url.startsWith('/api/threads/index') ? indexFor(url)
        : m && m[1] === 'th-1' ? { thread: { ...index.threads.find(t => t.id === 'th-1') }, messages: serving.slice(), more: false }
          : m ? conversation(m[1]) : { error: 'unexpected ' + url };
      return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
    };
    const at = '2026-10-17T10:00:00+00:00';
    const msg = (id, seq, body) => ({ id, seq, thread: 'th-1', author: 'user', body, at });
    const drafts = () => view.byClass('thh-draft');
    const said = body => view.byClass('thh-msg').filter(n => n.textContent.includes(body)).length;
    // A clean thread: an earlier block's post left its draft in the page.
    page.state.sent.clear();
    local.delete('claunch_threadsent');
    page.open('tree', 'th-1');
    await settle();
    serving = [msg('m-base', 1, 'body of th-1')];

    // (1) The bubble is drawn before the post resolves.
    textArea().value = 'first out';
    textArea().listeners.input();
    calls.length = 0;
    sendBtn().listeners.click();
    assert.strictEqual(oposts.length, 1, 'the post went out');
    assert.strictEqual(drafts().length, 1, '(1) the draft bubble is drawn before the post answers');
    assert.ok(drafts()[0].textContent.includes('first out'));
    assert.strictEqual(textArea().value, '', 'the composer empties before the answer');
    assert.ok(sendBtn().disabled && sendBtn().textContent === '전송 중…', '(4) the button says it is out');
    out.shift().resolve(msg('m-first', 2, 'first out'));
    await settle();
    assert.deepStrictEqual(calls, ['/api/threads/th-1/messages', '/api/threads/th-1?before=0&limit=20&mark_read=1'],
      '(4) the post, then the read, in that order');
    assert.strictEqual(drafts().length, 1, 'the bubble stays until the read brings it back');
    // (3) The read that carries the message the post wrote leaves one bubble.
    serving = [msg('m-base', 1, 'body of th-1'), msg('m-first', 2, 'first out')];
    page.loadDetail();
    await settle();
    assert.strictEqual(drafts().length, 0, '(3) the read settles the draft');
    assert.strictEqual(said('first out'), 1, '(3) the message is drawn once, not twice');

    // (3b) Two sends of the same text stay two: the earlier message does not
    // settle the newer draft, because the draft is matched by its own id. The
    // first read is held so the second send starts while only the first dup
    // is on its way to the screen.
    let holdReads = false;
    const heldReads = [];
    const answer = url => {
      const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
      return url.startsWith('/api/threads/index') ? indexFor(url)
        : m && m[1] === 'th-1' ? { thread: { ...index.threads.find(t => t.id === 'th-1') }, messages: serving.slice(), more: false }
          : m ? conversation(m[1]) : { error: 'unexpected ' + url };
    };
    ctx.api = async (url, opts = {}) => {
      calls.push(url);
      if (opts.method === 'POST') {
        if (url === '/api/threads/images') return { ok: true, status: 200, json: async () => ({ id: 'img-x' }) };
        oposts.push({ url, body: opts.body });
        return new Promise((resolve, reject) => {
          out.push({
            resolve: message => resolve({ ok: true, status: 200, json: async () => ({ delivered: true, message }) }),
            reject,
          });
        });
      }
      if (holdReads) {
        return new Promise(resolve => heldReads.push(() =>
          resolve({ ok: true, status: 200, json: async () => answer(url) })));
      }
      const data = answer(url);
      return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
    };
    textArea().value = 'dup';
    textArea().listeners.input();
    sendBtn().listeners.click();
    assert.strictEqual(drafts().length, 1);
    holdReads = true;
    out.shift().resolve(msg('m-dup1', 3, 'dup'));
    await settle();
    assert.strictEqual(drafts().length, 1, 'the first dup waits for the read');
    // The read that follows the first post now carries dup1. A second send of
    // the same text starts before that read lands, and its post is answered
    // before the held read is let through.
    serving = [msg('m-base', 1, 'body of th-1'), msg('m-first', 2, 'first out'), msg('m-dup1', 3, 'dup')];
    textArea().value = 'dup';
    textArea().listeners.input();
    sendBtn().listeners.click();
    assert.strictEqual(drafts().length, 1, 'the second dup draws its own bubble');
    out.shift().resolve(msg('m-dup2', 4, 'dup'));
    await settle();
    assert.strictEqual(drafts().length, 1, 'the held read has not landed');
    holdReads = false;
    heldReads.shift()();
    await settle();
    assert.strictEqual(drafts().length, 1, 'the first read is discarded (a newer one is out)');
    heldReads.shift()();
    await settle();
    assert.strictEqual(drafts().length, 1,
      '(3b) a same-text message already read does not settle the newer draft');
    serving = [msg('m-base', 1, 'body of th-1'), msg('m-first', 2, 'first out'),
               msg('m-dup1', 3, 'dup'), msg('m-dup2', 4, 'dup')];
    page.loadDetail();
    await settle();
    assert.strictEqual(drafts().length, 0);
    assert.strictEqual(said('dup'), 2, '(3b) both sends of the same text are drawn');

    // (2) A rejected post leaves the bubble marked failed, restores the text
    // for a retry, and keeps no draft in storage (a reload must not draw a
    // send that is not on its way).
    textArea().value = 'will fail';
    textArea().listeners.input();
    sendBtn().listeners.click();
    assert.strictEqual(drafts().length, 1);
    out.shift().reject(new Error('daemon 503'));
    await settle();
    const failed = () => view.byClass('thh-draft-failed');
    assert.strictEqual(failed().length, 1, '(2) the bubble stays as a failure');
    assert.ok(failed()[0].textContent.includes('전송 실패'), '(2) the bubble says so');
    assert.ok(failed()[0].textContent.includes('daemon 503'));
    assert.strictEqual(textArea().value, 'will fail', '(2) the text is back for the retry');
    assert.ok(!local.has('claunch_threadsent'), 'a failed draft is not kept in storage');
    // The failed bubble survives leaving the thread and coming back.
    page.open('tree', 'th-2');
    await settle();
    assert.strictEqual(view.byClass('thh-draft').length, 0, 'another thread has no bubble');
    page.open('tree', 'th-1');
    await settle();
    assert.strictEqual(failed().length, 1, 'a failed bubble is drawn again when its thread is reopened');
    // (2) 재전송 reuses that draft: one more post with the same text, still one
    // bubble (not a second draft beside the failed one).
    const posted = oposts.length;
    view.byClass('thh-resend')[0].listeners.click();
    assert.strictEqual(oposts.length, posted + 1, '(2) 재전송 posts the same text');
    assert.deepStrictEqual(JSON.parse(oposts.at(-1).body), { text: 'will fail' });
    assert.strictEqual(drafts().length, 1, 'the failed draft is reused, not duplicated');
    assert.strictEqual(failed().length, 0, 'its failure mark is gone while it is out again');
    serving = [msg('m-base', 1, 'body of th-1'), msg('m-first', 2, 'first out'),
               msg('m-dup1', 3, 'dup'), msg('m-dup2', 4, 'dup'), msg('m-fail', 5, 'will fail')];
    out.shift().resolve(msg('m-fail', 5, 'will fail'));
    await settle();
    assert.strictEqual(drafts().length, 0);
    assert.strictEqual(said('will fail'), 1);

    // An image-only send is drawn before the upload and the post too.
    const png = { name: 'shot.png', type: 'image/png' };
    composer().listeners.drop({ dataTransfer: { items: [], files: [png] }, preventDefault() {} });
    assert.strictEqual(composer().byClass('th-attach-item').length, 1);
    const postsBeforeImage = oposts.length;
    sendBtn().listeners.click();
    assert.strictEqual(drafts().length, 1, 'an image send draws its bubble before the upload');
    assert.ok(drafts()[0].textContent.includes('이미지 1장'), drafts()[0].textContent);
    await settle();
    assert.strictEqual(oposts.length, postsBeforeImage + 1, 'the post follows the upload');
    assert.deepStrictEqual(JSON.parse(oposts.at(-1).body), { text: '', images: ['img-x'] });
    serving = [msg('m-base', 1, 'body of th-1'), msg('m-first', 2, 'first out'), msg('m-dup1', 3, 'dup'),
               msg('m-dup2', 4, 'dup'), msg('m-fail', 5, 'will fail'), msg('m-img', 6, '')];
    out.shift().resolve(msg('m-img', 6, ''));
    await settle();
    assert.strictEqual(drafts().length, 0);
    assert.strictEqual(composer().byClass('th-attach-item').length, 0, 'the attachment goes with the post');
  }

  // ---- auto refresh (claunch-8vofx) ----
  // The poll sends the last answer's stamp back; unchanged is a no-op, a
  // change redraws, and the conversation is read again only when its row moved.
  let stamp = 'S1';
  ctx.api = async url => {
    calls.push(url);
    const since = new URLSearchParams(url.split('?')[1] || '').get('since');
    if (since === stamp) return { ok: true, status: 200, json: async () => ({ unchanged: true, stamp }) };
    const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
    const data = url.startsWith('/api/threads/index') ? JSON.parse(JSON.stringify({ ...indexFor(url), stamp }))
      : url.startsWith('/api/threads/history') ? { ...reply(url), stamp }
        : m ? conversation(m[1]) : { error: 'unexpected ' + url };
    return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
  };
  page.open('tree', 'th-1');
  await settle();
  // The list came from an answer without a stamp: the first poll asks for it whole.
  calls.length = 0;
  await page.poll(); await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index']);
  assert.strictEqual(page.state.stamp, 'S1');
  calls.length = 0;
  let drawn = view.children;
  await page.poll(); await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index?since=S1']);
  assert.strictEqual(view.children, drawn);                       // nothing changed: no redraw
  // A message in the thread shown: the list and that conversation are read.
  index.threads.find(t => t.id === 'th-1').last_seq = 7;
  stamp = 'S2';
  calls.length = 0;
  await page.poll(); await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index?since=S1', '/api/threads/th-1?before=0&limit=20&mark_read=1']);
  assert.notStrictEqual(view.children, drawn);
  assert.strictEqual(page.state.stamp, 'S2');
  // Another thread moved: the list is redrawn, the conversation is not read.
  index.threads.find(t => t.id === 'th-2').excerpt = 'new reply';
  stamp = 'S3';
  calls.length = 0;
  drawn = view.children;
  await page.poll(); await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index?since=S2']);
  assert.ok(view.textContent.includes('new reply'));
  // The stamp moved but the list read the same: no redraw.
  stamp = 'S4';
  drawn = view.children;
  await page.poll(); await settle();
  assert.strictEqual(view.children, drawn);
  // A filter changes what the list is: its first poll asks for it whole.
  page.state.session = 's1';
  calls.length = 0;
  await page.poll(); await settle();
  assert.deepStrictEqual(calls, ['/api/threads/index?session=s1']);
  page.state.session = '';
  // No poll while a post is out.
  page.state.sending.add('th-1');
  calls.length = 0;
  await page.poll();
  assert.deepStrictEqual(calls, []);
  page.state.sending.delete('th-1');
  // feed polls its page the same way.
  reply = () => ({ threads: [thread('th-a', 's1', 'open', [['user', 'hello']])], total: 1, page: 1, per_page: 20, pages: 1, sessions });
  page.open('feed');
  await settle();
  calls.length = 0;
  await page.poll(); await settle();
  assert.deepStrictEqual(calls, [`/api/threads/history?page=1&since=${stamp}`]);
  stamp = 'S5';
  reply = () => ({ threads: [thread('th-a', 's1', 'open', [['user', 'hello'], ['agent', 'fresh']])], total: 1, page: 1, per_page: 20, pages: 1, sessions });
  await page.poll(); await settle();
  assert.ok(view.textContent.includes('fresh'));
  // A closed page does not poll.
  page.stop();
  calls.length = 0;
  await page.poll();
  assert.deepStrictEqual(calls, []);

  // A page carries only each thread's newest messages (claunch-8aw16.4): the
  // card offers the rest behind one button, pressing it reads that one thread,
  // and a poll does not close what the reader opened.
  {
    const preview = () => ({
      threads: [Object.assign(thread('th-p', 's1', 'open', [['user', 'newest one']]), {
        omitted: 30, more: 30, total_messages: 31,
      })],
      total: 1, page: 1, per_page: 20, pages: 1, sessions,
    });
    const whole = () => ({
      thread: thread('th-p', 's1', 'open', []),
      messages: Array.from({length: 31}, (_, i) => ({
        seq: i + 1, thread: 'th-p', author: 's1', body: `old ${i + 1}`,
        at: '2026-10-14T10:00:00+00:00',
      })),
    });
    stamp = 'P1';
    // This block answers the history page and one thread read itself: the
    // harness's default api answers every thread read with its one-message
    // conversation, which is exactly what a card is asked to go beyond.
    const priorApi = ctx.api;
    let pageReply = preview;
    ctx.api = async url => {
      if (url.startsWith('/api/threads/history')) {
        calls.push(url);
        const data = pageReply();
        return { ok: true, status: 200, json: async () => data };
      }
      if (url.startsWith('/api/threads/th-p?')) {
        calls.push(url);
        const data = whole();
        return { ok: true, status: 200, json: async () => data };
      }
      return priorApi(url);
    };
    page.state.page = 1;
    page.open('feed');
    await settle(); await settle();
    let card = view.byClass('thh-thread').find(c => c.dataset.thread === 'th-p');
    assert.ok(card, 'a page of previewed threads draws its card');
    assert.strictEqual(card.byClass('thh-msg').length, 1);      // only what the page carried
    const moreBtn = card.byClass('thh-more');
    assert.strictEqual(moreBtn.length, 1);
    assert.ok(moreBtn[0].textContent.includes('30'));
    calls.length = 0;
    moreBtn[0].listeners.click();
    await settle(); await settle();
    assert.deepStrictEqual(calls, ['/api/threads/th-p?before=0&limit=200']);
    card = view.byClass('thh-thread').find(c => c.dataset.thread === 'th-p');
    assert.strictEqual(card.byClass('thh-msg').length, 31);
    assert.strictEqual(card.byClass('thh-more').length, 0);
    // The poll carries the newest messages again; the opened card keeps all.
    stamp = 'P2';
    await page.poll(); await settle();
    card = view.byClass('thh-thread').find(c => c.dataset.thread === 'th-p');
    assert.strictEqual(card.byClass('thh-msg').length, 31);
    assert.strictEqual(card.byClass('thh-more').length, 0);
    // Older than one thread read returns (the ceiling is 200): the note says
    // where they are, and there is no button to press.
    stamp = 'P3';
    pageReply = () => ({
      threads: [Object.assign(thread('th-q', 's1', 'open', [['user', 'x']]), {
        omitted: 400, more: 0, total_messages: 401,
      })],
      total: 1, page: 1, per_page: 20, pages: 1, sessions,
    });
    page.state.page = 1;
    page.load();
    await settle(); await settle();
    const ceiling = view.byClass('thh-thread').find(c => c.dataset.thread === 'th-q');
    assert.strictEqual(ceiling.byClass('thh-more').length, 0);
    assert.ok(ceiling.textContent.includes('400 older message(s) not shown'));
    ctx.api = priorApi;
    page.stop();
  }

  // Guest marks (claunch-br084): with two guests each guest's message carries
  // its own numbered mark, the same numbers the session's pane draws; a thread
  // with one guest keeps the plain bubble.
  {
    const twoGuests = Object.assign(thread('th-g2', 's1', 'open', []), {
      guests: [{session: 's2', invited_by: 'user'}, {session: 's3', invited_by: 's2'}],
      messages: [
        {seq: 1, thread: 'th-g2', author: 'guest', guest: 's2', body: 'from s2', at: '2026-10-14T10:00:00+00:00'},
        {seq: 2, thread: 'th-g2', author: 'guest', guest: 's3', body: 'from s3', at: '2026-10-14T10:00:01+00:00'},
      ],
    });
    stamp = 'S6';
    reply = () => ({threads: [twoGuests], total: 1, page: 1, per_page: 20, pages: 1, sessions});
    page.open('feed');
    await settle();
    const marks = view.byClass('thh-thread')[0].byClass('th-guest-mark');
    assert.deepStrictEqual(marks.map(m => m.textContent), ['1', '2']);
    assert.ok(marks[0].className.includes('th-guest-mark-1'));
    assert.ok(marks[1].className.includes('th-guest-mark-2'), 'the second guest reads differently');
    const oneGuest = Object.assign(thread('th-g1', 's1', 'open', []), {
      guests: [{session: 's2', invited_by: 'user'}],
      messages: [{seq: 1, thread: 'th-g1', author: 'guest', guest: 's2', body: 'only me', at: '2026-10-14T10:00:00+00:00'}],
    });
    stamp = 'S7';
    reply = () => ({threads: [oneGuest], total: 1, page: 1, per_page: 20, pages: 1, sessions});
    await page.poll(); await settle();
    assert.strictEqual(view.byClass('th-guest-mark').length, 0, 'one guest is already unambiguous');
    assert.ok(view.textContent.includes('(guest)'), 'the name is still shown');
  }

  // A parent's gate card names the waiting child on its chip, the same as the
  // threads pane's (claunch-sfyz8).
  {
    const card = Object.assign(thread('th-cg', 's1', 'open', []), {
      messages: [{seq: 1, thread: 'th-cg', author: 'agent', kind: 'ask',
                  body: '**kid** · **pickme** — which?', at: '2026-10-14T10:00:00+00:00',
                  data: {type: 'choice', choices: ['a', 'b'], answer: {},
                         gate: {kind: 'choice', scope: 'kid@d', child: 'kid',
                                instance: 'pickme', label: 'pickme', state: 'open'}}}],
    });
    stamp = 'S8';
    reply = () => ({threads: [card], total: 1, page: 1, per_page: 20, pages: 1, sessions});
    page.open('feed');
    await settle();
    const chip = view.byClass('thh-ask-gate')[0];
    assert.ok(chip && chip.textContent.includes('kid'),
              "a child's gate names the waiting child on the history chip");
  }

  // A gate card folds here too, and one fold state covers both surfaces
  // (claunch-jljmw): this page writes the same localStorage entry the
  // session's threads pane does, so a card one surface folded comes back
  // folded on the other.
  {
    const gcard = Object.assign(thread('th-gf', 's1', 'open', []), {
      messages: [{seq: 1, id: 'm-cccc3333', thread: 'th-gf', author: 'agent',
                  kind: 'ask', body: '**a** — approve?',
                  at: '2026-10-14T10:00:00+00:00',
                  data: {type: 'approve', answer: {decision: 'approve', text: null,
                                                   at: '2026-10-14T10:00:02+00:00'},
                         gate: {kind: 'ask', scope: 's1@d', label: 'a', prompt: 'approve?',
                                options: [{name: 'approve'}, {name: 'decline'}],
                                unavailable: [], state: 'answered', result: null}}}],
    });
    stamp = 'S9';
    reply = () => ({threads: [gcard], total: 1, page: 1, per_page: 20, pages: 1, sessions});
    local.delete('claunch_gatefold');
    page.open('feed');
    await settle();
    const folded = view.byClass('thh-agent')[0];
    assert.ok(folded, 'the answered gate is drawn');
    assert.ok(folded.classList.contains('folded'),
              'an answered gate arrives folded on this page too');
    const ftog = view.byClass('thh-ask-foldtoggle')[0];
    assert.ok(ftog, 'the card carries its fold toggle');
    assert.strictEqual(ftog.textContent, '▸ 자세히', 'the label names the next press');
    ftog.listeners.click({stopPropagation() {}});
    assert.ok(!folded.classList.contains('folded'), 'the press opens the card');
    const kept = local.get('claunch_gatefold');
    assert.ok(kept, "the press is written to the threads pane's own key");
    assert.strictEqual(JSON.parse(kept)['m-cccc3333'], 'open',
                       "the press is kept in the threads pane's own key");

    // the other surface's press decides here: one entry, one fold state
    local.set('claunch_gatefold', JSON.stringify({'m-cccc3333': 'folded'}));
    page.open('feed');
    await settle();
    assert.ok(view.byClass('thh-agent')[0].classList.contains('folded'),
              "a card the pane folded comes back folded on this page");

    // a gate the run still waits on opens whole
    local.delete('claunch_gatefold');
    gcard.messages[0].data.answer = {};
    gcard.messages[0].data.gate.state = 'open';
    stamp = 'S10';
    page.open('feed');
    await settle();
    assert.ok(!view.byClass('thh-agent')[0].classList.contains('folded'),
              'a waiting gate is not folded away from the reader');

    // the kept entry is what folds a *waiting* card: a case whose default is
    // "open" is the only one where reading the entry by id shows. Without it
    // a page that ignored the entry would still fold every answered card and
    // look right.
    local.set('claunch_gatefold', JSON.stringify({'m-cccc3333': 'folded'}));
    stamp = 'S11';
    page.open('feed');
    await settle();
    assert.ok(view.byClass('thh-agent')[0].classList.contains('folded'),
              "the reader's kept fold decides even a card that would open whole");
  }

  // ---- starting a new thread from a message (claunch-vkkmp.1.1.1) ----
  {
    // This page has no new-thread form of its own: the button beside 답장
    // hands the quote to the session's threads pane and moves the address
    // there, and it posts nothing -- the thread is written when the user
    // presses 시작 on that form.
    const qt = { id: 'th-q', session: 's1', title: '무게중심', status: 'open',
                 updated_at: '2026-10-14T10:00:00+00:00', omitted: 0,
                 quote: { thread: 'th-0', id: 'm-11110000', author: 'agent', who: 's2',
                          at: '2026-10-14T09:00:00+00:00', text: '여기서 시작합니다' },
                 messages: [{ seq: 1, thread: 'th-q', id: 'm-22220000', author: 'agent',
                              body: '새 쓰레드의 첫 말', at: '2026-10-14T10:00:00+00:00' }] };
    const qindex = { threads: [qt], sessions: [{ session: 's1', threads: 1 }],
                     total: 1, page: 1, per_page: 20, pages: 1 };
    const qcalls = [];
    const posts = [];
    ctx.api = async (url, opts = {}) => {
      qcalls.push([opts.method || 'GET', url]);
      if (opts.method === 'POST') posts.push([url, opts.body]);
      const m = url.match(/^\/api\/threads\/(th-[^?]+)(\?[^?]*)?$/);
      const data = url.startsWith('/api/threads/index') ? qindex
        : m ? { thread: { ...qt }, messages: qt.messages.slice(), more: false }
          : { error: 'unexpected ' + url };
      return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
    };
    ctx.location = { hash: '' };
    page.open('tree', 'th-q');
    await settle();
    const acts = view.byClass('th-reply-actions')[0];
    assert.ok(acts, 'the shown thread offers its message actions');
    const buttons = acts.children.map(c => c.textContent);
    assert.deepStrictEqual(buttons, ['답장', '인용해서 새 쓰레드로 시작'],
                           'the quote button stands beside 답장');
    qcalls.length = 0;
    acts.byClass('th-act-quote')[0].listeners.click();
    await settle();
    assert.strictEqual(posts.length, 0, 'the button posts nothing -- the thread waits for 시작');
    assert.strictEqual(ctx.location.hash, '#/s/s1',
                       'the address moves to the session whose pane holds the form');
    assert.strictEqual(qcalls.length, 0, 'and the click asks the server nothing');
    // The thread the daemon says came from a message draws it above the
    // conversation, not on a bubble.
    const from = view.byClass('th-quote-from')[0];
    assert.ok(from, 'a thread started from a message draws where it came from');
    assert.ok(from.textContent.includes('이 메시지에서 시작됨') && from.textContent.includes('m-11110000')
              && from.textContent.includes('여기서 시작합니다'),
              'the box names the id and what it said: ' + from.textContent);
  }

  // Paging (claunch-jfb6u): the list panel draws a page at a time and the
  // conversation is read from its end, one page of it, walked back by the
  // button above it.
  {
    const rows = [];
    for (let i = 0; i < 45; i++) {
      rows.push({ id: `th-pg${i}`, session: 's1', title: `PG${i}`, status: 'open',
                  last_seq: 0, updated_at: '2026-10-15T10:00:00+00:00', excerpt: '' });
    }
    const msgs = [];
    for (let i = 1; i <= 50; i++) msgs.push({ seq: i, thread: 'th-pg0', author: 'user', body: `p${i}`,
                                              at: '2026-10-15T10:00:00+00:00' });
    const pgIndex = { threads: rows, sessions: [{ session: 's1', threads: rows.length, open: rows.length,
                                                  updated_at: '2026-10-15T10:00:00+00:00' }],
                      all_sessions: [{ session: 's1', threads: rows.length }], total: rows.length,
                      truncated: false, stamp: 'PG' };
    const pgCalls = [];
    ctx.api = async url => {
      pgCalls.push(url);
      let data = { error: 'unexpected ' + url };
      if (url.startsWith('/api/threads/index')) data = pgIndex;
      else if (/^\/api\/threads\/th-pg0\?/.test(url)) {
        const before = Number((/before=(\d+)/.exec(url) || [0, 0])[1]);
        const limit = Number((/limit=(\d+)/.exec(url) || [0, 20])[1]);
        const pool = before ? msgs.filter(m => m.seq < before) : msgs;
        data = { thread: { ...rows[0] }, messages: pool.slice(-limit), has_older: pool.length > limit };
      } else if (/^\/api\/threads\/th-pg\d+\?/.test(url)) {
        data = { thread: { ...rows.find(r => url.includes(r.id)) }, messages: [], has_older: false };
      }
      return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
    };
    page.state.listShown = 0; page.state.listScroll = 0;
    ctx.location = { hash: '' };
    page.stop();               // a fresh open reads the list again, not the one already held
    page.state.index = null;
    page.open('tree', 'th-pg0');
    await settle();
    assert.strictEqual(view.byClass('thh-trow').length, 20, 'the list panel draws one page of rows');
    const head = view.byClass('thh-head')[0];
    assert.ok(head, 'the picked thread is drawn whatever its place in the list');
    // The conversation shown is its last page, and the page before it is a button.
    assert.strictEqual(view.byClass('thh-msg').length, 20, 'twenty messages, the newest page');
    const older = view.byClass('thh-older')[0];
    assert.ok(older, 'the page before it is offered');
    // It sits above the messages (claunch-6djkn.2): the sort is oldest first,
    // so the page it loads lands at the top -- the same place the session's
    // threads pane puts its own button.
    const detailBox = view.byClass('thh-detail')[0];
    const msgsBox = detailBox.byClass('thh-msgs')[0];
    assert.ok(detailBox.children.indexOf(older) < detailBox.children.indexOf(msgsBox),
              'the older-page button is drawn above the conversation, not under it');
    pgCalls.length = 0;
    older.listeners.click();
    await settle();
    assert.deepStrictEqual(pgCalls.filter(u => u.startsWith('/api/threads/th-pg0?')),
                           ['/api/threads/th-pg0?before=31&limit=20&mark_read=1'],
                           'the older page is read from the top held');
    assert.strictEqual(view.byClass('thh-msg').length, 40, 'and drawn above what was held');
    assert.ok(view.byClass('thh-msg')[0].textContent.includes('p1'),
              'the older page sits first, the sort unchanged');
  }

  // A thread with unanswered asks (claunch-8a47v): its list row and its
  // conversation header say how many wait, and a press on the mark reads the
  // pages above the one shown until the waiting card is in them.
  {
    const expectSeq = 12;
    const seats = [
      { id: 'th-ask2', session: 's1', title: 'ASK', status: 'open', last_seq: 40,
        updated_at: '2026-10-17T10:00:00+00:00', excerpt: 'latest', messages: 40,
        open_asks: 2, open_ask_seq: expectSeq, open_ask_id: 'm-ask0012' },
      { id: 'th-plain2', session: 's1', title: 'PLAIN', status: 'open', last_seq: 3,
        updated_at: '2026-10-17T09:00:00+00:00', excerpt: 'plain', messages: 3,
        open_asks: 0, open_ask_seq: null, open_ask_id: null },
    ];
    const msgs = [];
    for (let i = 1; i <= 40; i++) {
      msgs.push(i === expectSeq
        ? { seq: i, thread: 'th-ask2', author: 'agent', kind: 'ask', body: 'answer me',
            at: '2026-10-17T10:00:00+00:00', id: 'm-ask0012',
            data: { type: 'approve', choices: [], answer: null } }
        : { seq: i, thread: 'th-ask2', author: 'user', body: `p${i}`,
            at: '2026-10-17T10:00:00+00:00' });
    }
    const aIndex = { threads: seats,
                     sessions: [{ session: 's1', threads: 2, open: 2,
                                  updated_at: '2026-10-17T10:00:00+00:00' }],
                     all_sessions: [{ session: 's1', threads: 2 }], total: 2, truncated: false };
    ctx.api = async url => {
      let data = { error: 'unexpected ' + url };
      if (url.startsWith('/api/threads/index')) data = aIndex;
      else if (/^\/api\/threads\/th-ask2\?/.test(url)) {
        const before = Number((/before=(\d+)/.exec(url) || [0, 0])[1]);
        const limit = Number((/limit=(\d+)/.exec(url) || [0, 20])[1]);
        const pool = before ? msgs.filter(m => m.seq < before) : msgs;
        data = { thread: { ...seats[0] }, messages: pool.slice(-limit), has_older: pool.length > limit };
      } else if (/^\/api\/threads\/th-plain2\?/.test(url)) {
        data = { thread: { ...seats[1] }, messages: [], has_older: false };
      }
      calls.push(url);
      return { ok: !data.error, status: data.error ? 404 : 200, json: async () => data };
    };
    page.stop();
    page.state.index = null;
    page.state.detail = null;
    page.state.listShown = 0;
    page.state.listScroll = 0;
    page.open('tree');
    await settle();
    const askRow = view.byClass('thh-trow').find(r => r.dataset.thread === 'th-ask2');
    const plainRow = view.byClass('thh-trow').find(r => r.dataset.thread === 'th-plain2');
    const chip = askRow.byClass('thh-ask-open')[0];
    assert.ok(chip, 'a thread with an unanswered ask says so on its row');
    assert.ok(chip.textContent.includes('답변 대기 2'));
    assert.strictEqual(plainRow.byClass('thh-ask-open').length, 0);
    calls.length = 0;
    chip.listeners.click({ stopPropagation() {}, preventDefault() {} });
    for (let i = 0; i < 20; i++) await tick();
    assert.strictEqual(view.byClass('thh-detail')[0].dataset.thread, 'th-ask2');
    assert.ok(calls.some(u => u.includes('before=21')),
              'the pages above the shown one are read until the ask is in them');
    const drew = view.byClass('thh-detail')[0].byClass('thh-msg')
      .find(m => Number(m.dataset.seq) === expectSeq);
    assert.ok(drew, 'the waiting card is drawn');
    assert.ok(drew.textContent.includes('answer me'));
    assert.strictEqual(view.byClass('thh-detail')[0].byClass('thh-ask-open').length, 1,
                       'the conversation header says it too');
    // The jump moved the hash, so the dashboard's router opens the page again
    // (app.js calls ThreadsHistoryPage.open) -- exactly the re-entry that used
    // to throw the older pages away. The card must survive it (claunch-8a47v).
    const before = view.byClass('thh-detail')[0].byClass('thh-msg').length;
    calls.length = 0;
    page.open('tree', 'th-ask2');
    for (let i = 0; i < 10; i++) await tick();
    const after = view.byClass('thh-detail')[0].byClass('thh-msg');
    assert.strictEqual(after.length, before, 'the router re-open keeps the pages the jump read');
    assert.ok(after.find(m => Number(m.dataset.seq) === expectSeq),
              'the waiting card is still on screen after the router re-open');
    assert.ok(calls.some(u => u.includes('th-ask2?before=0')),
              'the re-open did read the newest page again');
  }

  // ---- an address that names a message scrolls to that message
  // (claunch-6t2m1.1.1) ----
  // The fourth segment of #/threads/tree/<th>/<m-id> is the message a reader
  // followed a reference to. The conversation is read from its end, so the
  // named message is often on a page above the first one: the page reads up
  // until it holds the message, then scrolls to that bubble and marks it.
  {
    const th9 = { ...index.threads[0], id: 'th-9', session: 's1', title: 'nine' };
    const bubble = (n, mid) => ({ id: mid, seq: n, thread: 'th-9', author: 'agent',
      body: `message ${n}`, at: '2026-10-15T10:00:00+00:00' });
    // Two pages, newest first as /api/threads reads them, and the second read
    // asks for what is older than the shown page's oldest seq (6).
    const olderThan5 = { thread: th9, has_older: false, more: false,
      messages: [bubble(4, 'm-4eee4444'), bubble(3, 'm-3fff3333')] };
    const newest = { thread: th9, has_older: true, more: false,
      messages: [bubble(6, 'm-6ccc6666'), bubble(5, 'm-5ddd5555')] };
    ctx.api = async url => {
      calls.push(url);
      const m = url.match(/^\/api\/threads\/(th-[^?]+)\?(.*)$/);
      if (url.startsWith('/api/threads/index')) {
        const data = { ...indexFor(url), threads: [th9, ...index.threads] };
        return { ok: true, status: 200, json: async () => data };
      }
      if (m && m[1] === 'th-9') {
        const before = new URLSearchParams(m[2]).get('before');
        const data = before === '0' ? newest : olderThan5;
        return { ok: true, status: 200, json: async () => data };
      }
      return { ok: false, status: 404, json: async () => ({ error: 'unexpected ' + url }) };
    };
    // The scroll needs the conversation box, which the shared stub has no
    // selector for; it is installed for this block only.
    ctx.document.querySelector = sel => (sel === '.thh-detail .thh-msgs'
      ? (view.byClass('thh-msgs')[0] || null) : null);

    // A message one page up: the jump reads that page, then scrolls to it.
    calls.length = 0;
    page.open('tree', 'th-9', 'm-3fff3333');
    for (let i = 0; i < 20; i++) await tick();
    assert.ok(calls.some(u => u.includes('th-9?before=6')),
              'the pages above the shown one are read until the message is in them');
    // Fields, not the object: the page builds it inside the vm realm, whose
    // Object.prototype is not this file's.
    assert.strictEqual(page.state.jump && page.state.jump.id, 'th-9');
    assert.strictEqual(page.state.jump && page.state.jump.mid, 'm-3fff3333');
    assert.strictEqual(page.state.jumpMiss, '', 'a message the read reached is not a miss');
    const hit = view.byClass('thh-msg').find(b => b.dataset.mid === 'm-3fff3333');
    assert.ok(hit, 'the named message is drawn');
    assert.strictEqual(hit.scrolled, 1, '…and the page scrolled to it');
    assert.ok(hit.classList.contains('th-jump-hit'), '…marking it for a moment');

    // The address without a message segment opens the conversation as it
    // always did -- no jump, no extra reads, no note.
    calls.length = 0;
    page.open('tree', 'th-9');
    for (let i = 0; i < 10; i++) await tick();
    assert.strictEqual(page.state.jump, null, 'a three-segment address names no message');
    assert.ok(!calls.some(u => u.includes('before=6')), '…so nothing older is read for a jump');
    assert.strictEqual(view.byClass('thh-jump-miss').length, 0, '…and no miss note is drawn');

    // A message the thread's read range cannot reach: every page is read, the
    // reader is told once instead of being left at the top.
    calls.length = 0;
    page.open('tree', 'th-9', 'M-DEADBEEF');
    for (let i = 0; i < 20; i++) await tick();
    assert.strictEqual(page.state.jumpMiss, 'm-deadbeef',
                     'an unreachable message is recorded lower-cased, as the address spells it');
    const note = view.byClass('thh-jump-miss');
    assert.strictEqual(note.length, 1, 'the page says the message is not in the pages it read');
    assert.ok(note[0].textContent.includes('m-deadbeef'), '…naming the message it could not reach');
    assert.ok(!note[0].textContent.includes('이전 메시지 더 보기'),
              '…without pointing at an older-messages button when every page was already read');
    assert.ok(note[0].textContent.includes('다른 스레드'),
              '…saying the message may belong to another thread');
    delete ctx.document.querySelector;
  }

  // An unknown mode falls back to tree.
  page.open('nope');
  assert.strictEqual(page.state.view, 'tree');
  page.stop();
  console.log('ok');
  clearTimeout(watchdog);
})().catch(e => { console.error(e); process.exit(1); });
