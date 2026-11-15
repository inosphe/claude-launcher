// The cli header button's news light (claunch-z7uo8): the `❯ cli` button in
// the session header lights while that session's shell has output, or an
// agent proposal, this browser has not looked at. The mark is per browser and
// per session, kept in localStorage, and it is a pair of counters rather than
// a flag — what counts as "looked at" is decided by comparing them.
const assert = require("assert/strict");
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const src = fs.readFileSync(path.join(__dirname, "../../src/claude_launcher/web/static/app.js"), "utf8");

function node(tag) {
  const classes = new Set();
  return {
    tag, dataset: {}, children: [], handlers: {}, className: "", textContent: "",
    type: "", title: "",
    classList: {
      contains: c => classes.has(c),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
      add: c => classes.add(c),
    },
    appendChild(c) { this.children.push(c); },
    replaceChildren() { this.children = []; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener(k, fn) { this.handlers[k] = fn; },
    replaceWith() {},
    remove() {},
    setAttribute() {},
  };
}

const store = {};
let rail = {sessions: {}};
let requests = 0;
const layouts = {};
const cliBtn = node("button");
const threadsBtn = node("button");

const ctx = vm.createContext({
  document: {createElement: node},
  $: (id) => (id === "term-clibtn" ? cliBtn : id === "term-threadsbtn" ? threadsBtn : null),
  localStorage: {
    getItem: k => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
  },
  BASE: "test",
  currentPage: "terminal", currentName: "s1",
  sessLayoutFor: (name) => layouts[name] || {split: false, pane: "run"},
  sessionSimCache: [], cflow2RailCache: {}, sessionsCache: {},
  sessCflowRun: () => null, isPiDurable: () => false, isOperatorSession: () => false,
  qaRailCache: {}, wrapupRailCache: {}, planRailCache: {}, threadsRailCache: {},
  threadsNews: () => false,
  api: async (url) => {
    requests++;
    if (url !== "/api/shells/rail") throw Error("unexpected " + url);
    return {ok: true, json: async () => rail};
  },
});

// The slice holds the header's button sync and this file's rail helpers; it
// starts at syncSessionResourceButtons so the light's wiring is under test
// with the judgement that feeds it.
const from = src.indexOf("function syncSessionResourceButtons(");
const to = src.indexOf("async function refreshCflow2Rail(");
assert.ok(from > 0 && to > from, "slice markers found");
vm.runInContext(src.slice(from, to), ctx);
const run = (code) => vm.runInContext(code, ctx);
const lit = () => cliBtn.classList.contains("has-news");

(async () => {
  // A session this browser has never shown starts caught up: the first load
  // of a dashboard must not light every session that happens to have a shell.
  rail = {sessions: {s1: {pid: 11, total: 900, exited: false, suggested: 3, pending: 1}}};
  await ctx.refreshShellRail();
  assert.ok(!lit(), "a never-seen session is not news");

  // New output past the mark is news; identical counters are not.
  rail = {sessions: {s1: {pid: 11, total: 1200, exited: false, suggested: 3, pending: 1}}};
  await ctx.refreshShellRail();
  assert.ok(lit(), "output past the mark lights the button");
  ctx.markShellSeen("s1");
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "marking it seen clears the light");
  await ctx.refreshShellRail();
  assert.ok(!lit(), "the same counters stay dark across a poll");

  // The agent's proposal is news too — that is the half the user named
  // separately, and it arrives with no output in the pane at all.
  rail = {sessions: {s1: {pid: 11, total: 1200, exited: false, suggested: 4, pending: 2}}};
  await ctx.refreshShellRail();
  assert.ok(lit(), "a new proposal lights the button with no new output");
  ctx.markShellSeen("s1");
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "seen proposals clear the light");
  // ...and the decided row falling out of the queue is not news by itself:
  // pending drops while the ever-made counter holds still.
  rail = {sessions: {s1: {pid: 11, total: 1200, exited: false, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  assert.ok(!lit(), "deciding a proposal is not news");

  // Having the pane up is looking at it: the light stays dark and the mark
  // moves to now, so closing the pane does not resurrect old output.
  layouts.s1 = {split: true, pane: "cli"};
  rail = {sessions: {s1: {pid: 11, total: 1500, exited: false, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "an open cli pane is caught up");
  layouts.s1 = {split: false, pane: "run"};
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "closing the pane does not relight what was looked at");

  // Floating counts as up, the same as docked.
  layouts.s1 = {float: true, floatPanes: ["plan", "cli"]};
  rail = {sessions: {s1: {pid: 11, total: 1800, exited: false, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "a floating cli window is caught up too");
  layouts.s1 = {float: true, floatPanes: ["plan"]};
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "output seen while floating stays seen");

  // A restarted shell numbers its bytes from zero again: the new child's
  // output is news even though the number is smaller, and a fresh child that
  // has printed nothing yet is not.
  ctx.markShellSeen("s1");
  rail = {sessions: {s1: {pid: 12, total: 0, exited: false, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "a restarted shell with no output is not news");
  rail = {sessions: {s1: {pid: 12, total: 30, exited: false, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(lit(), "a restarted shell's first output is news");

  // An exited shell lights nothing: there is no output coming and the pane's
  // own header says "exited".
  ctx.markShellSeen("s1");
  rail = {sessions: {s1: {pid: 12, total: 90, exited: true, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "an exited shell is not news");

  // A session with no row (no shell yet) is dark, and asking did not need one.
  rail = {sessions: {}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "a session with no shell has nothing to light");
  assert.ok(requests > 0, "the rail was actually read");

  // The button press counts as a look, whichever way it turns the pane: a
  // press that opens it and a press that closes it both clear the light.
  assert.ok(/if \(pane === "cli"\) \{ markShellSeen\(name\); syncSessionResourceButtons\(\); \}/
              .test(src), "toggleSplitPane marks the shell seen on a cli press");
  // The style makes the light visible, not just the class.
  const css = fs.readFileSync(
    path.join(__dirname, "../../src/claude_launcher/web/static/style.css"), "utf8");
  assert.ok(/#term-clibtn\.has-news \{[^}]*border-color/.test(css), "the cli light has a colour");
  assert.ok(/#term-clibtn\.has-news::after \{[^}]*content: " ●"/.test(css), "and a dot glyph");

  console.log("shellnews_check OK");
})().catch((e) => { console.error(e); process.exit(1); });
