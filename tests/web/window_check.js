/* The measurement Window page: the arbiter's current holders and the FIFO
   queue behind them. Slice the shipped functions out of app.js so this check
   covers the page the browser runs, including its poll lifecycle and the
   distinction between a session owner and a raw pid owner. */
const fs = require("fs");
const path = require("path");
const root = path.join(__dirname, "..", "..");
const src = fs.readFileSync(
  path.join(root, "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);
const html = fs.readFileSync(
  path.join(root, "src", "claude_launcher", "web", "static", "index.html"),
  "utf8"
);
// The limits card's texts live in the message catalog (claunch-lwhat), so the
// page's Korean is asserted against the shipped catalog rather than a stub.
const i18nSrc = fs.readFileSync(
  path.join(root, "src", "claude_launcher", "web", "static", "i18n.js"),
  "utf8"
);
const i18nRoot = {};
new Function("globalThis", "window", "self", i18nSrc)(i18nRoot, i18nRoot, i18nRoot);
const tx = i18nRoot.tx;

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") {
      depth--;
      if (!depth) return src.slice(head, j + 1);
    }
  }
  throw new Error("unbalanced " + name);
}

/* A table the page keeps as a const (the limits card's rows) — slice() above
   only lifts functions. */
function constBlock(name) {
  const at = src.indexOf(`const ${name} = [`);
  if (at < 0) throw new Error("missing " + name);
  return src.slice(at, src.indexOf("\n];", at) + 3);
}

function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), handlers: {},
    href: "", title: "", type: "", dataset: {},
    appendChild(c) { this.kids.push(c); return c; },
    addEventListener(k, fn) { (this.handlers[k] ||= []).push(fn); },
    get textContent() { return this.text; },
    set textContent(v) { this.text = String(v); },
    get className() { return [...this.classes].join(" "); },
    set className(v) {
      this.classes = new Set(String(v).split(/\s+/).filter(Boolean));
    },
    set innerHTML(v) { if (!v) this.kids = []; },
    all() {
      const out = [this];
      for (const k of this.kids) out.push(...k.all());
      return out;
    },
    words() { return this.all().map((x) => x.text).join(" | "); },
  };
  return n;
}

const document = { createElement: (tag) => node(tag) };
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

const view = node("div");
const fetched = [];
const shown = [];
const timers = [];
let answer = { ok: true, status: 200, body: {} };

const stubs = `
let windowCache = null;
let windowHistory = null;
let windowError = "";
let windowTimer = null;
let windowPageOpen = false;
let windowCancelBusy = new Set();
let windowRemote = null;
let windowRemoteAt = 0;
let windowRemoteBusy = false;
let windowBorrows = [];
let windowBorrowBusy = new Set();
const WINDOW_REMOTE_EVERY = 20000;
let windowLimitsDraft = {};
let windowLimitsBusy = false;
let windowLimitsMessage = "";
let sessionsCache = [{ name: "s1", status: "busy" }];
function $() { return view; }
function showView(name) { shown.push(name); }
const posted = [];
const puts = [];
const routes = {};
let windowSweeps = null;
let windowSweepBusy = new Set();
let sweepBatchSetting = { loaded: true, error: "" };
let confirmAnswer = true;
function confirm() { return confirmAnswer; }
let promptAnswer = "";
function prompt() { return promptAnswer; }
function setPrompt(v) { promptAnswer = v; }
async function refreshSweepBatchSetting() {}
// The test worker pool's section has its own harness (pool_browser.cjs).
let windowPool = null;
let poolBusy = new Set();
let poolEditing = new Set();
let poolDraft = {};
let poolMessage = "";
let poolSetting = { loaded: true, error: "" };
async function refreshWindowPool() {}
let poolLogs = {};
function poolLogsStick() {}
function windowPoolSection() { return el("section", "window-pool"); }
// The mesh locks section (claunch-0fm1r.1) is pinned by an API test
// (tests/test_mesh_lease_queue.py::test_api_locks); here it is stubbed out.
let windowLocks = null;
async function refreshWindowLocks() {}
function windowLocksSection() { return el("section", "window-locks"); }
function sweepBatchSettingCard() { return el("section", "sweep-batch-settings"); }
async function api(url, opts) {
  fetched.push(url);
  if (opts && opts.method === "POST") posted.push({ url, body: JSON.parse(opts.body || "{}") });
  if (opts && opts.method === "PUT") puts.push({ url, body: JSON.parse(opts.body || "{}") });
  const routed = routes[url.split("?")[0]];
  const a = routed || answer;
  return { ok: a.ok, status: a.status, json: async () => a.body };
}
function setRoute(url, next) { if (next) routes[url] = next; else delete routes[url]; }
function setSweeps(next) { windowSweeps = next; }
function setConfirm(v) { confirmAnswer = v; }
function sweepState() { return { sweeps: windowSweeps, error: windowError, posted, puts }; }
function setInterval(fn, ms) { const t = { fn, ms }; timers.push(t); return t; }
function clearInterval(t) { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); }
function fmtAge(secs) {
  secs = Math.floor(secs);
  if (secs < 60) return secs + "s";
  if (secs < 3600) return Math.floor(secs / 60) + "m";
  return Math.floor(secs / 3600) + "h";
}
function plural(n, one, many) { return n + " " + (n === 1 ? one : many || one + "s"); }
function setAnswer(next) { answer = next; }
function setCache(next) { windowCache = next; windowError = ""; }
function setHistory(next) { windowHistory = next; }
function setRemote(remote, runs) { windowRemote = remote; windowBorrows = runs || []; }
function state() {
  return { cache: windowCache, error: windowError, open: windowPageOpen };
}
`;

const ctx = {};
new Function(
  "exports", "document", "el", "view", "fetched", "shown", "timers",
  "answer", "tx",
  stubs
  + constBlock("WINDOW_LIMIT_GROUPS") + constBlock("WINDOW_LIMIT_ROWS")
  + "const hiddenSkippedPolls = new Map();\n"
  + "let windowPoolFocusWatched = null;\nlet windowPointerDown = false;\n"
  + slice("watchWindowPoolFocus") + slice("poolTyping") + slice("visiblePoll")
  + slice("openWindowPage") + slice("stopWindowPoll")
  + slice("refreshWindow") + slice("windowOwner") + slice("windowAge")
  + slice("windowVerdictText") + slice("windowVerdictBlock")
  + slice("windowDeferBlock") + slice("windowVerdictButtons") + slice("windowJudge")
  + slice("windowVerdictAction")
  + slice("windowPoolRoute") + slice("windowEntry") + slice("windowSummary") + slice("windowLanesCard")
  + slice("windowUnwindowedSection") + slice("renderWindow") + slice("windowRenderParts") + slice("windowClockTick") + slice("renderWindowInto")
  + slice("windowLimitsSection") + slice("saveWindowLimits")
  + slice("windowSeconds") + slice("windowResultText") + slice("windowHistorySection")
  + slice("parseHash")
  + slice("refreshWindowBorrows") + slice("windowBorrowTag") + slice("windowRemoteSection")
  + slice("windowBorrow") + slice("windowBorrowsSection")
  + slice("refreshWindowDelayedSweeps") + slice("windowSweepAction")
  + slice("windowSweepRow") + slice("windowDelayedSweepsSection")
  + `
Object.assign(exports, {
  open: openWindowPage, stop: stopWindowPoll, refresh: refreshWindow,
  owner: windowOwner, age: windowAge, entry: windowEntry, render: renderWindow,
  parseHash, setAnswer, setCache, setHistory, setRemote, state,
  setRoute, setSweeps, setConfirm, sweepState, sweepAction: windowSweepAction,
  setPrompt, verdictAction: windowVerdictAction,
});`
)(ctx, document, el, view, fetched, shown, timers, answer, tx);

let failures = 0;
function check(name, condition, extra) {
  if (condition) return;
  failures++;
  console.error(`FAIL ${name}${extra === undefined ? "" : " — " + JSON.stringify(extra)}`);
}
const withClass = (cls) => view.all().filter((n) => n.classes.has(cls));

const snapshot = {
  holders: [
    { grant_id: "g1", cls: "targeted", session: "s1", pid: 11, verdict_aware: true,
      defer_aware: true,
      label: "pytest tests/test_one.py", acquired_at: "2026-08-31T06:00:00Z" },
    { grant_id: "g2", cls: "sweep", session: null, pid: 44, workers: 8,
      forced: true,
      label: "full suite", acquired_at: "2026-08-31T06:01:00Z" },
  ],
  queue: [
    { grant_id: "q1", cls: "targeted", session: "s2", pid: 22, priority: 2,
      label: "changed tests", enqueued_at: "2026-08-31T06:02:00Z", defer_aware: true },
    { grant_id: "q2", cls: "sweep", session: null, pid: 55, requested_by: "s1",
      label: "release sweep", enqueued_at: "2026-08-31T06:03:00Z" },
  ],
  caps: { sweep: 1, targeted: 0 }, max_wait: 1800, reminder_interval: 180,
  cores: 32, advisory_n_now: 6,
  limits: { worker_budget: 12, targeted_width: 4, sweep_width: 8,
            targeted_per_session: 1 },
  limits_control: {
    values: { sweep_cap: 2, targeted_cap: 0, targeted_width: 4, sweep_width: 8,
              worker_budget: 12,
              targeted_per_session: 1, lane_targeted: 4, lane_sweep: 4,
              sweep_min_width: 4, aging_seconds: 600 },
    bounds: { sweep_cap: [1, 8], targeted_cap: [0, 64],
              targeted_width: [1, 32], sweep_width: [1, 32],
              worker_budget: [0, 64], targeted_per_session: [0, 8],
              lane_targeted: [0, 64], lane_sweep: [0, 64],
              sweep_min_width: [1, 32], aging_seconds: [0, 86400] },
    overrides: { sweep_width: 8 },
    editable: true, source: "local", by: "default",
  },
  workers_in_use: 9,
};

(async () => {
  check("the rail has a Window tab",
        html.includes('href="#/window" data-page="window"') &&
        html.includes('id="window-view"'));
  check("the hash resolves to the Window page",
        ctx.parseHash("#/window").page === "window", ctx.parseHash("#/window"));

  ctx.setAnswer({ ok: true, status: 200, body: snapshot });
  ctx.open();
  await new Promise((resolve) => setImmediate(resolve));
  check("opening shows the page", shown.at(-1) === "window", shown);
  check("opening reads the arbiter endpoint", fetched.includes("/api/window"), fetched);
  check("opening reads the run history too",
        fetched.includes("/api/window/history?limit=20"), fetched);
  check("a history answer without stats draws no history section",
        !view.words().includes("Run history"), view.words());
  check("the active page polls every five seconds",
        timers.length === 1 && timers[0].ms === 5000, timers.map((t) => t.ms));

  check("one row is drawn for every holder and waiter",
        withClass("window-row").length === 4, withClass("window-row").length);
  check("queued requests have cancellation controls",
        withClass("window-cancel").length === 2, withClass("window-cancel").length);
  check("queued requests have the operator's Top and Force controls",
        withClass("window-prioritize").length === 2 &&
        withClass("window-force").length === 2,
        [withClass("window-prioritize").length, withClass("window-force").length]);
  check("every row has skip and reject (claunch-az237.8)",
        withClass("window-actions").length === 4 &&
        withClass("window-skip").length === 4 && withClass("window-reject").length === 4,
        [withClass("window-actions").length, withClass("window-skip").length]);
  // claunch-tp3ih.1 (user decision d3): every row carries Defer; only the
  // deferrable one can press it, and the rest say why on the button.
  check("every row shows defer, and only the deferrable held run can press it",
        withClass("window-defer").length === 4 &&
        withClass("window-defer")[0].disabled === false &&
        withClass("window-defer").slice(1).every((b) => b.disabled) &&
        withClass("window-row")[0].words().includes("Defer"),
        withClass("window-defer").map((b) => b.disabled));
  check("a forced holder, its width and a raised priority are tagged",
        withClass("window-forced").length === 1 &&
        view.words().includes("-n 8") && view.words().includes("priority 2"),
        view.words());
  check("the worker budget is visible",
        view.words().includes("Worker budget") && view.words().includes("9 / 12"),
        view.words());
  check("holder and FIFO positions are explicit",
        view.words().includes("held") && view.words().includes("#1") &&
        view.words().includes("#2"), view.words());
  // Targeted has no count cap (claunch-xavjh.5): the held count alone;
  // the sweep keeps its cap.
  check("capacity, queue depth and recommended workers are visible",
        view.words().includes("| Targeted | 1 | 1 waiting · no count cap |") &&
        view.words().includes("| Sweep | 1 / 1 |") && view.words().includes("1 waiting") &&
        view.words().includes("Recommended workers") && view.words().includes("6"),
        view.words());
  check("the 30-minute queue limit and release reminder are visible",
        view.words().includes("Maximum queue wait") && view.words().includes("30m") &&
        view.words().includes("Release reminder") && view.words().includes("every 3m"),
        view.words());
  check("a live session owner links to its session",
        withClass("window-owner").some((n) => n.tag === "a" && n.href === "#/s/s1"));
  check("a raw pid owner remains visible",
        withClass("window-owner").some((n) => n.text === "pid 44"));
  check("a sessionless run names and links the session it works for",
        withClass("window-owner").some((n) => n.tag === "a" && n.href === "#/s/s1"
          && n.text === "pid 55 for s1"),
        withClass("window-owner").map((n) => [n.tag, n.text]));
  check("a requested_by whose session is gone stays plain text",
        ctx.owner({ pid: 7, requested_by: "s9" }) === "pid 7 for s9");
  check("labels explain what each grant is running",
        view.words().includes("pytest tests/test_one.py") &&
        view.words().includes("release sweep"), view.words());

  check("age uses the acquisition or enqueue timestamp",
        ctx.age({ acquired_at: "2026-08-31T06:00:00Z" },
                Date.parse("2026-08-31T06:02:05Z")) === "2m ago");
  check("a missing owner and timestamp are stated",
        ctx.owner({}) === "unknown owner" && ctx.age({}) === "age unknown");

  const beforeStop = fetched.length;
  ctx.stop();
  await ctx.refresh();
  check("leaving stops both polling and reads",
        timers.length === 0 && fetched.length === beforeStop && !ctx.state().open,
        { timers: timers.length, fetched: fetched.length, state: ctx.state() });

  ctx.setCache(snapshot);
  ctx.setAnswer({ ok: false, status: 503, body: { error: "window unavailable" } });
  ctx.open();
  await ctx.refresh();
  check("an API failure is stated without erasing the last snapshot",
        ctx.state().error === "window unavailable" &&
        withClass("window-row").length === 4,
        { state: ctx.state(), rows: withClass("window-row").length });
  ctx.stop();

  // claunch-trh9f.4: a daemon that sends the backoff shows the schedule,
  // not the first gap as a fixed interval.
  ctx.setCache({ holders: [], queue: [], caps: { sweep: 1 }, max_wait: 1800,
                 reminder_interval: 1800,
                 reminder_schedule: [1800, 3600, 7200, 14400, 18000],
                 cores: 8, advisory_n_now: 8 });
  ctx.render();
  check("the release reminder shows its backoff schedule",
        /Release reminder \| 30m, 1h(00m)?, 2h(00m)?, 4h(00m)?, 5h(00m)?, then every 5h(00m)? \|/
          .test(view.words()) && !view.words().includes("every 30m"), view.words());

  ctx.setCache({ holders: [], queue: [], caps: { sweep: 1 },
                 max_wait: 1800, reminder_interval: 180, cores: 8, advisory_n_now: 8 });
  ctx.render();
  check("an idle arbiter states both empty sections",
        view.words().includes("no grants are held") &&
        view.words().includes("nothing is waiting"), view.words());

  ctx.setHistory({
    retention_days: 7, days: 7, total: 2,
    stats: { classes: {
      targeted: { runs: 2, gave_up_waiting: 1, forced: 0,
                  no_grant_ends: { timeout: 1 },
                  outcomes: { passed: 1, failed: 1 },
                  wait_seconds: { p50: 12, p90: 90, max: 90 },
                  held_seconds: { p50: 65, p90: 200, max: 200 } },
      sweep: { runs: 0, gave_up_waiting: 0, forced: 0, outcomes: {},
               wait_seconds: {}, held_seconds: {} },
    } },
    entries: [
      { grant_id: "h1", cls: "targeted", session: "s1", label: "pytest tests/test_a.py",
        end: "released", wait_seconds: 12, held_seconds: 65, workers: 2,
        ended_at: "2026-09-28T08:00:00Z",
        result: { outcome: "failed", passed: 30, failed: 2 } },
      { grant_id: "h2", cls: "targeted", session: null, pid: 9, label: "",
        end: "timeout", wait_seconds: 1800, held_seconds: null,
        ended_at: "2026-09-28T07:00:00Z", result: null },
    ],
  });
  ctx.render();
  check("the history states its 7-day retention",
        view.words().includes("Run history (last 7 days)") &&
        view.words().includes("keeps 7 days and drops older entries"), view.words());
  check("history statistics show runs, failures and wait/hold spreads",
        view.words().includes("targeted runs") && view.words().includes("1 failed") &&
        view.words().includes("12s / 1m") && view.words().includes("1m / 3m"),
        view.words());
  // claunch-d4klf: `gave_up_waiting` now counts only timeouts, so the other
  // grant-less rows must be named beside it or they look like they vanished.
  check("history statistics name the grant-less rows behind gave up waiting",
        view.words().includes("1 gave up waiting") &&
        view.words().includes("1 no grant (timeout 1)"), view.words());
  check("each history row shows how it ended and its result",
        withClass("window-history-row").length === 2 &&
        view.words().includes("failed (30 passed, 2 failed)") &&
        view.words().includes("timeout") && view.words().includes("unreported"),
        view.words());

  // Remote borrowing (claunch-ohsyx).
  check("opening also reads the borrowed runs and the peers' queues",
        fetched.includes("/api/window/borrows") && fetched.includes("/api/window/remote"),
        fetched);
  ctx.setCache({ ...snapshot, queue: [
    { grant_id: "q3", cls: "targeted", session: "s2", pid: 22, label: "lent",
      enqueued_at: "2026-08-31T06:02:00Z",
      borrow: { machine: "box2", phase: "testing", since: "2026-08-31T06:03:00Z" } },
  ] });
  ctx.setRemote({ machine: "here", enabled: true, peers: [
    { machine: "box2", queue: [
      { grant_id: "r1", cls: "sweep", label: "their sweep", borrowable: true,
        recipe: { kind: "merge", head: "abcdef0123456789" }, local_workspace: "proj",
        enqueued_at: "2026-08-31T06:02:00Z" },
      { grant_id: "r2", cls: "targeted", label: "dirty run", borrowable: false,
        reason: "the waiter's tree has uncommitted changes" },
    ] },
    { machine: "box3", error: "HTTP 404" },
  ] }, [
    { id: "x1", machine: "box2", cls: "targeted", status: "testing", label: "lent",
      recipe: { kind: "commit" }, started_at: "2026-08-31T06:04:00Z", beat: "ok" },
    { id: "x0", machine: "box2", cls: "sweep", status: "discarded", label: "old",
      error: "lender answered revoked", exit_code: 0 },
  ]);
  ctx.render();
  check("a lent queue row says who borrowed it and what it is doing",
        view.words().includes("borrowed by box2 (testing)"), view.words());
  check("the other machines' rows show the recipe, the refusal and a peer error",
        view.words().includes("Other machines") && view.words().includes("merge abcdef0123") &&
        view.words().includes("uncommitted changes") && view.words().includes("box3: HTTP 404"),
        view.words());
  const borrowButtons = withClass("window-borrow");
  check("only a borrowable row's Borrow button is enabled",
        borrowButtons.length === 2 && !borrowButtons[0].disabled && borrowButtons[1].disabled,
        borrowButtons.map((b) => b.disabled));
  check("borrowed runs list their state, and only an active one can be stopped",
        view.words().includes("Borrowed runs") && view.words().includes("discarded") &&
        view.words().includes("lender answered revoked") &&
        withClass("window-borrows").length === 1 &&
        // one Cancel on the lent queue row, one Stop on the active run
        withClass("window-cancel").length === 2,
        view.words());

  // Worker lanes and the unwindowed rows (claunch-xavjh.1).
  ctx.setRemote(null, []);
  ctx.setHistory(null);
  ctx.setCache({ ...snapshot, lanes: null });
  ctx.render();
  check("lanes off are stated",
        view.words().includes("Worker lanes") && view.words().includes("off"), view.words());
  ctx.setCache(snapshot);
  ctx.render();
  check("a daemon without lanes draws no lane card",
        !view.words().includes("Worker lanes"), view.words());
  ctx.setCache({ ...snapshot,
    lanes: { targeted: 4, sweep: 4, shared: 4, targeted_used: 4, sweep_used: 8 },
    unwindowed: {
      scanned_at: "2026-11-22T10:08:07Z", charged_workers: 1, windowed: 2,
      charges: [{ session: "s1", instance: "", charge: 1 }],
      groups: [{ session: "s1", instance: "", alive: true, processes: 2, workers: 1,
                 rss_bytes: 43 << 20, started_ts: 1, started_at: "t0",
                 sample: "/w/.venv/bin/python -m pytest -q tests/test_a.py tests/test_b.py" }],
    } });
  ctx.render();
  check("the lane card names A/B/C and use per class",
        view.words().includes("A 4 · B 4 · C 4") &&
        view.words().includes("targeted 4 / 8 · sweep 8 / 8"), view.words());
  check("the lane bar shows each lane's use: the sweep's spill fills C",
        view.words().includes("A 4/4") && view.words().includes("B 4/4") &&
        view.words().includes("C 4/4") && withClass("window-lane").length === 3,
        view.words());
  const unwRows = withClass("unwindowed");
  check("an unwindowed group is a grid row with state, owner link and age",
        unwRows.length === 1 && unwRows[0].classes.has("window-row") &&
        unwRows[0].kids.some((k) => k.classes.has("window-rank") && k.text === "live") &&
        unwRows[0].kids.some((k) => k.tag === "a" && k.href === "#/s/s1") &&
        unwRows[0].kids.some((k) => k.classes.has("window-age")),
        unwRows.map((r) => r.words()));
  const cmd = withClass("window-cmd");
  check("the command line is one cell with the whole text in the tooltip",
        cmd.length === 1 && cmd[0].text.includes("tests/test_b.py") &&
        withClass("window-label").some((n) => n.title === cmd[0].text), cmd.map((c) => c.text));
  check("the charge and the runs the window already has are stated",
        view.words().includes("charged 1") &&
        view.words().includes("2 run(s) under the window not listed"), view.words());
  check("no unstyled window-entry rows remain", withClass("window-entry").length === 0);

  // Delayed sweeps (claunch-xavjh.2): every owner's running and waiting
  // jobs, with the operator's stop, stop-and-requeue and cancel.
  check("the page reads the delayed-sweep list on its poll",
        fetched.includes("/api/delayed-sweep?limit=50"), fetched);
  const sweepJobs = {
    total: 2,
    jobs: [
      { job: "j-run", sha: "abc123def456", owner: "s7", issue: "claunch-x1",
        status: "running", priority: -1, background: true, pid: 77, live: true,
        started: Date.now() / 1000 - 125, attempts: 1 },
      { job: "j-wait", sha: "fff000", owner: null, status: "queued",
        priority: 5, background: false, pid: 0, created: Date.now() / 1000 - 30,
        attempts: 2 },
    ],
  };
  ctx.setRoute("/api/delayed-sweep", { ok: true, status: 200, body: sweepJobs });
  ctx.setAnswer({ ok: true, status: 200, body: snapshot });
  if (!ctx.state().open) ctx.open();
  await ctx.refresh();
  check("the list answer is kept", ctx.sweepState().sweeps &&
        ctx.sweepState().sweeps.jobs.length === 2, ctx.sweepState().sweeps);
  check("the section names every job with its owner link and kind",
        view.words().includes("Delayed sweeps") &&
        view.words().includes("j-run · abc123def456 · claunch-x1") &&
        view.words().includes("background") && view.words().includes("repair") &&
        view.words().includes("priority 5") && view.words().includes("attempt 2") &&
        view.words().includes("running 2m") && view.words().includes("waiting 30s") &&
        withClass("window-sweep").some((r) => r.all().some((k) => k.tag === "a" && k.href === "#/s/s7")),
        view.words());
  check("a running job has Stop and requeue and Stop; a waiting one has Cancel",
        withClass("window-sweep-stop-requeue").length === 1 &&
        withClass("window-sweep-stop").length === 1 &&
        withClass("window-sweep-cancel").length === 1,
        [withClass("window-sweep-stop-requeue").length, withClass("window-sweep-stop").length,
         withClass("window-sweep-cancel").length]);
  check("the batching settings card sits in the section",
        withClass("window-sweeps").length === 1 &&
        withClass("window-sweeps")[0].all().some((n) => n.classes.has("sweep-batch-settings")));

  ctx.setRoute("/api/delayed-sweep/j-run/stop",
               { ok: true, status: 200, body: { job: "j-run", requeued: true } });
  withClass("window-sweep-stop-requeue")[0].handlers.click[0]();
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));
  const stopPost = ctx.sweepState().posted.at(-1);
  check("Stop and requeue posts the stop with requeue and a reason",
        stopPost && stopPost.url === "/api/delayed-sweep/j-run/stop" &&
        stopPost.body.requeue === true && stopPost.body.reason, stopPost);

  ctx.setRoute("/api/delayed-sweep/j-wait/cancel",
               { ok: false, status: 409, body: { error: "job j-wait is running; stop it instead" } });
  await ctx.sweepAction("cancel", sweepJobs.jobs[1]);
  check("a refused cancel posts to the cancel route and shows the daemon's error",
        ctx.sweepState().posted.at(-1).url === "/api/delayed-sweep/j-wait/cancel" &&
        view.words().includes("stop it instead"), view.words());
  const postsBefore = ctx.sweepState().posted.length;
  ctx.setConfirm(false);
  await ctx.sweepAction("stop", sweepJobs.jobs[0], false);
  check("a declined confirmation sends nothing",
        ctx.sweepState().posted.length === postsBefore);
  ctx.setConfirm(true);
  ctx.setRoute("/api/delayed-sweep", { ok: false, status: 404, body: {} });
  await ctx.refresh();
  check("a daemon that predates the list draws no section",
        ctx.sweepState().sweeps === null && !view.words().includes("Delayed sweeps"));

  // A person's verdict from the Window page (claunch-az237.8).
  ctx.setPrompt(null);
  const verdictsBefore = ctx.sweepState().posted.length;
  await ctx.verdictAction(snapshot.holders[0], "skip");
  check("Cancel on the verdict confirm sends nothing",
        ctx.sweepState().posted.length === verdictsBefore);
  ctx.setPrompt("slow");
  ctx.setRoute("/api/window/verdict", { ok: true, status: 200, body: { state: "held" } });
  await ctx.verdictAction(snapshot.holders[0], "skip");
  const verdictPost = ctx.sweepState().posted.at(-1);
  check("a confirmed skip posts the grant, the verdict and the reason",
        verdictPost.url === "/api/window/verdict" && verdictPost.body.grant_id === "g1" &&
        verdictPost.body.verdict === "skip" && verdictPost.body.reason === "slow", verdictPost);
  ctx.setRoute("/api/window/verdict",
               { ok: false, status: 409, body: { error: "this run was already judged" } });
  await ctx.verdictAction(snapshot.holders[0], "reject");
  check("a refused verdict shows the daemon's error",
        ctx.state().error === "this run was already judged", ctx.state().error);
  ctx.setRoute("/api/window/verdict");
  const judgedRow = ctx.entry({ ...snapshot.holders[0],
                                verdict: { verdict: "reject", by: "user (web)" } });
  const off = judgedRow.all().filter((n) => n.classes.has("window-verdict"));
  check("a judged run's buttons are off and its tag says how it counts",
        off.length === 3 && // skip, reject, defer (holder 0 is deferrable)
        off.every((b) => b.disabled) &&
        judgedRow.all().some((n) => n.classes.has("window-judged") &&
                             String(n.text).includes("counted as failed")),
        off.map((b) => b.disabled));

  // A run whose requester does not read a verdict (browser_job, a shell's
  // acquire): its buttons are off and a click sends nothing.
  const plainRow = ctx.entry(snapshot.holders[1]);
  const plainOff = plainRow.all().filter((n) => n.classes.has("window-verdict"));
  check("a run that does not read a verdict has all three buttons off, with reasons",
        plainOff.length === 3 && plainOff.every((b) => b.disabled) &&
        plainOff.every((b) => String(b.title).includes("does not read a verdict")),
        plainOff.map((b) => [b.disabled, b.title]));
  const plainBefore = ctx.sweepState().posted.length;
  ctx.setPrompt("slow");
  await ctx.verdictAction(snapshot.holders[1], "skip");
  check("and judging it sends nothing",
        ctx.sweepState().posted.length === plainBefore);

  // The limits card (claunch-lwhat): a number alone is unreadable, so every
  // row says what changing it does, rows are grouped by what the value
  // governs, and the page says why most runs start at -n 1.
  const names = withClass("window-limit-name").map((n) => n.text);
  const notes = withClass("window-limit-note").map((n) => n.text);
  const groupTitles = withClass("window-limits-group-title").map((n) => n.text);
  check("the limits card renders every row of the table",
        withClass("window-limit").length === 10 && names.length === 10 &&
        notes.length === 10,
        [withClass("window-limit").length, names.length, notes.length]);
  check("the limits card is grouped by what the value governs",
        groupTitles.join("|") ===
        "동시에 도는 수|실행 하나가 쓰는 작업자 수|레인별로 남겨 두는 작업자 수|세션당 한도와 대기 순번",
        groupTitles);
  check("every limit row is named in Korean",
        names.every((t) => /[가-힣]/.test(t)) && names.includes("스윕을 시작하는 최소 작업자 수 (-n)"),
        names);
  check("every limit row explains what changing it does",
        notes.every((t) => /[가-힣]/.test(t) && t.length > 20), notes);
  check("the targeted count cap has a row that says 0 leaves it uncapped",
        names.includes("동시에 도는 표적 실행 수 (0 = 제한 없음)") &&
        notes.some((t) => t.includes("0이면 이 상한을 두지 않고")), names);
  check("the confusable labels say whose width or whose wait they are",
        names.includes("레인 A — 표적 실행 전용 작업자 (A+B가 0이면 스윕 독점)") &&
        names.includes("대기 요청의 순번이 오르는 시간 (초, 0 = 끔)") &&
        names.includes("전체 작업자 예산 (0 = 제한 없음)"), names);
  check("the card says the values apply to every daemon on this machine",
        view.words().includes("이 값들은 이 머신의 모든 데몬에 적용됩니다"), view.words());
  // The third term differs by mode: with the lanes on it is the lane's free
  // room, and only with them off does the worker budget come in. Naming the
  // budget as the third term was wrong for the default (claunch-lwhat).
  check("the page explains why most runs start at -n 1",
        view.words().includes("실행이 -n 1로 보이는 이유") &&
        view.words().includes("그 종류가 쓰는 레인의 빈 자리"), view.words());
  // The issue's SCOPE ADD names what the paragraph must carry, one clause each:
  // what RECOMMENDED WORKERS means, the held grants are not reclaimed, and how
  // to run wider (with the change applying from the next grant).
  check("the -n 1 paragraph says RECOMMENDED WORKERS is the next grant's -n",
        view.words().includes("RECOMMENDED WORKERS가 다음 부여가 받을 -n"), view.words());
  check("the -n 1 paragraph says the budget reclaims no held grant",
        view.words().includes("이미 잡힌 부여를 회수하지 않으므로"), view.words());
  check("the -n 1 paragraph names the ways to run wider",
        view.words().includes("Skip으로 회수") &&
        view.words().includes("다음 부여부터 적용"), view.words());
  // A sweep waits for the room; it does not start at whatever is free. Only
  // a lane configured below the floor lowers the start (window.py:1062-1075,
  // 1643-1652 — the reviewer's first reading did not hold, claunch-lwhat).
  check("the narrowest-sweep note says a narrow window waits instead of lowering",
        notes.some((t) => t.includes("그만큼 빌 때까지 기다리며") &&
        t.includes("레인 폭까지 낮춰 시작")),
        notes.filter((t) => t.includes("기다리며")));
  check("an overridden limit is marked and only it can be reset",
        names.includes("스윕 pytest 작업자 수 (-n) (직접 설정)") &&
        withClass("clear").filter((n) => n.text === "Reset").length === 1,
        [names, withClass("clear").map((n) => n.text)]);
  const saveBtn = () => view.all().find((n) => n.text === "Save");
  check("save starts disabled with nothing typed",
        saveBtn() && saveBtn().disabled === true, saveBtn() && saveBtn().disabled);
  const capInput = view.all().find((n) => n.dataset && n.dataset.limit === "sweep_cap");
  check("each row's input carries its bound", capInput &&
        capInput.value === "2" && capInput.min === "1" && capInput.max === "8",
        capInput && [capInput.value, capInput.min, capInput.max]);
  capInput.value = "3";
  capInput.handlers.input[0]();
  ctx.render();
  check("typing a value enables save", saveBtn() && saveBtn().disabled === false);
  const beforeSave = ctx.sweepState().puts.length;
  saveBtn().handlers.click[0]();
  await new Promise((resolve) => setImmediate(resolve));
  const put = ctx.sweepState().puts[beforeSave];
  check("save puts the typed value to the limits endpoint",
        put && put.url === "/api/window/limits" &&
        JSON.stringify(put.body) === JSON.stringify({ limits: { sweep_cap: 3 }, by: "web" }),
        put);
  // The published branch: another daemon's values, read-only, named.
  const published = Object.assign({}, snapshot, { limits_control: Object.assign(
    {}, snapshot.limits_control, { editable: false, source: "published", by: "main" }) });
  ctx.setAnswer({ ok: true, status: 200, body: published });
  await ctx.refresh();
  check("another daemon's limits are read-only and say whose they are",
        view.words().includes("메인 데몬(main)이 정한 값입니다") &&
        view.all().filter((n) => n.tag === "input" && n.disabled).length === 10 &&
        !view.all().some((n) => n.text === "Save"), view.words());
  ctx.setAnswer({ ok: true, status: 200, body: snapshot });

  if (failures) process.exit(1);
  console.log("window_check ok");
})();
