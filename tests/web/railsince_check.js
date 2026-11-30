// The threads rail's since protocol on the page (claunch-ke84b): the copy and
// its stamp are kept across a reload in localStorage, a partial answer patches
// the copy, an `unchanged` answer only brings nudges, a whole answer replaces
// it, and `removed` drops rows the daemon says are gone.
const assert = require("assert/strict");
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const src = fs.readFileSync(path.join(__dirname, "../../src/claude_launcher/web/static/app.js"), "utf8");

const from = src.indexOf("let threadsRailCache =");
const to = src.indexOf("async function refreshCflow2Rail(");
assert.ok(from > 0 && to > from, "slice markers found");
const slice = src.slice(from, to);

// One browser's localStorage, shared by every "page" below: a reload is a new
// context over the same storage, which is what the cache has to survive.
// The stamps below are opaque to this page -- the daemon mints them (url-safe
// base64 today) and the poll only echoes one back.
const store = {};
let requests = [];
let answer = null;
let timers = [];

function page() {
  // The rail slice also holds the talk-row renderer, which walks the DOM; the
  // rail itself is what these checks read, so the node is a stub that accepts
  // children and draws nothing.
  const node = (tag) => ({
    tag, dataset: {}, children: [], className: "", textContent: "", title: "", type: "",
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    appendChild(c) { this.children.push(c); c.parent = this; },
    replaceChildren() { this.children = []; },
    replaceWith() {}, remove() {}, setAttribute() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    addEventListener() {},
  });
  const ctx = vm.createContext({
    BASE: "test",
    currentPage: "terminal",
    currentName: "s1",
    document: { createElement: node },
    $: (id) => (id === "session-list" ? { querySelectorAll: () => [] } : null),
    el: (tag, cls, text) => {
      const n = node(tag);
      n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    isTalkPane: () => false,
    splitKind: "",
    isOperatorSession: () => false,
    localStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
    },
    // The save is debounced; a test flushes it by running the timer.
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    clearTimeout: (id) => { timers[id - 1] = null; },
    api: async (url) => { requests.push(url); return { ok: true, json: async () => answer }; },
    jsonSame: (a, b) => JSON.stringify(a) === JSON.stringify(b),
    threadNoticeSync() {}, threadNoticeClear() {}, syncSessionResourceButtons() {},
    applyTalkRows() {},
    sessLayoutFor: () => ({ split: false, pane: null }),
    talkShows: () => false,
  });
  vm.runInContext(slice, ctx);
  return ctx;
}

function flushSaves() {
  const pending = timers;
  timers = [];
  for (const fn of pending) if (fn) fn();
}
const run = (ctx, code) => vm.runInContext(code, ctx);

(async () => {
  // -- no copy: the first poll is whole and carries no query ----------------
  const first = page();
  answer = {
    sessions: { s1: { open: 1, agent_seq: 2, replies: [] } },
    stamp: "10||1|1|0|0", partial: false, removed: [],
    nudges: {}, nudges_error: false,
  };
  await first.refreshThreadsRail();
  assert.equal(requests.at(-1), "/api/threads/rail", "no copy asks for the whole rail");
  assert.equal(run(first, "threadsRailStamp"), "10||1|1|0|0");
  flushSaves();
  const saved = JSON.parse(store["claunch_threadsrail:test"]);
  assert.equal(saved.stamp, "10||1|1|0|0", "the copy keeps the stamp it was built from");
  assert.deepEqual(Object.keys(saved.rows), ["s1"]);

  // -- a reload continues from the same stamp ------------------------------
  const second = page();
  requests = [];
  answer = {
    sessions: { s2: { open: 2, agent_seq: 4, replies: [] } },
    stamp: "20||2|3|0|0", partial: true, removed: [],
    nudges: { s2: [{ seq: 4, count: 1 }] }, nudges_error: false,
  };
  await second.refreshThreadsRail();
  assert.equal(requests.at(-1), "/api/threads/rail?since=10%7C%7C1%7C1%7C0%7C0",
               "the restored stamp rides the poll");
  let cache = run(second, "threadsRailCache");
  assert.deepEqual(Object.keys(cache).sort(), ["s1", "s2"], "a partial answer patches the copy");
  assert.deepEqual(cache.s2.nudges, [{ seq: 4, count: 1 }], "the nudge map lands on its row");

  // -- unchanged: no rows, only nudges -------------------------------------
  answer = {
    unchanged: true, stamp: "20||2|3|0|0",
    nudges: { s1: [{ seq: 9, count: 2 }] }, nudges_error: false,
  };
  await second.refreshThreadsRail();
  cache = run(second, "threadsRailCache");
  assert.deepEqual(Object.keys(cache).sort(), ["s1", "s2"], "an unchanged answer drops nothing");
  assert.deepEqual(cache.s1.nudges, [{ seq: 9, count: 2 }], "nudges move on an unchanged poll");
  assert.equal(cache.s2.nudges, undefined, "a session with no nudges has none");

  // -- removed names rows to drop ------------------------------------------
  answer = {
    sessions: { s1: { open: 0, agent_seq: 2, replies: [] } },
    stamp: "30||2|2|0|0", partial: true, removed: ["s2"],
    nudges: {}, nudges_error: false,
  };
  await second.refreshThreadsRail();
  cache = run(second, "threadsRailCache");
  assert.deepEqual(Object.keys(cache), ["s1"], "removed rows are dropped");
  assert.equal(cache.s1.open, 0, "the patched row is the daemon's");

  // -- a whole answer replaces the copy even when rows are missing ---------
  answer = {
    sessions: { s3: { open: 1, agent_seq: 1, replies: [] } },
    stamp: "40||1|1|0|0", partial: false, removed: [],
    nudges: {}, nudges_error: false,
  };
  await second.refreshThreadsRail();
  cache = run(second, "threadsRailCache");
  assert.deepEqual(Object.keys(cache), ["s3"], "a whole answer is the copy, row for row");

  // -- every RAIL_WHOLE_MS the stamp is dropped for a whole answer ----------
  // A delete and an open in one window hide a row from every watermark, so
  // the poll cannot stay incremental forever.
  run(second, "threadsRailWholeAt = Date.now() - 6 * 60 * 1000;");
  requests = [];
  answer = { sessions: {}, stamp: "50", partial: false, removed: [],
             nudges: {}, nudges_error: false };
  await second.refreshThreadsRail();
  assert.equal(requests.at(-1), "/api/threads/rail", "an old whole answer drops the stamp");

  console.log("railsince_check OK");
})().catch((e) => { console.error(e); process.exit(1); });
