/* The Reports filter bar is reconciled part by part, its pickers option by
   option (claunch-t3v77.6).

   Before, the bar was one component: a poll whose rows added or dropped a
   session or an issue replaced the whole bar -- the session picker carries
   one option per session that ever filed, and the measured page removed
   ~3,100 elements per such poll. Now a new session is one new option.

   A <select> keeps two records of its choice: the `selected` attribute (what
   the build says) and the select's own selectedness (what the reader
   picked). This drives the shipped page and checks both stay with the
   reader:
     1. a poll that adds a session keeps the bar, the pickers and every option
        already there, and inserts one option;
     2. a pick made in the picker survives later polls that add and drop
        options, and the attribute follows it;
     3. while a picker has focus the poll leaves the view alone (formInUse),
        and the next poll after it loses focus brings the change in;
     4. a picked session whose last report left the list stays offered and
        chosen, so the picker still says what the table is narrowed by. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "reportsfilter" };
    else if (url.pathname === "/api/sessions") data = { sessions: [] };
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    let body = fs.readFileSync(file);
    if (file.endsWith("app.js")) body = String(body).replace(/^boot\(\);$/m, '');
    res.end(body);
  } catch { res.statusCode = 404; res.end(); }
});

// 300 sessions, one report each, plus a few issues: the picker is long
// enough that a replaced bar is plain in the count.
const row = (i, session = `w${String(i).padStart(3, "0")}`) => ({
  file: `20261120T${String(i % 24).padStart(2, "0")}0000Z-fx-${i}.html`, url: `/api/reports/fx-${i}`,
  session, issue: `fx-${i % 7}`, title: `round ${i}`, size: 1000 + i,
  at: "2026-11-20T01:00:00Z", session_status: "exited" });
const ROWS = Array.from({ length: 300 }, (_, i) => row(i));

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  let checks = 0;
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      window.setInterval = () => 0;
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    assert.ok(await page.evaluate(() => !!window.Morph), "morph.js is loaded by the page");
    await page.evaluate((rows) => {
      showView("beads");
      beadsOpen = true;
      beadsSection = "reports";
      reportsCache = rows;
      reportsState = "all";
      reportsSession = "";
      reportsIssue = "";
      renderBeads();
    }, ROWS);

    /* A poll: new rows, drawn the way the page's poll draws them. It reports
       what it removed and which of the bar's nodes are the ones from before. */
    const poll = (rows) => page.evaluate((rows) => {
      const bar = document.querySelector("#beads-view .reports-filters");
      const sel = bar && bar.querySelector(".reports-pick");
      const opts = sel ? [...sel.options] : [];
      let removed = 0;
      const mo = new MutationObserver((rs) => rs.forEach((r) => r.removedNodes.forEach((n) => {
        if (n.nodeType === 1) removed += 1 + n.getElementsByTagName("*").length;
      })));
      mo.observe(document.getElementById("beads-view"), { childList: true, subtree: true });
      reportsCache = rows;
      renderBeads();
      mo.takeRecords().forEach((r) => r.removedNodes.forEach((n) => {
        if (n.nodeType === 1) removed += 1 + n.getElementsByTagName("*").length;
      }));
      mo.disconnect();
      const bar2 = document.querySelector("#beads-view .reports-filters");
      const sel2 = bar2.querySelector(".reports-pick");
      return {
        removed, barKept: bar === bar2, selKept: sel === sel2,
        optsKept: opts.filter((o) => o.isConnected && o.parentNode === sel2).length, opts: opts.length,
        optsNow: sel2.options.length, value: sel2.value, picked: reportsSession,
        attr: [...sel2.options].filter((o) => o.hasAttribute("selected")).map((o) => o.value),
        rows: document.querySelectorAll("#beads-view .reports-row").length,
        offered: [...sel2.options].map((o) => o.value),
        focused: document.activeElement === sel2,
      };
    }, rows);

    /* 1. a new session's first report */
    let r = await poll([row(900, "w-new"), ...ROWS]);
    assert.equal(r.barKept, true, `a new session keeps the bar (${JSON.stringify(r)})`); checks++;
    assert.equal(r.selKept, true, "and the session picker"); checks++;
    assert.equal(r.optsKept, r.opts, `and every option already there (${r.optsKept}/${r.opts})`); checks++;
    assert.equal(r.optsNow, r.opts + 1, "and inserts one option"); checks++;
    assert.ok(r.removed < 50, `a poll that adds a session removes a few elements, not the bar (${r.removed})`); checks++;

    /* 2. the reader picks a session in the picker */
    const pick = page.locator("#beads-view .reports-pick").first();
    await pick.selectOption("w007");
    await pick.evaluate((e) => e.blur());
    await page.evaluate(() => renderBeads());
    r = await poll([row(901, "w-new2"), row(900, "w-new"), ...ROWS.slice(1)]);
    assert.deepEqual([r.value, r.picked, r.attr], ["w007", "w007", ["w007"]],
      `a pick survives a poll that adds and drops options (${JSON.stringify(r)})`); checks++;
    assert.equal(r.rows, 1, "and the table is narrowed by it"); checks++;
    await pick.selectOption("");
    await pick.evaluate((e) => e.blur());
    await page.evaluate(() => renderBeads());
    r = await poll([row(901, "w-new2"), ...ROWS]);
    assert.deepEqual([r.value, r.picked, r.attr], ["", "", [""]],
      `picking "every session" moves the attribute back (${JSON.stringify(r)})`); checks++;
    assert.equal(r.rows, 301, "and every row is drawn again"); checks++;

    /* 3. a focused picker holds the view; the poll after it lets go draws */
    await pick.focus();
    r = await poll([row(902, "w-new3"), ...ROWS]);
    assert.equal(r.focused, true, "the picker keeps focus through a poll"); checks++;
    assert.equal(r.offered.includes("w-new3"), false,
      `while it has focus the options stay as they were (${r.optsNow} options)`); checks++;
    await pick.evaluate((e) => e.blur());
    r = await poll([row(902, "w-new3"), ...ROWS]);
    assert.deepEqual([r.offered.includes("w-new3"), r.offered.includes("w-new2")], [true, false],
      "the next poll after focus leaves brings the new list"); checks++;
    assert.equal(r.optsKept, r.opts - 1, `keeping the options both lists share (${JSON.stringify(r).slice(0, 300)})`); checks++;

    /* 4. the picked session's last report leaves */
    await pick.selectOption("w010");
    await pick.evaluate((e) => e.blur());
    await page.evaluate(() => renderBeads());
    r = await poll(ROWS.filter((x) => x.session !== "w010"));
    assert.deepEqual([r.value, r.picked], ["w010", "w010"],
      `a picked session with no report left stays chosen (${JSON.stringify(r)})`); checks++;
    assert.equal(r.rows, 0, "and the table says nothing matches"); checks++;
    assert.ok(await page.locator("#beads-view").getByText("nothing matches").count() > 0, "nothing matches is said"); checks++;

    assert.deepEqual(errors, []); checks++;
    console.log(`${checks} reports filter checks passed`);
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
