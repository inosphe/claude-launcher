/* The two fault feeds are silent on their first answer
   (claunch-0a5nk.1.1.1).

   `refreshLeaderFaults` and `refreshFaultResets` are not in boot()'s refresh
   list, so they first run in the dashboard's first poll tick, seconds after
   the first frame stands. Neither had a first-answer rule, so everything the
   daemon was already holding -- a leader stopped over the weekend, seven
   sessions paused on a usage limit whose reset passed -- arrived as a stack
   of cards on a page that had just been opened. The reader's report was a
   burst on entering the web UI.

   Pinned here, in a real browser against the shipped app.js:
   1. the first answer of each feed writes the history rows and puts up no
      card;
   2. the answer after it raises nothing again for what was already there;
   3. an alert or a pause that appears after the first answer has its card.

   The fixture serves the live shapes: the leader-faults route with one
   stopped leader, the fault-resets route with seven due resets. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const LEADERS = [{
  session: "s29", handle: "s29", meshes: ["claunch"], category: "running",
  fault: {
    kind: "usage_limit", label: "usage limit", harness: "claude",
    message: "You've hit your weekly limit", until: "2026-10-28T00:00:00+00:00",
    resolved_by: "account",
  },
}];

const RESETS = ["s1020", "s6068", "s6069", "s651", "s654", "s664", "s666"].map((s) => ({
  session: s, paused_at: "2026-10-30T06:31:06+00:00", due: true,
  fault: {
    kind: "usage_limit", label: "usage limit", harness: "claude",
    message: "You've hit your weekly limit", reset: "Nov 2, 9am",
    until: "2026-11-02T00:00:00+00:00",
  },
}));

let leaders = LEADERS.slice();
let resets = RESETS.slice();
let pending = [];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions: [], llm_configured: false };
    else if (url.pathname === "/api/leader-faults") {
      data = { alerts: leaders, count: leaders.length };
    } else if (url.pathname === "/api/fault-resets") {
      data = { resets, pending, count: resets.length, pending_count: pending.length };
    } else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) {
      data = [];
    }
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html"
    : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    let page;
    const load = async () => {
      leaders = LEADERS.slice();
      resets = RESETS.slice();
      pending = [];
      if (page) await page.context().close();
      const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } });
      page = await ctx.newPage();
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      // The dashboard's own poll would run these feeds behind the measurement;
      // this file runs each answer by hand so their order is fixed.
      await page.evaluate(() => { window.pollTick = () => {}; });
    };
    const settle = () => page.evaluate(() => new Promise((done) => {
      let n = 4; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    const answer = async () => {
      await page.evaluate(async () => {
        await refreshLeaderFaults();
        await refreshFaultResets();
      });
      await settle();
    };
    const state = () => page.evaluate(() => ({
      cards: [...document.querySelectorAll("#notices .notice")]
        .map((n) => (n.querySelector(".notice-title") || n).textContent.trim()),
      history: noticeHistory.map((e) => e.title),
    }));

    await load();

    // 1. The first answer: every row recorded, no card.
    await answer();
    let s = await state();
    assert.deepEqual(s.cards, [],
      `entering the page put up ${s.cards.length} card(s): ${JSON.stringify(s.cards)}`);
    const leaderRows = s.history.filter((t) => /^leader stopped:/.test(t));
    const resetRows = s.history.filter((t) => /^usage limit (reset|pause):/.test(t));
    assert.deepEqual(leaderRows, ["leader stopped: s29"],
      `the leader already stopped has its row: ${JSON.stringify(leaderRows)}`);
    assert.equal(resetRows.length, RESETS.length,
      `every due reset has its row, got ${resetRows.length}`);
    assert.equal(s.history.length, 1 + RESETS.length,
      `no row beyond those, got ${s.history.length}`);

    // 2. The answer after it raises nothing again for what was already there.
    await answer();
    s = await state();
    assert.deepEqual(s.cards, [],
      `the second answer put up ${s.cards.length} card(s): ${JSON.stringify(s.cards)}`);
    assert.equal(s.history.length, 1 + RESETS.length,
      `and added no row, got ${s.history.length}`);

    // 3. A leader that stops, and a pause, recorded after the first answer.
    leaders = LEADERS.concat([{
      session: "s91", handle: "s91", meshes: ["claunch"], category: "running",
      fault: {
        kind: "usage_limit", label: "usage limit", harness: "claude",
        message: "You've hit your weekly limit", until: "2026-11-09T00:00:00+00:00",
        resolved_by: "account",
      },
    }]);
    pending = [{
      session: "s777", paused_at: "2026-11-10T00:00:00+00:00",
      fault: {
        kind: "usage_limit", label: "usage limit", harness: "claude",
        until: "2026-11-17T00:00:00+00:00", until_stated: true,
      },
    }];
    await answer();
    s = await state();
    const drawn = s.cards.sort();
    assert.equal(s.cards.length, 2,
      `two new alerts put up two cards, got ${s.cards.length}: ${JSON.stringify(s.cards)}`);
    assert.ok(drawn.some((t) => t.includes("s91")), `the new leader's card: ${drawn}`);
    assert.ok(drawn.some((t) => t.includes("s777")), `the new pause's card: ${drawn}`);

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("faultfirst_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
