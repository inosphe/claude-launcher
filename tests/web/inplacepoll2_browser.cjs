/* The second set of pages a poll rebuilt whole now leaves them alone when
   the state is the same, and replaces only what moved when it is not
   (claunch-t3v77.1).

   Measured on the live dashboard with the same answer replayed for 32 s
   (round 1, claunch-t3v77): Reports removed 23,452 elements, Workspaces
   22,920, Profile usage 11,039-17,219, the Board 5,477-10,504, the Window
   3,494-4,008 and Queues 168. Each renderer now asks Morph.same with what it
   draws from and otherwise reconciles its view by component (morph.js), the
   lists down to their rows.

   This drives the shipped page (boot stripped, the page's timers off) with
   the renderers' state set by hand, and checks, per page:
     1. the same state drawn twice removes no element, every element is the
        one drawn before, and every scroll offset in the page stays;
     2. one row changed replaces that row: the list around it, the other rows
        and the scroll offsets stay;
   and for Profile usage, that the countdown nodes the page writes every
   second are the ones on the page after a draw that kept a card and after
   one that replaced it. */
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
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "inplacepoll2" };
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

const T = (m) => new Date(Date.UTC(2026, 10, 20, 1, 0, 0) + m * 60000).toISOString();
const STATUSES = ["open", "in_progress", "in_review", "blocked", "closed"];
const issues = [];
for (let i = 0; i < 60; i++) {
  issues.push({ id: `fx-${i}`, title: `issue ${i} with a title long enough to wrap in a lane`,
    status: STATUSES[i % STATUSES.length], priority: i % 4, assignee: i % 3 ? "w1" : "",
    issue_type: "task", created_at: T(i), updated_at: T(i) });
}
const board = () => ({ root: "/repo", name: "repo", board_exists: true, sessions: [],
  issues: issues.map((x) => ({ ...x })), deps: [] });
const reports = [];
for (let i = 0; i < 40; i++) {
  reports.push({ file: `2026112${i % 10}T0${i % 10}0000Z-fx-${i}.html`, url: `/api/reports/fx-${i}`,
    session: i % 2 ? "w1" : "w2", issue: `fx-${i}`, title: `round ${i}`, size: 1000 + i,
    mtime: Date.UTC(2026, 10, 20) / 1000 - i * 3600, state: "ended" });
}
const queueBoard = () => ({ root: "/repo", name: "repo", lanes: [
  { session: "w1", known: true, issues: issues.slice(0, 12).filter((x) => x.status !== "closed") },
  { session: "w2", known: true, issues: issues.slice(12, 20).filter((x) => x.status !== "closed") },
], unassigned: issues.slice(20, 26).filter((x) => x.status !== "closed") });
const workspaces = [];
for (let i = 0; i < 30; i++) workspaces.push({ name: `ws${i}`, path: `/w/ws${i}`, exists: true });
const grant = (i, cls) => ({ grant_id: `g${i}`, cls, session: `w${i}`, label: `pytest tests/test_${i}.py`,
  acquired_at: T(i), workers: 2 });
const windowState = () => ({ holders: [grant(1, "targeted"), grant(2, "sweep")],
  queue: [3, 4, 5, 6, 7, 8].map((i) => ({ ...grant(i, "targeted"), acquired_at: undefined, enqueued_at: T(i) })),
  caps: { targeted: 2, sweep: 1 }, advisory_n_now: 4, cores: 16, max_wait: 3600, reminder_interval: 900 });

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 600 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      window.setInterval = () => 0;
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    assert.ok(await page.evaluate(() => !!window.Morph), "morph.js is loaded by the page");

    /* Every scroller on the page is scrolled a little; `draw` runs, and the
       result says what was removed and which offsets moved. */
    const during = (viewId, draw) => page.evaluate(async ([viewId, draw]) => {
      const view = document.getElementById(viewId);
      const scrollers = [];
      for (const n of document.querySelectorAll("*")) {
        const oy = getComputedStyle(n).overflowY;
        if ((oy === "auto" || oy === "scroll") && n.scrollHeight > n.clientHeight + 20 && n.offsetParent) {
          n.scrollTop = Math.min(30, n.scrollHeight - n.clientHeight);
          scrollers.push([n, n.scrollTop]);
        }
      }
      const before = new Set(view.querySelectorAll("*"));
      let removed = 0;
      const count = (rs) => rs.forEach((r) => r.removedNodes.forEach((n) => {
        if (n.nodeType === 1) removed += 1 + n.getElementsByTagName("*").length;
      }));
      const mo = new MutationObserver(count);
      mo.observe(document.documentElement, { childList: true, subtree: true });
      await (0, eval)(draw)();
      await new Promise((r) => setTimeout(r, 80));
      count(mo.takeRecords());
      mo.disconnect();
      const after = view.querySelectorAll("*");
      let keptEls = 0;
      for (const n of after) if (before.has(n)) keptEls++;
      return {
        removed, keptEls, total: after.length, scrolled: scrollers.length,
        moved: scrollers.filter(([n, top]) => !n.isConnected || n.scrollTop !== top)
          .map(([n, top]) => `${n.id || n.className} ${top}->${n.isConnected ? n.scrollTop : "gone"}`),
      };
    }, [viewId, draw.toString()]);
    const same = async (name, viewId, draw) => {
      await page.evaluate(draw);
      const r = await during(viewId, draw);
      assert.ok(r.total > 20, `${name}: the page drew something (${JSON.stringify(r)})`);
      assert.equal(r.removed, 0, `${name}: the same state twice removes nothing (${JSON.stringify(r)})`);
      assert.equal(r.keptEls, r.total, `${name}: every element is the one drawn before`);
      assert.deepEqual(r.moved, [], `${name}: every scroll offset stays (${r.scrolled} scrolled)`);
      return r;
    };
    /* One row changed: the nodes matching `rowSel` that do not carry `changed`
       are the same nodes after the draw, and the containers too. */
    const oneRow = (viewId, keep, change) => page.evaluate(async ([viewId, keep, change]) => {
      const view = document.getElementById(viewId);
      const pick = () => [...view.querySelectorAll(keep)];
      const was = pick();
      const containers = [...view.querySelectorAll('[data-morph="children"]')];
      for (const c of containers) if (c.scrollHeight > c.clientHeight + 20) c.scrollTop = 20;
      const tops = containers.map((c) => c.scrollTop);
      await (0, eval)(change)();
      const now = pick();
      return {
        rows: was.length,
        rowsKept: was.filter((n) => n.isConnected).length,
        fresh: now.filter((n) => !was.includes(n)).length,
        containersKept: containers.filter((c) => c.isConnected).length, containers: containers.length,
        topsKept: containers.filter((c, i) => c.isConnected && c.scrollTop === tops[i]).length,
      };
    }, [viewId, keep, change.toString()]);

    /* ---- Board --------------------------------------------------------- */
    await page.evaluate((b) => {
      showView("beads");
      beadsOpen = true;
      beadsSection = "board";
      beadsWorkspace = "/repo";
      beadsLayout = "lanes";
      beadsFilter = "all";
      beadsCache = { boards: [b] };
    }, board());
    await same("board", "beads-view", () => renderBeads());
    assert.ok(await page.locator("#beads-view .beads-card").count() > 30, "board: the cards are drawn");
    let r = await oneRow("beads-view", ".beads-card", () => {
      const b = beadsCache.boards[0];
      beadsCache = { boards: [{ ...b, issues: b.issues.map((x) => (x.id === "fx-7" ? { ...x, title: "renamed" } : x)) }] };
      renderBeads();
    });
    assert.equal(r.fresh, 1, `board: one issue changed is one new card (${JSON.stringify(r)})`);
    assert.equal(r.rowsKept, r.rows - 1, `board: the other cards are the same nodes (${JSON.stringify(r)})`);
    assert.equal(r.containersKept, r.containers, `board: the lanes are the same nodes (${JSON.stringify(r)})`);
    assert.equal(r.topsKept, r.containers, `board: the lanes keep their scroll (${JSON.stringify(r)})`);

    /* ---- Queues -------------------------------------------------------- */
    await page.evaluate((q) => {
      beadsSection = "queues";
      beadsQueues = { statuses: ["open", "in_progress", "in_review", "blocked"], boards: [q] };
    }, queueBoard());
    await same("queues", "beads-view", () => renderBeads());

    /* ---- Reports ------------------------------------------------------- */
    await page.evaluate((rows) => {
      beadsSection = "reports";
      reportsCache = rows;
      reportsState = "all";
    }, reports);
    await same("reports", "beads-view", () => renderBeads());
    r = await oneRow("beads-view", ".reports-row", () => {
      reportsCache = [{ ...reportsCache[0], file: "20261124T000000Z-fx-new.html", title: "a new round",
        url: "/api/reports/fx-new" }, ...reportsCache];
      renderBeads();
    });
    assert.equal(r.fresh, 1, `reports: a new report is one new row (${JSON.stringify(r)})`);
    assert.equal(r.rowsKept, r.rows, `reports: the rows already there stay (${JSON.stringify(r)})`);
    assert.equal(r.containersKept, r.containers, `reports: the list is the same node (${JSON.stringify(r)})`);

    /* ---- Workspaces ---------------------------------------------------- */
    await page.evaluate((list) => {
      beadsOpen = false;
      showView("workspaces");
      wsOpen = true;
      wsSection = "workspaces";
      workspacesCache = list;
    }, workspaces);
    await same("workspaces", "workspaces-view", () => renderWorkspaces());
    r = await oneRow("workspaces-view", ".ws-row", () => {
      workspacesCache = workspacesCache.map((w) => (w.name === "ws4" ? { ...w, exists: false } : w));
      renderWorkspaces();
    });
    assert.equal(r.fresh, 1, `workspaces: one workspace changed is one new row (${JSON.stringify(r)})`);
    assert.equal(r.rowsKept, r.rows - 1, `workspaces: the other rows are the same nodes (${JSON.stringify(r)})`);

    /* ---- Window -------------------------------------------------------- */
    await page.evaluate((w) => {
      wsOpen = false;
      showView("window");
      windowPageOpen = true;
      windowCache = w;
    }, windowState());
    await same("window", "window-view", () => renderWindow());
    r = await oneRow("window-view", ".window-row", () => {
      windowCache = { ...windowCache, holders: [...windowCache.holders,
        { grant_id: "g9", cls: "targeted", session: "w9", label: "a new grant", acquired_at: windowCache.holders[0].acquired_at }] };
      renderWindow();
    });
    assert.equal(r.fresh, 1, `window: a new grant is one new row (${JSON.stringify(r)})`);
    assert.equal(r.rowsKept, r.rows, `window: the rows already there stay (${JSON.stringify(r)})`);
    // An age under a minute is drawn per second: the clock is an input there.
    const ticked = await page.evaluate(async () => {
      windowCache = { ...windowCache, holders: [{ ...windowCache.holders[0], acquired_at: new Date().toISOString() }] };
      renderWindow();
      const age = () => document.querySelector("#window-view .window-row .window-age").textContent;
      const first = age();
      await new Promise((r) => setTimeout(r, 1100));
      renderWindow();
      return [first, age()];
    });
    assert.notEqual(ticked[0], ticked[1], `window: a fresh grant's age follows the clock (${ticked})`);

    /* ---- Profile usage ------------------------------------------------- */
    await page.evaluate(() => {
      windowPageOpen = false;
      showView("profile-usage");
      const P = ProfileUsagePage._test;
      const s = P.state;
      s.open = true;
      s.loaded = true;
      s.targets = [];
      for (let i = 0; i < 8; i++) {
        const key = `p${i}/anthropic`;
        s.targets.push({ key, profile: `p${i}`, provider: "anthropic", harness: "claude", supported: true });
        s.nextAt.set(key, Date.now() / 1000 + 600 + i);
        s.values.set(key, { data: { source: "ratelimit-headers", windows: [
          { name: "five_hour", utilization: 10 + i, resets_at: new Date(Date.now() + 3 * 3600e3).toISOString() },
          { name: "seven_day", utilization: 20 + i }] }, updatedAt: Date.now() / 1000 - 120, error: "" });
      }
    });
    await same("profile-usage", "profile-usage-view", () => ProfileUsagePage._test.render());
    const countdowns = await page.evaluate(() => {
      const s = ProfileUsagePage._test.state;
      const cards = [...document.querySelectorAll("#profile-usage-view .profile-usage-card")];
      const kids = new Set(cards.flatMap((c) => [...c.children]));
      // One key's reading moves: its card is drawn again, the others stay.
      const key = "p3/anthropic";
      const v = s.values.get(key);
      s.values.set(key, { ...v, data: { ...v.data, windows: [{ ...v.data.windows[0], utilization: 77 }, v.data.windows[1]] } });
      ProfileUsagePage._test.render();
      ProfileUsagePage._test.tick();
      const live = [...s.countdowns].map(([k, n]) => ({ k, connected: n.isConnected,
        inView: document.getElementById("profile-usage-view").contains(n), text: n.textContent }));
      const freshLines = cards.flatMap((c) => [...c.children]).filter((n) => !kids.has(n)).length;
      return { cardsKept: cards.filter((c) => c.isConnected).length, cards: cards.length, freshLines, live };
    });
    // A card is a kept container (its parts are reconciled), so every card
    // stays, the moved one included; the moved window line is new.
    assert.equal(countdowns.cardsKept, countdowns.cards, `profile-usage: the cards stay (${JSON.stringify(countdowns)})`);
    assert.equal(countdowns.freshLines, 1, `profile-usage: the moved reading is one new line (${JSON.stringify(countdowns)})`);
    assert.equal(countdowns.live.length, 8, "profile-usage: every card's countdown is known");
    for (const c of countdowns.live) {
      assert.ok(c.connected && c.inView, `profile-usage: ${c.k}'s countdown is the node on the page`);
      assert.match(c.text, /^next read in \d+:\d\d$/, `profile-usage: ${c.k}'s countdown is written (${c.text})`);
    }

    assert.deepEqual(errors, []);
    console.log("inplacepoll2_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
