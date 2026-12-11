/* The docked pane's group tabs (claunch-u7mcb.3). A pane docked in the
   column carries the session's other panes as tabs on its frame head, so a
   reader moves between panes without going back up to the header.

   What is held here, in a real browser with the shipped UI and a fixture
   daemon:

   - at 1400px, docking a pane (the header's ⬒ run) draws the group on its
     frame head, with the docked pane's tab selected and the lead's plain
     title put away;
   - a group tab swaps the docked pane: one frame in the column, of the new
     kind, and the session's layout remembers it; the active tab's press
     closes the split as the header button does;
   - the talk pane's own tabs (threads, QA) are not named twice: with the
     conversation pane docked the group leaves threads and qa out;
   - the tabs wear the header buttons' lights (has-news);
   - floating windows draw no group (each window is one kind), and the phone
     overlay draws none either (the phone has #mobile-pane-row). */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const sessions = [{
  name: "s101", status: "running", cwd: "/repo/claunch",
  harness: "claude", profile: "work", role: "worker",
  created_at: "2026-11-06T08:00:00Z", task: "fixture task",
}];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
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
    await page.waitForTimeout(400);
    const settle = () => page.waitForTimeout(350);
    const press = (id) => page.evaluate((i) => document.getElementById(i).click(), id);

    const read = () => page.evaluate(() => {
      const wf = document.getElementById("term-wf");
      const frames = [...wf.querySelectorAll(".split-frame")];
      const f = frames[0] || null;
      const group = f ? f.querySelector(".split-frame-group") : null;
      const title = f ? f.querySelector(".split-frame-lead > .split-frame-title") : null;
      const shown = (e) => !!e && getComputedStyle(e).display !== "none"
        && e.getBoundingClientRect().width > 0;
      return {
        split: document.body.classList.contains("term-split"),
        frames: frames.length,
        kind: f ? f.dataset.kind : null,
        group: shown(group),
        title: shown(title),
        tabs: group ? [...group.querySelectorAll(".split-frame-tab")].map((b) => ({
          kind: b.dataset.pane, selected: b.getAttribute("aria-selected"),
          news: b.classList.contains("has-news"),
        })) : [],
        layout: JSON.parse(localStorage.getItem(SESSLAYOUT_KEY) || "{}").s101 || {},
        floatGroups: [...document.querySelectorAll(".float-win .split-frame-group")]
          .filter((g) => shown(g)).length,
        floatWins: document.querySelectorAll(".float-win .split-frame").length,
      };
    });

    // Dock ⬒ run from the header.
    await press("term-splitbtn");
    await settle();
    let r = await read();
    assert.equal(r.split, true, "the header's run press did not dock a pane");
    assert.equal(r.kind, "run");
    assert.equal(r.group, true, "1400px: the docked frame has no group tabs");
    assert.equal(r.title, false, "the lead's title is still drawn beside the group");
    assert.deepEqual(r.tabs.filter((t) => t.selected === "true").map((t) => t.kind), ["run"],
      "the selected group tab is not the docked pane");
    assert.ok(r.tabs.length >= 3, `only ${r.tabs.length} tab(s) in the group`);
    const kinds = r.tabs.map((t) => t.kind);
    assert.equal(kinds[0], "chat", `the talk panes do not lead the group (${kinds})`);

    // A group tab swaps the docked pane.
    await page.locator('#term-wf .split-frame-tab[data-pane="plan"]').click();
    await settle();
    r = await read();
    assert.equal(r.frames, 1, `${r.frames} frames in the column after a group tab press`);
    assert.equal(r.kind, "plan", `the group tab docked ${r.kind}, not plan`);
    assert.equal(r.layout.pane, "plan", "the layout does not remember the swapped pane");
    assert.deepEqual(r.tabs.filter((t) => t.selected === "true").map((t) => t.kind), ["plan"],
      "the selected tab did not follow the swap");

    // The tabs wear the header buttons' lights.
    await page.evaluate(() => {
      document.getElementById("term-clibtn").classList.add("has-news");
      frameGroupPaint();
    });
    r = await read();
    assert.equal(r.tabs.find((t) => t.kind === "cli")?.news, true,
      "the cli tab does not wear the header button's has-news light");
    await page.evaluate(() => {
      document.getElementById("term-clibtn").classList.remove("has-news");
      frameGroupPaint();
    });

    // The conversation pane's own tabs are not named twice.
    await page.locator('#term-wf .split-frame-tab[data-pane="chat"]').click();
    await settle();
    await press("term-threadsbtn");
    await settle();
    r = await read();
    assert.ok(["threads", "qa", "both"].includes(r.kind), `the threads press docked ${r.kind}`);
    assert.equal(r.group, true, "the talk pane's frame has no group");
    assert.ok(!r.tabs.some((t) => t.kind === "threads" || t.kind === "qa"),
      `the group names threads/qa beside the talk pane's own tabs (${r.tabs.map((t) => t.kind)})`);

    // The active tab's press closes the split, as the header button does.
    await page.locator('#term-wf .split-frame-tab[data-pane="chat"]').click();
    await settle();
    r = await read();
    assert.equal(r.kind, "chat");
    await page.locator('#term-wf .split-frame-tab[data-pane="chat"]').click();
    await settle();
    r = await read();
    assert.equal(r.split, false, "the active tab's press did not close the split");

    // Floating windows draw no group.
    await press("term-splitbtn");
    await settle();
    await page.locator("#term-wf .split-frame-floatbox").check();
    await settle();
    r = await read();
    assert.ok(r.floatWins >= 1, "float mode opened no window");
    assert.equal(r.floatGroups, 0, "a floating window draws group tabs");
    await page.locator(".float-win .split-frame-floatbox").first().uncheck();
    await settle();

    // The phone overlay draws none (the phone has #mobile-pane-row).
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(500);
    await page.locator('#mobile-pane-row .mobile-pane-tab[data-pane="plan"]').click();
    await settle();
    r = await read();
    assert.equal(r.kind, "plan", "the phone row did not open plan");
    assert.equal(r.group, false, "the phone overlay's frame draws group tabs");

    assert.deepEqual(errors, []);
    console.log("framegroup_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
