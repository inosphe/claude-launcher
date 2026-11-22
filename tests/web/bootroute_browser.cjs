/* One page, one open() — even when the reader walks in while boot() is still
   reading (claunch-u2xut).

   boot() seeds the page and routes once, at its tail. On a fleet this size the
   reads before that tail take seconds, and a hashchange that lands in that
   window routes on its own. The tail then routed the same address again: the
   page's open() ran twice, threw away what it had read and asked for the same
   thing again.

   Pinned here, in a real browser against the shipped app.js:
     1. a reader who enters #/sysperf while boot() is waiting on /api/daemon
        gets exactly one history read — the hashchange's, with the tail
        standing down;
     2. a reader who arrives at #/sysperf with no hashchange at all (the
        address was there from the start) still gets the page: the tail is
        what routes, and it must keep routing when no change came;
     3. a reader who enters #/sysperf after `booted` is set but before the
        tail routes gets one read too. boot sets `booted` at the top of its
        tail and only then awaits the new-form draft's lender list, so that
        gap is still one the tail would route a second time (claunch-u2xut).
     4. a page opened in that same gap by a pass NO event carries — `go()` to
        the address the URL already has, or the layout listener that routes
        when a wide window turns the detail back into a rail — also gets one
        read. A flag the hashchange listener sets by itself leaves this path
        open, and the tail then drew the page a second time
        (claunch-u2xut.1).

     5. a reader who arrives at #/context or #/timeline with no hashchange
        gets the page while boot() is still reading the dashboard: those
        pages are iframes with their own reads, and on a registry of 4,459
        records the tail they used to wait for came 26 s and more after
        /api/daemon answered (claunch-5cijd.7.1). The tail then routes
        nothing a second time, and a page that renders against the rail's
        caches (#/sysperf here) still waits for the tail. Since
        claunch-5cijd.19 #/context frames nothing: it opens the attention
        path panel at once and the address goes to Home, which the tail
        routes after the rail's reads.

   The fixture holds /api/daemon, which is the answer boot() waits on, so the
   page is inside its boot window until the test releases it. It can also hold
   the new-form draft's lender read, which is what keeps case 3's gap open,
   and the rail's /api/sessions read, which keeps case 5 inside the reads
   that follow /api/daemon. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

let daemonHeld = true;
const daemonWaiters = [];
function holdDaemon() {
  daemonHeld = true;
  daemonWaiters.length = 0;
}
function releaseDaemon() {
  daemonHeld = false;
  while (daemonWaiters.length) daemonWaiters.pop()();
}

/* boot() reads the rail's sessions right after /api/daemon answers, before
   the rest of the dashboard. Holding that read keeps the page past the daemon
   answer and short of its tail (case 5). */
let sessionsHeld = false;
const sessionsWaiters = [];
function holdSessions() {
  sessionsHeld = true;
  sessionsWaiters.length = 0;
}
function releaseSessions() {
  sessionsHeld = false;
  while (sessionsWaiters.length) sessionsWaiters.pop()();
}

/* boot()'s tail sets `booted` and THEN awaits restoreNewFormDraft(), whose
   lender list is an /api/borrow-options read. Holding that read keeps the page
   inside the tail gap for as long as the test needs; unheld it is ~107 ms. */
let borrowReads = 0;
let borrowsHeld = false;
const borrowWaiters = [];
function holdBorrows() {
  borrowsHeld = true;
  borrowReads = 0;
  borrowWaiters.length = 0;
}
function releaseBorrows() {
  borrowsHeld = false;
  while (borrowWaiters.length) borrowWaiters.pop()();
}

// The New tab needs a profile to have a lender row at all: an empty list makes
// syncNewBorrowOptions return before it reads anything.
const PROFILES = {
  profile_options: [{ value: "work:claude", label: "work/claude", profile: "work",
                      harness: "claude", default: true, harness_available: true }],
  profile_selectors: ["work:claude"],
  profiles: ["work"],
  profile_details: [{ name: "work:claude", profile: "work", harness: "claude",
                      explicit: true, harness_available: true }],
  compact_problems: {},
  reasoning_effort_choices: [],
};

const now = Math.floor(Date.now() / 1000);
const usage = [
  { mount: "/", label: "/", total: 1000 * 2 ** 30, used: 450 * 2 ** 30, free: 550 * 2 ** 30,
    pct: 45, inodes: { total: 67108864, used: 66871820, free: 237044, pct: 100 } },
];
const history = Array.from({ length: 60 }, (_, i) => ({
  ts: now - (59 - i) * 5, interval_s: 5, source: "procfs", cpus: 8,
  cpu_pct: 20 + 15 * Math.sin(i / 6), mem_total: 16 * 2 ** 30,
  mem_used: 9 * 2 ** 30, mem_pct: 56.3, load1: 1.5,
  disk_read_bps: 1024 * 1024 * (1 + Math.cos(i / 5)), disk_write_bps: 300 * 1024,
  disk_busy_pct: 12, disks: { sda: { read_bps: 1048576, write_bps: 307200, busy_pct: 12 } },
  usage,
  sessions: { running: 10 + (i % 7), hold: 3, ended: 20 + Math.floor(i / 10) },
}));
const latest = { ...history[history.length - 1], cpu_pct: 93.4 };

// Every /api/sysperf read the page makes, in order. `?history=1` is the page's
// open(); the badge's poll asks for the latest sample alone (`""`) and is not
// counted.
let reads = [];

const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html" };
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    const answer = () => {
      res.setHeader("Content-Type", "application/json");
      if (url.pathname === "/api/sysperf") {
        reads.push(url.search);
        const body = { enabled: true, interval_s: 5, error: null, latest };
        if (url.searchParams.get("history")) {
          Object.assign(body, {
            history, history_max: 720,
            log: { path: "/home/u/.claude-launcher/daemon/logs/sysperf.log",
                   max_bytes: 2097152, backups: 5 },
          });
        }
        return res.end(JSON.stringify(body));
      }
      if (url.pathname === "/api/daemon") {
        return res.end(JSON.stringify({ version: "fixture", boot_id: "test", uptime: 60 }));
      }
      if (url.pathname === "/api/sessions") {
        return res.end(JSON.stringify({ sessions: [], llm_configured: false }));
      }
      if (url.pathname === "/api/profiles") {
        return res.end(JSON.stringify(PROFILES));
      }
      if (url.pathname === "/api/borrow-options") {
        return res.end(JSON.stringify({ options: [], capability: { allowed: false } }));
      }
      res.statusCode = 404;
      res.end("{}");
    };
    if (url.pathname === "/api/daemon" && daemonHeld) { daemonWaiters.push(answer); return; }
    if (url.pathname === "/api/sessions" && sessionsHeld) { sessionsWaiters.push(answer); return; }
    // boot() reads a lender list twice: once while filling the form, and once
    // from the draft restore at the top of its tail. The second is the gap.
    if (url.pathname === "/api/borrow-options" && borrowsHeld && ++borrowReads >= 2) {
      borrowWaiters.push(answer);
      return;
    }
    return answer();
  }
  // The framed pages (#/context, #/timeline) are not what case 5 measures:
  // a blank document stands in for each, so their own reads stay out of it.
  if (url.pathname === "/static/ctxsum/index.html" || url.pathname === "/timeline/") {
    res.setHeader("Content-Type", "text/html");
    return res.end("<!doctype html><title>framed</title>");
  }
  const file = path.join(root, url.pathname === "/" ? "index.html"
    : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", TYPES[path.extname(file)] || "application/octet-stream");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

(async () => {
  await safeListen(server);
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    let page;
    const load = async (hash, opts = {}) => {
      if (opts.daemon === false) releaseDaemon(); else holdDaemon();
      if (opts.holdBorrows) holdBorrows(); else releaseBorrows();
      if (opts.holdSessions) holdSessions(); else releaseSessions();
      reads = [];
      if (page) await page.context().close();
      page = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      if (opts.draft) {
        // A draft an earlier page load left behind: the tail's restore reads it.
        await page.addInitScript((draft) => {
          localStorage.setItem("claunch_new_form:/", JSON.stringify(draft));
        }, opts.draft);
      }
      await page.goto(base + hash);
      if (opts.daemon === false) return;
      // boot() is waiting on the held answer, so the page is inside its boot
      // window and the script has already run.
      await page.waitForFunction(() => typeof booted === "boolean" && booted === false,
                                 null, { timeout: HARNESS_TIMEOUT });
    };
    const release = async () => {
      releaseDaemon();
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      // `booted` is set just before the tail runs, and the tail awaits the new
      // form draft first: let the rest of boot() finish before counting.
      await page.waitForTimeout(500);
    };
    const historyReads = () => reads.filter((r) => r === "?history=1").length;

    // 1. The reader walks to the page while boot() is still reading: one open.
    await load("");
    await page.evaluate(() => { location.hash = "#/sysperf"; });
    await page.waitForSelector("#sysperf-view svg.sysperf-chart", { timeout: HARNESS_TIMEOUT });
    assert.equal(historyReads(), 1, "the hashchange's route opened the page once");
    await release();
    assert.equal(historyReads(), 1,
                 `boot's tail did not open the page a second time (${JSON.stringify(reads)})`);
    assert.equal(await page.evaluate(() => document.getElementById("sysperf-view")
                 .classList.contains("hidden")), false,
                 "the page the reader walked to is still the one on screen");

    // 2. No hashchange at all: the address was there from the start, so boot's
    //    tail is the only thing that can route. It must.
    await load("#/sysperf");
    await release();
    await page.waitForSelector("#sysperf-view svg.sysperf-chart", { timeout: HARNESS_TIMEOUT });
    assert.equal(historyReads(), 1,
                 `the tail routed the page once (${JSON.stringify(reads)})`);
    assert.equal(await page.evaluate(() => document.getElementById("sysperf-view")
                 .classList.contains("hidden")), false,
                 "a page named in the address from the start still opens");

    // 3. A change that lands after `booted` and before the tail routes: the
    //    draft restore is still out on its lender list, so the tail has not
    //    run yet. It must not route over the page the change opened.
    await load("", { daemon: false, holdBorrows: true, draft: { cwd: "/work" } });
    // The parked request is the whole setup: without it the page leaves the gap
    // in ~107 ms and this case would measure nothing. A timeout prints the page
    // state that kept the read from arriving.
    const until = async (fn, why) => {
      const start = Date.now();
      while (!fn()) {
        if (Date.now() - start > HARNESS_TIMEOUT) {
          console.error("state at timeout:", JSON.stringify(await page.evaluate(() => ({
            mode: typeof sessionFormView === "function" ? sessionFormView().mode : "n/a",
            form: !!document.getElementById("new-session"),
            draft: localStorage.getItem("claunch_new_form:/"),
            restored: typeof newFormDraftRestored === "undefined" ? "n/a" : newFormDraftRestored,
            booted: typeof booted === "undefined" ? "n/a" : booted,
          }))), "borrow reads:", borrowReads, "parked:", borrowWaiters.length);
          throw new Error(`timed out waiting for ${why}`);
        }
        await new Promise((r) => setTimeout(r, 50));
      }
    };
    await until(() => borrowWaiters.length >= 1, "the draft restore's lender read");
    assert.equal(await page.evaluate(() => booted), true,
                 "the page is past booted, inside the tail gap");
    await page.evaluate(() => { location.hash = "#/sysperf"; });
    await page.waitForSelector("#sysperf-view svg.sysperf-chart", { timeout: HARNESS_TIMEOUT });
    assert.equal(historyReads(), 1, "the change inside the tail gap opened the page once");
    releaseBorrows();
    await page.waitForTimeout(500);
    assert.equal(historyReads(), 1,
                 `boot's tail did not open it again after the gap (${JSON.stringify(reads)})`);
    assert.equal(await page.evaluate(() => document.getElementById("sysperf-view")
                 .classList.contains("hidden")), false,
                 "the page the reader walked to during the gap is still on screen");

    // 4. A pass that no event carries, inside the same gap. `go()` routes
    //    directly when the URL already says where it is going, and the layout
    //    listener routes directly when a wide window turns the detail back
    //    into a rail. The address is put there with replaceState, which fires
    //    no hashchange, so the only thing that can open this page is a direct
    //    route() — and the tail must still stand down afterwards.
    await load("", { daemon: false, holdBorrows: true, draft: { cwd: "/work" } });
    await until(() => borrowWaiters.length >= 1, "the draft restore's lender read (direct pass)");
    assert.equal(await page.evaluate(() => booted), true,
                 "the page is past booted, inside the tail gap");
    const directEvents = await page.evaluate(() => {
      window.__hashchanges = 0;
      window.addEventListener("hashchange", () => { window.__hashchanges++; });
      history.replaceState(null, "", "#/sysperf");
      go("#/sysperf");   // the URL already says this, so go() routes directly
      return window.__hashchanges;
    });
    assert.equal(directEvents, 0, "the direct pass carried no hashchange");
    await page.waitForSelector("#sysperf-view svg.sysperf-chart", { timeout: HARNESS_TIMEOUT });
    assert.equal(historyReads(), 1, "the direct pass opened the page once");
    assert.equal(await page.evaluate(() => window.__hashchanges), 0,
                 "and no hashchange arrived late to account for it");
    releaseBorrows();
    await page.waitForTimeout(500);
    assert.equal(historyReads(), 1,
                 `boot's tail did not open it again after the direct pass (${JSON.stringify(reads)})`);
    assert.equal(await page.evaluate(() => document.getElementById("sysperf-view")
                 .classList.contains("hidden")), false,
                 "the page the direct pass opened is still the one on screen");

    // 5. Entered directly at a framed page: the frame is up while boot() is
    //    still reading the rail, and the tail adds nothing to it.
    for (const [hash, view, frame] of [["#/timeline", "timeline-view", "iframe.timeline-frame"]]) {
      await load(hash, { holdSessions: true });
      releaseDaemon();
      await until(() => sessionsWaiters.length >= 1, `the rail's sessions read (${hash})`);
      await page.waitForSelector(`#${view} ${frame}`, { state: "attached", timeout: HARNESS_TIMEOUT });
      assert.equal(await page.evaluate(() => booted), false,
                   `${hash}: the frame stands while boot() is still reading`);
      assert.equal(await page.evaluate((v) => document.getElementById(v)
                   .classList.contains("hidden"), view), false, `${hash}: its view is on screen`);
      releaseSessions();
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      await page.waitForTimeout(500);
      assert.equal(await page.evaluate((f) => document.querySelectorAll(f).length, frame), 1,
                   `${hash}: the tail did not frame the page again`);
      assert.equal(await page.evaluate((v) => document.getElementById(v)
                   .classList.contains("hidden"), view), false,
                   `${hash}: the page is still the one on screen after the tail`);
    }
    // #/context opens the attention path panel (claunch-5cijd.19) as boot()
    // starts reading, and the address goes to Home, which the tail routes
    // once the rail's reads are in.
    await load("#/context", { holdSessions: true });
    releaseDaemon();
    await until(() => sessionsWaiters.length >= 1, "the rail's sessions read (#/context)");
    await page.waitForSelector("#attn-panel:not([hidden])", { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.evaluate(() => booted), false, "#/context: the panel stands while boot() is still reading");
    assert.equal(await page.evaluate(() => location.hash), "#/", "#/context: the address went to Home");
    releaseSessions();
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.waitForFunction(() => !document.getElementById("home-view").classList.contains("hidden"), null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.evaluate(() => document.querySelectorAll("iframe.context-frame").length), 0, "#/context frames nothing");
    assert.equal(await page.evaluate(() => document.getElementById("attn-panel").hidden), false, "the panel is still open after the tail");
    // A page drawn from the rail's caches is not routed early: with the same
    // read held, #/sysperf is not opened until the tail.
    await load("#/sysperf", { holdSessions: true });
    releaseDaemon();
    await until(() => sessionsWaiters.length >= 1, "the rail's sessions read (#/sysperf)");
    await page.waitForTimeout(300);
    assert.equal(historyReads(), 0, "#/sysperf waits for the tail");
    releaseSessions();
    await page.waitForSelector("#sysperf-view svg.sysperf-chart", { timeout: HARNESS_TIMEOUT });
    assert.equal(historyReads(), 1, `the tail opened #/sysperf once (${JSON.stringify(reads)})`);

    assert.deepEqual(errors, [], "no page errors");
    console.log("bootroute_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
