// The cli header button's news light (claunch-z7uo8): the `❯ cli` button in
// the session header lights while that session's shell has output, or an
// agent proposal, this browser has not looked at. The mark is per browser and
// per session, kept in localStorage, and it is a pair of counters rather than
// a flag — what counts as "looked at" is decided by comparing them.
//
// The same button also carries how many proposals wait on the user's
// decision (claunch-z7uo8.1), written into its label: `❯ cli 2`. That is a
// different claim from the light — opening the pane satisfies the light and
// leaves the count — and it is read from the rail's `pending`, the queue's
// length, which is the mark the light deliberately does NOT use.
//
// Since claunch-ontps a waiting proposal also holds the light itself: an owed
// decision is the one thing in the pane the user must act on, so the light
// stays on until the last proposal is decided, whether or not the pane was
// opened. And a shell record that a proposal created before anyone opened the
// pane (no child yet, `exited: true`) lights and counts like any other.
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
  rail = {sessions: {s1: {pid: 11, total: 900, exited: false, suggested: 3, pending: 0}}};
  await ctx.refreshShellRail();
  assert.ok(!lit(), "a never-seen session is not news");

  // New output past the mark is news; identical counters are not.
  rail = {sessions: {s1: {pid: 11, total: 1200, exited: false, suggested: 3, pending: 0}}};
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
  assert.ok(lit(), "a seen proposal still waiting on the user keeps the light (claunch-ontps)");
  // ...and the decided row falling out of the queue puts it out: pending
  // drops while the ever-made counter holds still, so it is not news either.
  rail = {sessions: {s1: {pid: 11, total: 1200, exited: false, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  assert.ok(!lit(), "deciding the last proposal puts the light out");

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

  // An exited shell's output is not news: there is no output coming and the
  // pane's own header says "exited".
  ctx.markShellSeen("s1");
  rail = {sessions: {s1: {pid: 12, total: 90, exited: true, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "an exited shell's output is not news");

  // claunch-ontps: the agent proposes before anyone opened the pane. The
  // daemon creates the shell's record without a child, so its rail row reads
  // `exited: true` with no pid — and that proposal is exactly the news.
  rail = {sessions: {s1: {pid: null, total: 0, exited: true, suggested: 5, pending: 1}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(lit(), "a proposal on a shell with no child yet lights the button");
  assert.equal(cliBtn.textContent, "❯ cli 1", "and is counted");
  ctx.markShellSeen("s1");
  rail = {sessions: {s1: {pid: null, total: 0, exited: true, suggested: 5, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "deciding it puts the light out");

  // A browser that has never shown the session still lights for a proposal
  // that waits: the first-look rule is for output and history, not for a
  // decision that is owed now.
  delete store["claunch_shellseen:test"];
  rail = {sessions: {s1: {pid: null, total: 0, exited: true, suggested: 1, pending: 1}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(lit(), "a never-seen session with a waiting proposal lights");
  // A new proposal is news across a shell restart too: the proposal count
  // belongs to the record and does not start over with the child.
  ctx.markShellSeen("s1");
  rail = {sessions: {s1: {pid: 13, total: 0, exited: false, suggested: 2, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(lit(), "a proposal made around a restart is still news");
  ctx.markShellSeen("s1");

  // A session with no row (no shell yet) is dark, and asking did not need one.
  rail = {sessions: {}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.ok(!lit(), "a session with no shell has nothing to light");
  assert.ok(requests > 0, "the rail was actually read");

  // ── the pending count (claunch-z7uo8.1) ────────────────────────────────
  // A separate claim from the light: how many agent proposals wait on the
  // user's decision. It rides in the button's label, so it is readable
  // without opening the pane, and it does not move when the pane is opened —
  // looking at a proposal is not deciding it.
  const label = () => cliBtn.textContent;
  const waiting = () => cliBtn.classList.contains("has-pending");
  ctx.markShellSeen("s1");
  rail = {sessions: {s1: {pid: 12, total: 90, exited: false, suggested: 4, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.equal(label(), "❯ cli", "no proposals waiting reads as the plain label");
  assert.ok(!waiting(), "and no pending class");

  rail = {sessions: {s1: {pid: 12, total: 90, exited: false, suggested: 5, pending: 2}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.equal(label(), "❯ cli 2", "two waiting proposals are counted in the label");
  assert.ok(waiting(), "and the pending class is on");

  // Opening the pane is looking, not deciding: the count stays, and so does
  // the light (claunch-ontps), because the proposals are still the user's to
  // accept.
  layouts.s1 = {split: true, pane: "cli"};
  ctx.markShellSeen("s1");
  ctx.syncSessionResourceButtons();
  assert.ok(lit(), "the pane being up does not put out an owed decision");
  assert.equal(label(), "❯ cli 2", "and the count of undecided proposals holds");

  // Deciding one drops the count; it never falls to zero on its own.
  rail = {sessions: {s1: {pid: 12, total: 90, exited: false, suggested: 5, pending: 1}}};
  await ctx.refreshShellRail();
  layouts.s1 = {split: false, pane: "run"};
  ctx.syncSessionResourceButtons();
  assert.equal(label(), "❯ cli 1", "accepting a proposal decrements the count");

  rail = {sessions: {s1: {pid: 12, total: 90, exited: false, suggested: 5, pending: 0}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.equal(label(), "❯ cli", "deciding the last one restores the plain label");
  assert.ok(!waiting(), "and clears the pending class");

  // A shell that is not running still owes its proposals (claunch-ontps):
  // the record a proposal created before the pane was opened reads
  // `exited: true`, and its count is what asks the user to open the pane.
  // A session this browser has no row for carries none.
  rail = {sessions: {s1: {pid: 12, total: 90, exited: true, suggested: 5, pending: 2}}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.equal(label(), "❯ cli 2", "a shell that is not running still carries its count");
  rail = {sessions: {}};
  await ctx.refreshShellRail();
  ctx.syncSessionResourceButtons();
  assert.equal(label(), "❯ cli", "a session with no shell carries none either");

  // The button press counts as a look, whichever way it turns the pane: a
  // press that opens it and a press that closes it both clear the light.
  assert.ok(/if \(pane === "cli"\) \{ markShellSeen\(name\); syncSessionResourceButtons\(\); \}/
              .test(src), "toggleSplitPane marks the shell seen on a cli press");
  // The style makes the light visible, not just the class.
  const css = fs.readFileSync(
    path.join(__dirname, "../../src/claude_launcher/web/static/style.css"), "utf8");
  const toolbar = fs.readFileSync(
    path.join(__dirname, "../../src/claude_launcher/web/static/toolbar.js"), "utf8");
  assert.ok(/#term-clibtn\.has-news \{[^}]*border-color/.test(css), "the cli light has a colour");
  assert.ok(/#term-clibtn\.has-news::after \{[^}]*content: " ●"/.test(css), "and a dot glyph");
  // The count's colour, and the fact that the news light wins when both hold.
  // `[;{]\s*color:` — the bare property, so `border-color` alone does not
  // satisfy it (it did once, and a mutation that dropped the text colour
  // stayed green).
  assert.ok(/#term-clibtn\.has-pending:not\(\.has-news\)\s*\{[^}]*[;{]\s*color:/.test(css),
            "the pending count has a text colour of its own");
  assert.ok(/#term-clibtn\.has-pending:not\(\.has-news\)/.test(css),
            "and yields to the news light when both claims hold");
  // The overflow menu carries the claim while the control is inside it
  // (toolbar.js LIT), and copies this button's label — count included — into
  // its row, so the count survives being menu-bound.
  assert.ok(/const LIT = \["has-news", "has-resource", "has-pending"\]/.test(toolbar),
            "the menu's button wears the pending claim too");
  assert.ok(/proxy\.textContent = source\.textContent\.trim\(\)/.test(toolbar),
            "and the menu copies the button's label verbatim");

  // The panes button folds a waiting proposal into the amber news light
  // (claunch-ontps), not the blue `has-resource` every open-able pane wears:
  // an owed decision has to stand out from "a pane exists".
  assert.ok(/btn\.classList\.contains\("has-pending"\) && !lit\.includes\("has-news"\)\) lit\.push\("has-news"\)/
              .test(src), "paneMenuLights folds has-pending into has-news");
  console.log("shellnews_check OK");
})().catch((e) => { console.error(e); process.exit(1); });
