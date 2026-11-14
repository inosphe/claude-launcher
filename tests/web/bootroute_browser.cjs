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
        what routes, and it must keep routing when no change came.

   The fixture holds /api/daemon, which is the answer boot() waits on, so the
   page is inside its boot window until the test releases it. */
const assert = require("node:assert/strict");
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
      if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles|projects|session-sims|qa|vm-requests|wrapup|plan|threads|model-prices)$/.test(url.pathname)) {
        return res.end(JSON.stringify([]));
      }
      res.statusCode = 404;
      res.end("{}");
    };
    if (url.pathname === "/api/daemon" && daemonHeld) { daemonWaiters.push(answer); return; }
    return answer();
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
  const browser = await chromium.launch({ headless: true });
  try {
    const errors = [];
    let page;
    const load = async (hash) => {
      holdDaemon();
      reads = [];
      if (page) await page.context().close();
      page = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(base + hash);
      // boot() is waiting on the held answer, so the page is inside its boot
      // window and the script has already run.
      await page.waitForFunction(() => typeof booted === "boolean" && booted === false,
                                 null, { timeout: 10000 });
    };
    const release = async () => {
      releaseDaemon();
      await page.waitForFunction(() => booted === true, null, { timeout: 15000 });
      // `booted` is set just before the tail runs, and the tail awaits the new
      // form draft first: let the rest of boot() finish before counting.
      await page.waitForTimeout(500);
    };
    const historyReads = () => reads.filter((r) => r === "?history=1").length;

    // 1. The reader walks to the page while boot() is still reading: one open.
    await load("");
    await page.evaluate(() => { location.hash = "#/sysperf"; });
    await page.waitForSelector("#sysperf-view svg.sysperf-chart", { timeout: 15000 });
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
    await page.waitForSelector("#sysperf-view svg.sysperf-chart", { timeout: 15000 });
    assert.equal(historyReads(), 1,
                 `the tail routed the page once (${JSON.stringify(reads)})`);
    assert.equal(await page.evaluate(() => document.getElementById("sysperf-view")
                 .classList.contains("hidden")), false,
                 "a page named in the address from the start still opens");

    assert.deepEqual(errors, [], "no page errors");
    console.log("bootroute_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
