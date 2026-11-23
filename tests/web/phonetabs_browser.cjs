/* claunch-8czp7.1: at compact width (<= 820px) #session-tabs is one row that
   scrolls sideways, the active tab is scrolled into view, and only the
   active tab carries the 📌 · 👁 · ✕ buttons. At desktop width the bar still
   wraps; its buttons follow claunch-8czp7.9 (desktoptabs_browser.cjs). Full shipped UI against a local
   fixture daemon; no real session is controlled. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");
// 17 tabs, the count in the report that opened the issue (9 wrapped rows).
const names = Array.from({ length: 17 }, (_, i) => `sess-${String(i + 1).padStart(2, "0")}`);
const sessions = names.map((name) => ({
  name, status: "exited", paused_at: "2026-09-18T00:00:00Z", cwd: "/repo", harness: "codex",
}));
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: false };
    else if (url.pathname.endsWith("/capture")) data = { lines: ["Session snapshot"] };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    res.end(JSON.stringify(data));
    return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

async function measure(page) {
  return page.evaluate(() => {
    const bar = document.getElementById("session-tabs");
    const b = bar.getBoundingClientRect();
    const tabs = [...bar.querySelectorAll(".session-tab")].map((el) => {
      const r = el.getBoundingClientRect();
      const shown = [...el.querySelectorAll("button")]
        .filter((x) => getComputedStyle(x).display !== "none").length;
      return { name: el.dataset.name, active: el.classList.contains("active"),
               top: r.top, left: r.left, right: r.right, height: r.height, shown };
    });
    return { bar: { top: b.top, left: b.left, right: b.right, height: b.height,
                    scrollLeft: bar.scrollLeft, scrollWidth: bar.scrollWidth,
                    clientWidth: bar.clientWidth },
             tabs, docOverflow: document.documentElement.scrollWidth - innerWidth };
  });
}

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript((pins) => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      localStorage.setItem("claunch_session_pins:/", JSON.stringify(pins));
    }, names);
    const origin = `http://127.0.0.1:${server.address().port}`;
    async function visit(name) {
      await page.evaluate((n) => { location.hash = `#/s/${n}`; }, name);
      await page.waitForFunction((n) =>
        document.querySelector(`.session-tab[data-name="${n}"]`)?.classList.contains("active"), name);
      // the FLIP motion (animateSessionTabs) moves boxes for 220ms; measure
      // the settled layout
      await page.waitForFunction(() => !document.getAnimations().some((a) =>
        a.effect?.target?.closest?.("#session-tabs")));
    }
    await page.goto(`${origin}/#/s/${names[0]}`);
    await page.locator(`.session-tab[data-name="${names[16]}"]`).waitFor({ state: "attached" });
    await visit(names[0]);

    // ---- compact width: one row ----
    let m = await measure(page);
    assert.equal(m.tabs.length, 17, "all 17 pinned tabs are drawn");
    const tabH = Math.max(...m.tabs.map((t) => t.height));
    const heights = new Set(m.tabs.map((t) => Math.round(t.height)));
    assert.equal(heights.size, 1, `active and inactive tabs are one height (${[...heights].join(",")})`);
    const tops = new Set(m.tabs.map((t) => Math.round(t.top)));
    assert.equal(tops.size, 1, `tabs sit on one row (tops: ${[...tops].join(",")})`);
    // one tab row plus the bar's 5px padding top and bottom and its 1px border
    assert(m.bar.height <= tabH + 12, `bar height ${m.bar.height} <= one row (${tabH} + 12)`);
    assert(m.bar.scrollWidth > m.bar.clientWidth, "the row overflows sideways instead of wrapping");
    assert(m.docOverflow <= 0, `page has no horizontal overflow (${m.docOverflow})`);

    // ---- only the active tab carries its buttons ----
    for (const t of m.tabs) {
      assert.equal(t.shown, t.active ? 3 : 0,
                   `${t.name}: ${t.active ? "active tab shows 📌 👁 ✕" : "inactive tab shows no button"}`);
    }

    // ---- the active tab is scrolled into view ----
    const inView = (mm, name) => {
      const t = mm.tabs.find((x) => x.name === name);
      return t.left >= mm.bar.left - 1 && t.right <= mm.bar.right + 1;
    };
    await visit(names[16]);
    m = await measure(page);
    assert(m.bar.scrollLeft > 0, "opening the last tab scrolls the bar");
    assert(inView(m, names[16]), "the last tab, now active, is inside the bar");
    await visit(names[8]);
    m = await measure(page);
    assert(inView(m, names[8]), "a middle tab, now active, is inside the bar");
    // A rebuild that does not move the active tab out of view keeps the
    // position (the bar is emptied and refilled on every rebuild).
    const kept = m.bar.scrollLeft;
    await page.evaluate(() => {
      const bar = document.getElementById("session-tabs");
      bar._signature = null;
      renderSessionTabs();
    });
    m = await measure(page);
    assert.equal(m.bar.scrollLeft, kept, "a rebuild keeps the scroll position");
    // The leftmost tab is scrolled out of view at this point; opening it
    // (from the rail, a link, the hash) brings it back into the bar.
    const hidden = m.tabs.find((t) => t.right <= m.bar.left);
    assert(hidden, "some tab is scrolled out on the left");
    await visit(hidden.name);
    m = await measure(page);
    assert(inView(m, hidden.name), `${hidden.name}, scrolled out before, is inside the bar once active`);
    // The user swipes the bar so the active tab is off screen; a rebuild for
    // another session's state (the poll) must not scroll back to it.
    const swiped = await page.evaluate((n) => {
      const bar = document.getElementById("session-tabs");
      bar.scrollLeft = 0;
      const rec = sessionsCache.find((s) => s.name === n);
      rec.status = rec.status === "busy" ? "exited" : "busy";
      const before = bar._signature;
      renderSessionTabs();
      return { rebuilt: bar._signature !== before, left: bar.scrollLeft };
    }, names[3]);
    assert(swiped.rebuilt, "the status change rebuilt the bar");
    await page.waitForFunction(() => !document.getAnimations().some((a) =>
      a.effect?.target?.closest?.("#session-tabs")));
    m = await measure(page);
    assert.equal(m.bar.scrollLeft, 0,
                 `a rebuild that leaves the active tab where it was keeps the swiped position (${swiped.left})`);
    assert(!inView(m, hidden.name), "the active tab stays off screen after an unrelated rebuild");

    // ---- desktop width: the bar wraps instead of scrolling. Which tabs
    // carry their buttons there is claunch-8czp7.9's rule (the active one,
    // the one under the pointer, the keyboard-focused one), measured by
    // desktoptabs_browser.cjs; the pointer is off the bar here. ----
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.mouse.move(5, 890);
    await page.waitForTimeout(100);
    m = await measure(page);
    assert.equal(await page.locator("#session-tabs").evaluate((el) => getComputedStyle(el).flexWrap), "wrap",
                 "desktop bar wraps");
    assert.equal(m.bar.scrollWidth, m.bar.clientWidth, "desktop bar does not scroll");
    for (const t of m.tabs) assert.equal(t.shown, t.active ? 3 : 0, `${t.name}: desktop buttons only on the active tab`);
    // With the buttons hidden 17 short names may fit one 1440px row, so widen
    // every tab until the row cannot hold them and measure that the tabs
    // really sit on more than one row (not cut, not overlapping, no scroll).
    const wide = await page.addStyleTag({ content: "#session-tabs > .session-tab { min-width: 150px; }" });
    await page.waitForTimeout(100);
    m = await measure(page);
    const rows = new Set(m.tabs.map((t) => Math.round(t.top)));
    assert(rows.size > 1, `desktop tabs wrap onto more than one row (tops: ${[...rows].join(",")})`);
    assert.equal(m.bar.scrollWidth, m.bar.clientWidth, "the wrapped desktop bar does not scroll");
    for (const t of m.tabs) {
      assert(t.left >= m.bar.left - 1 && t.right <= m.bar.right + 1, `${t.name} lies inside the bar (${t.left}..${t.right})`);
    }
    await wide.evaluate((el) => el.remove());

    assert.deepEqual(errors, []);
    console.log("phonetabs browser checks passed");
  } finally { await browser.close(); await new Promise((resolve) => server.close(resolve)); }
})().catch((e) => { console.error(e); process.exitCode = 1; server.close(); });
