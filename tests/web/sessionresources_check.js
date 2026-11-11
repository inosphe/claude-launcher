// Exercise the shipped ownership poll and DOM reconciliation across transfers,
// deletion, session switches and independent v1/v2 workflow snapshots.
const assert = require("assert/strict");
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const src = fs.readFileSync(path.join(__dirname, "../../src/claude_launcher/web/static/app.js"), "utf8");
function node() {
  const classes = new Set();
  return {
    dataset: {}, children: [], handlers: {}, className: "", textContent: "",
    classList: {contains: c => classes.has(c), toggle: (c, on) => on ? classes.add(c) : classes.delete(c)},
    appendChild(n) { this.children.push(n); n.parent = this; },
    replaceChildren() { this.children = []; },
    querySelector(sel) { return this.children.find(n => n.className === sel.slice(1)); },
    addEventListener(k, fn) { this.handlers[k] = fn; },
    remove() { this.parent.children = this.parent.children.filter(n => n !== this); },
  };
}
const a = node(), b = node(); a.dataset.name = "a"; b.dataset.name = "b";
const run = node(), sim = node(), chart = node(), qa = node(), threads = node();
const dom = {"session-list": {querySelectorAll: () => [a, b]}, "term-simsbtn": sim, "term-splitbtn": run,
             "term-chartbtn": chart, "term-qabtn": qa,
             "term-threadsbtn": threads};
let rows = [], fail = false, requests = 0;
const ctx = vm.createContext({
  document: {createElement: node}, $: id => dom[id],
  currentName: "a", currentPage: "terminal", cflow2RailCache: {},
  sessionsCache: [{name: "a", kind: ""}, {name: "b", kind: "pi-durable"}],
  v1: null, sessCflowRun(name) { return ctx.v1?.scope === name ? ctx.v1 : null; },
  // maybeOpenQaPane writes the layout directly; on an operator session it
  // must return before it ever gets there (claunch-4278b.1).
  setSessLayout(name) { throw new Error("opened a talk pane on " + name); },
  api: async () => { requests++; if (fail) throw Error("offline"); return {ok: true, json: async () => ({sims: rows})}; },
});
vm.runInContext(src.slice(src.indexOf("let sessionSimCache ="), src.indexOf("async function refreshCflow2Rail(")), ctx);
const has = n => n.classList.contains("has-resource");
(async () => {
  rows = [{id: "sim-1", owner: "a", title: "<unsafe>", state: "idle"},
          {id: "sim-2", owner: "a", title: "Second", state: "running", run_rounds: 2, max_rounds: 10, runner_session: "runner-1"},
          {id: "sim-3", owner: "", title: "Unowned", state: "stopped"}];
  await ctx.refreshSessionSims();
  assert.equal(a.children[0].children.length, 2);
  assert.equal(b.children.length, 0);
  assert.equal(a.children[0].children[0].textContent, "◬ <unsafe> · 대기");
  assert.equal(a.children[0].children[0].href, "#/sims/sim-1");
  const block = a.children[0].children[1];
  assert.equal(block.className, "sess-sim-running");
  assert.equal(block.children[1].textContent, "실행 중");
  assert.equal(block.children[2].textContent, "실행 세션 runner-1 · 2회 완료 / 최대 10회");
  let stopped = false;
  a.children[0].children[0].handlers.click({stopPropagation() { stopped = true; }});
  assert.ok(stopped);
  assert.ok(has(sim)); assert.ok(!has(run));
  // ◇ chart shows only on a pi-durable session (claunch-neeya.1).
  assert.ok(chart.classList.contains("hidden"), "a plain session has no chart button");
  ctx.currentName = "b"; ctx.syncSessionResourceButtons();
  assert.ok(!chart.classList.contains("hidden") && has(chart), "a pi-durable session shows it");
  // The header sits over the session's own conversation page as well as its
  // terminal (syncTermHeader), so the lights follow it there too
  // (claunch-iaddm): ◇ chart stays on b's HTML view, and a transcript of
  // another session — sessionLineOnPage says so — lights nothing.
  ctx.sessionLineOnPage = (page) => page === "terminal" || page === "log";
  ctx.currentPage = "log"; ctx.syncSessionResourceButtons();
  assert.ok(!chart.classList.contains("hidden") && has(chart),
    "a pi-durable session keeps ◇ chart on its HTML view");
  ctx.currentName = "a"; ctx.syncSessionResourceButtons();
  assert.ok(chart.classList.contains("hidden"), "a plain session's HTML view has no chart");
  ctx.sessionLineOnPage = () => false;   // another session's / a shadow's transcript
  ctx.currentName = "b"; ctx.syncSessionResourceButtons();
  assert.ok(chart.classList.contains("hidden") && !has(chart),
    "another session's transcript lights nothing");
  delete ctx.sessionLineOnPage;
  ctx.currentPage = "terminal"; ctx.currentName = "a"; ctx.syncSessionResourceButtons();
  const stable = a.children[0].children[0];
  await ctx.refreshSessionSims();
  assert.equal(a.children[0].children[0], stable, "unchanged polls preserve links");
  rows[1].run_rounds = 3;
  await ctx.refreshSessionSims();
  assert.ok(a.children[0].children[1].children[2].textContent.includes("3회 완료"));
  rows[1].state = "stopped";
  await ctx.refreshSessionSims();
  assert.equal(a.children[0].children[1].className, "");
  assert.equal(a.children[0].children[1].textContent, "◬ Second · 중지됨");
  rows = [{id: "sim-1", owner: "b", title: "Transferred", state: "stopped"}];
  await ctx.refreshSessionSims();
  assert.equal(a.children.length, 0); assert.equal(b.children.length, 1);
  assert.ok(!has(sim));
  ctx.currentName = "b"; ctx.syncSessionResourceButtons(); assert.ok(has(sim));
  ctx.v1 = {scope: "b"}; ctx.syncSessionResourceButtons(); assert.ok(has(run));
  ctx.v1 = null; ctx.cflow2RailCache.b = {status: "done"};
  ctx.syncSessionResourceButtons(); assert.ok(has(run));
  ctx.currentName = "a"; ctx.syncSessionResourceButtons(); assert.ok(!has(run)); assert.ok(!has(sim));
  ctx.currentName = "b"; fail = true; await ctx.refreshSessionSims();
  ctx.syncSessionResourceButtons(); assert.ok(has(sim), "failure retains last snapshot");
  fail = false; rows = []; delete ctx.cflow2RailCache.b; await ctx.refreshSessionSims();
  assert.equal(b.children.length, 0); assert.ok(!has(sim)); assert.ok(!has(run));
  rows = [{id: "sim-1", owner: "b", title: "Recreated", state: "idle"}];
  await ctx.refreshSessionSims(); b.replaceChildren(); ctx.applySimulationBadges();
  assert.equal(b.children.length, 1, "rail rebuild restores cached ownership");
  ctx.currentPage = "home"; ctx.syncSessionResourceButtons(); assert.ok(!has(sim));
  const before = requests;
  await Promise.all([ctx.refreshSessionSims(), ctx.refreshSessionSims()]);
  assert.equal(requests - before, 1, "overlapping polls share one request");
  // ? qa lights while a question of the session waits (claunch-l8vyi).
  ctx.currentPage = "terminal"; ctx.currentName = "a";
  vm.runInContext('qaRailCache = {a: {unresolved: 1, agent_seq: 4}, b: {unresolved: 0, agent_seq: 9}}', ctx);
  ctx.syncSessionResourceButtons(); assert.ok(has(qa), "an unanswered question lights ? qa");
  ctx.currentName = "b"; ctx.syncSessionResourceButtons(); assert.ok(!has(qa), "answered or closed only: dark");
  ctx.currentName = "ghost"; ctx.syncSessionResourceButtons(); assert.ok(!has(qa), "no questions: dark");
  // 🗪 threads lights while the session has an open thread (claunch-doj98).
  ctx.currentName = "a";
  vm.runInContext('threadsRailCache = {a: {open: 2, agent_seq: 4}, b: {open: 0, agent_seq: 9}}', ctx);
  ctx.syncSessionResourceButtons(); assert.ok(has(threads), "an open thread lights 🗪 threads");
  ctx.currentName = "b"; ctx.syncSessionResourceButtons(); assert.ok(!has(threads), "closed threads only: dark");
  ctx.currentName = "ghost"; ctx.syncSessionResourceButtons(); assert.ok(!has(threads), "no threads: dark");
  // An operator v2's session draws neither door (claunch-4278b.1): its
  // conversation is the Operator view, its questions opv2_ask. The rail's
  // workflow is the mark; the caches above still hold resources for "a", so
  // hiding is what keeps them dark.
  ctx.currentPage = "terminal"; ctx.currentName = "a";
  ctx.cflow2RailCache.a = {workflow: "operator-v2"};
  ctx.syncSessionResourceButtons();
  assert.ok(qa.classList.contains("hidden"), "an operator session draws no ? qa");
  assert.ok(threads.classList.contains("hidden"), "an operator session draws no 🗪 threads");
  assert.ok(!has(qa) && !has(threads), "and neither is lit despite cached resources");
  // The QA pane does not open by itself there either (the stub would throw).
  vm.runInContext('qaRailCache = {a: {unresolved: 1, agent_seq: 99}}', ctx);
  ctx.maybeOpenQaPane();
  // A gds6 operator keeps session QA when its record does (the rail's
  // `operator_qa`): ? qa is a live door there, 🗪 threads still is not.
  ctx.cflow2RailCache.a = {workflow: "gds-operator-v2", operator: true, operator_qa: true};
  ctx.syncSessionResourceButtons();
  assert.ok(!qa.classList.contains("hidden"), "a gds6 operator with QA draws ? qa");
  assert.ok(threads.classList.contains("hidden"), "...and still no 🗪 threads");
  assert.ok(has(qa) && !has(threads), "...and lights only the door it keeps");
  // A new question opens the pane it keeps. showPaneChoice (the layout write
  // that now decides docked vs floating) lives outside this slice, so it is
  // stubbed to record the call; setSessLayout is the stub that throws, and
  // it must not be reached through it (a QA-off operator calls neither).
  const opened = [];
  ctx.showPaneChoice = (name, pane) => opened.push([name, { split: true, pane }]);
  vm.runInContext('qaRailCache = {a: {unresolved: 1, agent_seq: 100}}', ctx);
  ctx.maybeOpenQaPane();
  // The layout is built inside the vm realm, so compare its fields, not its
  // prototype.
  assert.equal(opened.length, 1, "QA on: a new question opens the pane");
  assert.equal(opened[0][0], "a");
  assert.deepEqual({...opened[0][1]}, {split: true, pane: "qa"});
  // The same workflow with the switch off draws neither — and opens nothing.
  ctx.cflow2RailCache.a = {workflow: "gds-operator-v2", operator: true, operator_qa: false};
  ctx.syncSessionResourceButtons();
  assert.ok(qa.classList.contains("hidden") && threads.classList.contains("hidden"),
    "QA off: neither door");
  opened.length = 0;
  vm.runInContext('qaRailCache = {a: {unresolved: 1, agent_seq: 101}}', ctx);
  ctx.maybeOpenQaPane();
  assert.deepEqual(opened, [], "QA off: no pane opens either");
  // A session that is not an operator's keeps both doors.
  ctx.currentName = "b"; ctx.syncSessionResourceButtons();
  assert.ok(!qa.classList.contains("hidden") && !threads.classList.contains("hidden"),
    "a plain session keeps ? qa and 🗪 threads");
  delete ctx.cflow2RailCache.a;
  ctx.currentName = "a"; ctx.syncSessionResourceButtons();
  assert.ok(!qa.classList.contains("hidden") && !threads.classList.contains("hidden"),
    "the mark gone, the buttons return");
  console.log("session resources checks passed");
})().catch(e => { console.error(e); process.exitCode = 1; });
