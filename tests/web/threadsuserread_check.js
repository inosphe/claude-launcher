/* What the person has not read (claunch-8aw16.6): the All-threads page marks
   the threads the store says hold unread messages, marks the unread messages
   inside a conversation, and can show only those threads; the session's
   threads pane takes its unseen dot from the same server value instead of
   localStorage.

   What has to hold:
     unseen   -- a thread counts as unseen when the store's `user_unread` is
                 above zero, whatever this browser remembers; a thread from an
                 older daemon (no `user_unread` on the row) still falls back to
                 the last message and this browser's own read position.
     marks    -- a list row with unread messages carries `thh-unread` and says
                 how many, a row with none carries neither, and inside the
                 conversation the rows past the thread's stored `user_read`
                 are marked `thh-unreadmsg` while the person's own messages
                 never are.
     filter   -- 「안 읽은 것만」 redraws the list with only those threads and
                 asks the daemon for nothing (the count rode the same answer),
                 and a store with nothing unread says so instead of an empty
                 panel.
     hidden   -- a detail read without `mark_read` (the tab is hidden) marks
                 nothing on the server, and the row keeps the count the answer
                 carried. The page never writes 0 over a count it was not told
                 to clear: one screen saying "read" in the row and "unread" in
                 the conversation is how the two sides stop trusting each
                 other.
     reopen   -- the pinned position is per open: a poll of one open does not
                 move it, but opening the same thread again takes the position
                 its own first answer names.
   The store's own side -- that the count is the stored read position and
   nothing else -- is tests/test_threads_store.py's test_t16b, and that the
   answer says where a marking read started is test_t16c.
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
  api: async url => { calls.push(url); return { ok: true, status: 200, json: async () => reply(url) }; },
});
ctx.globalThis = ctx;
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-pane.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../src/claude_launcher/web/static/threads-history.js'), 'utf8'), ctx);
const pane = ctx.ThreadsPane;
const page = ctx.ThreadsHistoryPage;
const tick = () => new Promise(r => setImmediate(r));

const msg = (seq, author, body) => ({ seq, id: `m${seq}`, thread: 'th-a', author, body,
                                      at: '2026-11-26T10:00:00+00:00' });
const row = (id, session, { userRead, userUnread, lastSeq = 4 }) => ({
  id, session, title: `title ${id}`, status: 'open', updated_at: '2026-11-26T10:00:00+00:00',
  last_seq: lastSeq, agent_read: lastSeq, user_read: userRead, user_unread: userUnread,
  agent_unread: 0, open_asks: 0, open_ask_seq: null, open_ask_id: null,
  messages: lastSeq, excerpt: 'last line', last: null,
});
const index = (threads, stamp = 's1') => ({
  threads, total: threads.length, truncated: false, stamp,
  sessions: [...new Set(threads.map(t => t.session))].map(session => ({
    session, threads: threads.filter(t => t.session === session).length, open: 1,
    updated_at: '2026-11-26T10:00:00+00:00',
  })),
  all_sessions: [...new Set(threads.map(t => t.session))].map(session => ({ session, threads: 1 })),
});

(async () => {
  // --- unseen: the server's count is the dot, with the old answer as fallback.
  assert.deepStrictEqual([...pane.unseen([{ id: 'a', user_unread: 2 }, { id: 'b', user_unread: 0 }])], ['a'],
                         'a row with unread messages is unseen, a row with none is not');
  assert.deepStrictEqual([...pane.unseen([{ id: 'c', last: { author: 'agent' }, last_seq: 3 }], { c: 3 })], [],
                         'an older daemon (no user_unread) still reads this browser\'s position');
  assert.deepStrictEqual([...pane.unseen([{ id: 'c', last: { author: 'agent' }, last_seq: 3 }], {})], ['c'],
                         'and marks what is past it');

  // --- the list marks, the conversation marks, and the filter draws fewer rows.
  const threads = [
    row('th-a', 's1', { userRead: 1, userUnread: 2 }),
    row('th-b', 's2', { userRead: 4, userUnread: 0 }),
    row('th-c', 's1', { userRead: 0, userUnread: 1 }),
  ];
  const conversation = [msg(1, 'user', '내 말'), msg(2, 'agent', 'answer'),
                        msg(3, 'agent', 'and this'), msg(4, 'user', 'mine too')];
  // The shape the daemon really answers with: the read that marks the thread
  // moves the cursor to the last message it returned, and says where the
  // person stood before (`user_read_before`). A later read of the same thread
  // -- the page's poll -- answers the moved cursor and nothing new to mark.
  let cursor = 4, before = 1;
  reply = (url) => {
    if (String(url).startsWith('/api/threads/index')) return index(threads);
    return {
      thread: { ...threads[0], user_read: cursor, user_read_before: before, user_unread: 0,
                messages: conversation, omitted: 0, more: 0 },
      messages: conversation,
    };
  };
  page.open('tree', 'th-a');
  await tick(); await tick(); await tick();

  const rows = view.byClass('thh-trow');
  const byId = id => rows.find(r => r.dataset.thread === id);
  assert.ok(byId('th-c').className.includes('thh-unread'), 'one unread message is enough');
  assert.ok(!byId('th-b').className.includes('thh-unread'), 'a read thread is not marked');
  const badge = byId('th-c').byClass('thh-unreadn')[0];
  assert.ok(badge && badge.textContent.includes('1'), 'the row says how many are unread');
  // th-a was opened, so its read answer cleared the row (the reader should not
  // wait a poll to see the mark go); th-c was not opened and keeps its mark.
  assert.ok(!byId('th-a').className.includes('thh-unread'), 'opening a thread clears its row');

  let bubbles = view.byClass('thh-msg');
  let marked = bubbles.filter(b => b.className.includes('thh-unreadmsg')).map(b => Number(b.dataset.seq));
  assert.deepStrictEqual(marked, [2, 3],
                         'the messages past the position the visit opened at are marked, and the person\'s own are not');

  // A poll reads the same conversation again: its answer carries the moved
  // cursor, and the marks must stay (the pinned position, not the cursor, is
  // what they are drawn from). The read goes through the page's own detail
  // read, not through open() -- an open is a new visit and stands a new pin.
  cursor = 5; before = 4;
  await page.loadDetail();
  await tick(); await tick();
  bubbles = view.byClass('thh-msg');
  marked = bubbles.filter(b => b.className.includes('thh-unreadmsg')).map(b => Number(b.dataset.seq));
  assert.deepStrictEqual(marked, [2, 3], 'a poll after the read does not take the marks away');

  const asked = calls.length;
  const toggle = view.byClass('thh-unreadonly')[0];
  assert.ok(toggle, 'the list offers 「안 읽은 것만」');
  toggle.click();
  await tick();
  assert.strictEqual(calls.length, asked, 'the filter redraws; it asks the daemon for nothing');
  const after = view.byClass('thh-trow').map(r => r.dataset.thread);
  assert.deepStrictEqual(after, ['th-c'], 'only the threads still holding unread messages are drawn');
  // The filter stays on for the last case (a store with nothing unread).

  // --- nothing unread: the panel says so instead of drawing an empty list.
  // Switching between tree and newest keeps the list the page already has
  // (only the right side is read again), so leaving the mode and coming back
  // is what asks the daemon for a fresh list -- and a new stamp, because an
  // unchanged one is the store saying nothing moved.
  const detailOf = reply;
  reply = (url) => {
    const u = String(url);
    if (u.startsWith('/api/threads/history')) {
      return { threads: [], total: 0, page: 1, per_page: 20, pages: 1, sessions: [] };
    }
    if (u.startsWith('/api/threads/index')) return index([row('th-b', 's2', { userRead: 4, userUnread: 0 })], 's2');
    return detailOf(url);
  };
  const keeping = calls.length;
  page.open('feed');
  await tick();
  page.open('tree', 'th-b');
  await tick(); await tick();
  const only = view.byClass('thh-unreadonly')[0];
  assert.ok(view.textContent.includes('안 읽은 쓰레드가 없습니다'), 'a store with nothing unread says so');
  assert.ok(only, 'the toggle stays so the reader can come back');
  assert.ok(calls.length > keeping, 'the page still reads its answer');
  // Leave the filter off for what follows: those cases are about the row's
  // own mark, and a row filtered out of the list cannot be read.
  view.byClass('thh-unreadonly')[0].click();
  await tick();

  // --- a hidden tab reads without marking, so the row keeps its badge.
  // (The detail answer says what the server holds; the page must not write 0
  // over a count it was never told to clear. claunch-8aw16.6, rework 2.)
  const hiddenFrom = calls.length;
  const hiddenThread = row('th-h', 's3', { userRead: 0, userUnread: 3 });
  const threeUnread = [msg(1, 'agent', 'one'), msg(2, 'agent', 'two'), msg(3, 'agent', 'three')];
  const plainList = (threads, stamp) => {
    const doc = index(threads, stamp);
    return { ...doc, sessions: doc.sessions, all_sessions: doc.all_sessions };
  };
  reply = (url) => {
    const u = String(url);
    if (u.startsWith('/api/threads/index')) return plainList([hiddenThread], 's10');
    if (u.startsWith('/api/threads/history')) {
      return { threads: [], total: 0, page: 1, per_page: 20, pages: 1, sessions: [] };
    }
    // The marked read (the tab is shown again, so the page asks with
    // `mark_read`): the cursor moves to the end and nothing is left unread.
    if (u.includes('mark_read')) {
      return {
        thread: { ...hiddenThread, user_read: 3, user_read_before: 0, user_unread: 0,
                  messages: threeUnread, omitted: 0, more: 0 },
        messages: threeUnread,
      };
    }
    // The hidden tab's answer: no `mark_read`, so no movement -- the cursor is
    // still 0, nothing says where a read started, and the count is still 3.
    return {
      thread: { ...hiddenThread, user_unread: 3, user_read: 0,
                messages: threeUnread, omitted: 0, more: 0 },
      messages: threeUnread,
    };
  };
  ctx.document.hidden = true;            // set BEFORE the detail is asked for
  page.open('feed');
  await tick();
  page.open('tree', 'th-h');
  await tick(); await tick();
  const hiddenAsks = calls.slice(hiddenFrom).filter(u => String(u).includes('/api/threads/th-h'));
  assert.ok(hiddenAsks.length, 'the page read the hidden thread');
  assert.ok(hiddenAsks.every(u => !String(u).includes('mark_read')),
            'a hidden tab asks for the conversation without marking it read');
  const hiddenRow = view.byClass('thh-trow').find(r => r.dataset.thread === 'th-h');
  assert.ok(hiddenRow, 'the thread is listed');
  assert.ok(hiddenRow.className.includes('thh-unread'),
            'a read that marked nothing leaves the row marked');
  const hiddenBadge = hiddenRow.byClass('thh-unreadn')[0];
  assert.ok(hiddenBadge && hiddenBadge.textContent.includes('3'),
            'and the badge keeps the count the server answered (3), not 0');

  // --- the tab is shown: the conversation it opened is read for real.
  // Without this the store never learns the person read it -- the poll only
  // re-reads a conversation whose row moved, and nothing moved.
  const shownFrom = calls.length;
  ctx.document.hidden = false;
  for (const fn of docListeners.visibilitychange || []) fn();
  await tick(); await tick();
  const shownAsks = calls.slice(shownFrom).filter(u => String(u).includes('/api/threads/th-h'));
  assert.ok(shownAsks.some(u => String(u).includes('mark_read')),
            'showing the tab reads the open conversation as the person reading it');
  const shownRow = view.byClass('thh-trow').find(r => r.dataset.thread === 'th-h');
  assert.ok(!shownRow.className.includes('thh-unread'),
            'and the row clears from the answer that marked it');

  // --- opening the same thread again stands a new baseline.
  // The pin is per open: the polls of one open do not move it, but the next
  // open does, so what the previous visit marked is not carried forward.
  const five = [msg(1, 'agent', 'one'), msg(2, 'agent', 'two'), msg(3, 'agent', 'three'),
                msg(4, 'agent', 'four'), msg(5, 'agent', 'five')];
  reply = (url) => {
    const u = String(url);
    if (u.startsWith('/api/threads/index')) return plainList([hiddenThread], 's11');
    if (u.startsWith('/api/threads/history')) {
      return { threads: [], total: 0, page: 1, per_page: 20, pages: 1, sessions: [] };
    }
    return {
      thread: { ...hiddenThread, user_read: 5, user_read_before: 4, user_unread: 1,
                messages: five, omitted: 0, more: 0 },
      messages: five,
    };
  };
  ctx.document.hidden = false;           // the tab is shown: this read marks
  page.open('tree', 'th-h');             // the same thread, opened again
  await tick(); await tick();
  const reopened = view.byClass('thh-msg')
    .filter(b => b.className.includes('thh-unreadmsg')).map(b => Number(b.dataset.seq));
  assert.deepStrictEqual(reopened, [5],
                         're-opening the thread takes the position this answer says it started at (4)');

  console.log('threadsuserread_check: ok');
})().catch(err => { console.error(err && err.stack || err); process.exit(1); });
