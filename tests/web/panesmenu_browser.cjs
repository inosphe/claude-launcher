/* The header's one pane button and its list (claunch-u7mcb.6). The desktop
   header used to carry one button per pane; it now carries one "panes"
   button, and the pane buttons are the sources of the list it opens.

   What is held here, in a real browser with the shipped UI and a fixture
   daemon whose rails say the session has an open question, a plan decision
   waiting and an open thread:

   header   -- at 1400px the session screen's header shows exactly one pane
               control (#term-panesbtn); every HEADER_PANES button but the
               briefing has no box;
   lights   -- with every pane closed, the panes button is lit (has-resource)
               and its title names qa, plan and threads; a thread message the
               browser has not shown turns it amber (has-news);
   list     -- a real click opens #pane-menu under the button with one row per
               pane the session can show, the qa, plan and threads rows lit;
               a row's press opens that pane (the docked split, plan) and
               closes the list; reopened, the plan row is marked open; Escape
               closes it;
   canvas   -- on #/canvas each tile's header shows one pane control too, its
               light follows ITS session (s1 lit, s2 dark), and a row of a
               tile's list opens that session's canvas window, the page staying
               on the canvas.

   The phone's ⋯ menu at 390px is mobileheadermenu_browser.cjs's. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const sessions = ["s101", "s102"].map((name) => ({
  name, status: "running", cwd: "/repo/claunch", project: "claunch",
  harness: "claude", profile: "work", role: "worker",
  created_at: "2026-12-11T08:00:00Z", task: "fixture task",
}));

// The rails the header's lights are read from. Only s101 has anything.
let agentSeq = 5;
const rails = () => ({
  "/api/qa/rail": { sessions: { s101: { unresolved: 1 } } },
  "/api/plan/rail": { sessions: { s101: { waiting: 1 } } },
  "/api/threads/rail": { sessions: { s101: { open: 1, agent_seq: agentSeq } } },
});
const EMPTY = {
  threads: [], questions: [], answers: {}, items: [], steps: [], closure: [],
  plan: null, value: null, sessions: [],
};

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = EMPTY;
    const rail = rails()[url.pathname];
    if (rail) data = rail;
    else if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test", max_channels: 16 };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: false };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

/* The pane controls with a box inside `rootSel`: the panes button and every
   HEADER_PANES control but the briefing, by id (session screen) or data-sh
   (a tile's copy). */
const paneControls = (page, rootSel) => page.evaluate((sel) => {
  const box = document.querySelector(sel);
  const ids = [...Object.keys(HEADER_PANES).filter((id) => id !== "term-brief"), "term-panesbtn"];
  const find = (id) => box.querySelector(`#${id}, [data-sh="${id}"]`);
  return ids.filter((id) => {
    const el = find(id);
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== "hidden";
  });
}, rootSel);

const menu = (page) => page.evaluate(() => {
  const m = document.getElementById("pane-menu");
  if (!m) return { open: false, rows: [] };
  return {
    open: m.matches(":popover-open"),
    top: m.getBoundingClientRect().top,
    rows: [...m.querySelectorAll(".pane-menu-item")].map((r) => ({
      pane: r.dataset.pane, text: r.textContent,
      resource: r.classList.contains("has-resource"), news: r.classList.contains("has-news"),
      open: r.classList.contains("pane-open"),
    })),
  };
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
    });
    const origin = `http://127.0.0.1:${server.address().port}`;
    await page.goto(origin + "/#/s/s101");
    await page.waitForFunction(() => typeof term !== "undefined" && term && term.cols > 0
      && document.body.dataset.page === "terminal", null, { timeout: HARNESS_TIMEOUT });

    // header: one pane control on the bar.
    await page.waitForFunction(() => {
      const b = document.getElementById("term-panesbtn");
      return b && b.getBoundingClientRect().width > 0;
    }, null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual(await paneControls(page, "#term-header"), ["term-panesbtn"],
      "1400px: the header shows pane controls other than the one panes button");

    // lights: every pane closed, the rails' qa / plan / threads light the button.
    await page.evaluate(async () => {
      await refreshQaRail(); await refreshPlanRail(); await refreshThreadsRail();
      syncSessionResourceButtons();
    });
    await page.waitForFunction(() =>
      document.getElementById("term-panesbtn").classList.contains("has-resource"),
    null, { timeout: HARNESS_TIMEOUT });
    let head = await page.evaluate(() => {
      const b = document.getElementById("term-panesbtn");
      return { split: document.body.classList.contains("term-split"), title: b.title,
        news: b.classList.contains("has-news") };
    });
    assert.equal(head.split, false, "a pane is open; the lights must be read with every pane closed");
    for (const word of ["qa", "plan", "threads"]) {
      assert.ok(head.title.includes(word), `the panes button's title does not name ${word}: ${head.title}`);
    }
    assert.equal(head.news, false, "amber before any unread thread message");
    // A thread message past the one this browser showed: amber.
    agentSeq = 6;
    await page.evaluate(async () => { await refreshThreadsRail(); syncSessionResourceButtons(); });
    await page.waitForFunction(() =>
      document.getElementById("term-panesbtn").classList.contains("has-news"),
    null, { timeout: HARNESS_TIMEOUT });

    // list: a real click on the bar's button.
    await page.locator("#term-panesbtn").click();
    await page.waitForFunction(() => document.getElementById("pane-menu")?.matches(":popover-open"),
      null, { timeout: HARNESS_TIMEOUT });
    let m = await menu(page);
    const btnBottom = await page.evaluate(() =>
      document.getElementById("term-panesbtn").getBoundingClientRect().bottom);
    assert.ok(m.top >= btnBottom, `the list (top ${m.top}) is not under the button (bottom ${btnBottom})`);
    assert.equal(await page.getAttribute("#term-panesbtn", "aria-expanded"), "true");
    const row = (pane) => m.rows.find((r) => r.pane === pane);
    for (const pane of ["term-qabtn", "term-planbtn", "term-threadsbtn"]) {
      assert.ok(row(pane), `the list has no ${pane} row: ${JSON.stringify(m.rows.map((r) => r.pane))}`);
      assert.equal(row(pane).resource, true, `the ${pane} row is not lit`);
    }
    assert.equal(row("term-threadsbtn").news, true, "the threads row does not carry the news light");
    assert.equal(row("term-splitbtn").resource, false, "the run row is lit with no run");
    assert.ok(!row("term-chartbtn") && !row("term-fleetbtn"),
      "the list offers a pane this session cannot show (chart, fleet)");
    assert.ok(m.rows.length >= 10, `only ${m.rows.length} rows`);

    // A row's press opens that pane and closes the list.
    await page.locator('#pane-menu .pane-menu-item[data-pane="term-planbtn"]').click();
    await page.waitForFunction(() => document.body.classList.contains("term-split")
      && document.querySelector('#term-wf .split-frame[data-kind="plan"]'),
    null, { timeout: HARNESS_TIMEOUT });
    m = await menu(page);
    assert.equal(m.open, false, "the list stayed open after a row's press");
    assert.equal(await page.getAttribute("#term-panesbtn", "aria-expanded"), "false");
    await page.locator("#term-panesbtn").click();
    await page.waitForFunction(() => document.getElementById("pane-menu")?.matches(":popover-open"),
      null, { timeout: HARNESS_TIMEOUT });
    m = await menu(page);
    assert.equal(row("term-planbtn").open, true, "the plan row is not marked open while plan is up");
    assert.equal(row("term-qabtn").open, false);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.getElementById("pane-menu").matches(":popover-open"),
      null, { timeout: HARNESS_TIMEOUT });
    // The header still shows one pane control with a pane docked.
    assert.deepEqual(await paneControls(page, "#term-header"), ["term-panesbtn"],
      "with a pane docked the header shows pane controls other than the panes button");

    // canvas: each tile has one pane control, lit from its own session.
    await page.setViewportSize({ width: 1600, height: 1000 });
    await page.goto(origin + "/#/canvas?project=claunch");
    await page.waitForFunction(() => document.body.dataset.page === "canvas"
      && globalThis.CanvasPage && typeof sessionsCache !== "undefined"
      && sessionsCache && sessionsCache.length === 2, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { CanvasPage.openTile("s101"); CanvasPage.openTile("s102"); });
    await page.waitForFunction(() => document.querySelectorAll(".canvas-tile").length === 2
      && [...document.querySelectorAll(".canvas-tile")].every(
        (t) => t.querySelector('[data-sh="term-panesbtn"]')), null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(async () => {
      await refreshQaRail(); await refreshPlanRail(); await refreshThreadsRail();
    });
    const tileSel = (n) => `.canvas-tile[data-session="${n}"]`;
    // Each tile's header paints on its own clock (canvas-page.js
    // HEADER_FOCUSED_MS / HEADER_BEHIND_MS).
    await page.waitForFunction((sel) => {
      const b = document.querySelector(sel + ' [data-sh="term-panesbtn"]');
      return b && b.classList.contains("has-resource");
    }, tileSel("s101"), { timeout: HARNESS_TIMEOUT });
    for (const n of ["s101", "s102"]) {
      assert.deepEqual(await paneControls(page, tileSel(n)), ["term-panesbtn"],
        `tile ${n} shows pane controls other than the one panes button`);
    }
    assert.equal(await page.evaluate((sel) => document.querySelector(sel + ' [data-sh="term-panesbtn"]')
      .classList.contains("has-resource"), tileSel("s102")), false,
    "tile s102 is lit by s101's rails");
    const hash = await page.evaluate(() => location.hash);
    // The fixture opens both tiles at the same place, one over the other, so
    // a tile's press is the button's own click (as canvaspanel_browser.cjs
    // does); the list's rows sit in the top layer and take real clicks.
    await page.evaluate((sel) => document.querySelector(sel + ' [data-sh="term-panesbtn"]').click(),
      tileSel("s101"));
    await page.waitForFunction(() => document.getElementById("pane-menu")?.matches(":popover-open"),
      null, { timeout: HARNESS_TIMEOUT });
    m = await menu(page);
    assert.equal(row("term-qabtn").resource, true, "the tile's qa row is not lit");
    await page.locator('#pane-menu .pane-menu-item[data-pane="term-threadsbtn"]').click();
    await page.waitForFunction(() => [...document.querySelectorAll(".canvas-panel")]
      .some((n) => n.dataset.session === "s101"), null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.evaluate(() => location.hash), hash, "a tile's list row left the canvas address");
    assert.equal(await page.evaluate(() => document.body.dataset.page), "canvas");
    // The tile's s102 list is its own: no lit rows.
    await page.evaluate((sel) => document.querySelector(sel + ' [data-sh="term-panesbtn"]').click(),
      tileSel("s102"));
    await page.waitForFunction(() => document.getElementById("pane-menu")?.matches(":popover-open"),
      null, { timeout: HARNESS_TIMEOUT });
    m = await menu(page);
    assert.ok(m.rows.length > 0 && m.rows.every((r) => !r.resource && !r.news),
      `tile s102's list carries lights: ${JSON.stringify(m.rows.filter((r) => r.resource || r.news))}`);

    assert.deepEqual(errors, [], "page errors");
    console.log("panesmenu_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
