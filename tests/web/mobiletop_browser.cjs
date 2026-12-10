/* The phone's top bar (#mobile-top) fits a 390px screen on every page, and
   the moves it no longer carries are one tap away under ⋯ (claunch-0a5nk.2).

   Before this the bar carried the size knob, pause, kill, archive and the
   link-panel chip on every page, and on 24 of 25 pages its controls ran
   past the right edge of a 390px viewport (measured with a fixture daemon,
   claunch-0a5nk design report). What is held here, in a real browser with
   the shipped UI and a fixture daemon:

   - on each page, every control on the bar ends inside the viewport and the
     title keeps at least 40px;
   - the size knob is up on the terminal page only;
   - ⋯ opens a menu that holds kill, archive and the connection chip, and the
     menu closes on a pick, on a tap outside, on Escape and on a route
     change. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const sessions = ["s101", "s102-api", "s103"].map((name, i) => ({
  name, status: i === 2 ? "exited" : "running", cwd: "/repo/claunch",
  harness: "claude", profile: "work", role: "worker",
  created_at: "2026-11-06T08:00:00Z", task: "fixture task " + name,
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
    else if (/^\/api\/sessions\/[^/]+\/meta$/.test(url.pathname)) {
      const name = decodeURIComponent(url.pathname.split("/")[3]);
      data = { session: sessions.find((s) => s.name === name) || { name } };
    }
    else if (url.pathname === "/api/observer") data = { sessions: [], enabled: false };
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

// The pages the design report measured, with the session open first so the
// bar carries the session's controls wherever it can.
const PAGES = [
  "#/s/s101", "#/s/s101?detail=s101", "#/new", "#/beads", "#/chart", "#/threads",
  "#/observer", "#/chat", "#/mesh", "#/flows", "#/window", "#/stats", "#/worktrees",
  "#/artifacts", "#/pr", "#/hive", "#/plan", "#/settings", "#/glossary",
  "#/knowledge", "#/fleet", "#/sims", "#/vm",
];

const barBoxes = (page) => page.evaluate(() => {
  const bar = document.getElementById("mobile-top");
  const shown = [...bar.children].filter((el) => {
    const b = el.getBoundingClientRect();
    return b.width > 0 && el.id !== "m-more-menu";
  });
  return {
    page: document.body.dataset.page,
    viewport: window.innerWidth,
    barScroll: bar.scrollWidth, barClient: bar.clientWidth,
    title: document.getElementById("m-title").getBoundingClientRect().width,
    zoom: document.getElementById("m-zoom").getBoundingClientRect().width > 0,
    right: shown.map((el) => [el.id, Math.round(el.getBoundingClientRect().right)]),
  };
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({
      viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
    });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
    const origin = `http://127.0.0.1:${server.address().port}`;
    await page.goto(origin + "/#/");
    await page.waitForTimeout(800);

    for (const hash of PAGES) {
      await page.evaluate((h) => { location.hash = h; }, hash);
      await page.waitForTimeout(400);
      const m = await barBoxes(page);
      for (const [id, right] of m.right) {
        assert.ok(right <= m.viewport, `${hash}: #${id} ends at ${right}px, past ${m.viewport}px`);
      }
      assert.ok(m.barScroll <= m.barClient, `${hash}: the bar scrolls ${m.barScroll} > ${m.barClient}`);
      assert.ok(m.title >= 40, `${hash}: the title is squeezed to ${m.title}px`);
      assert.equal(m.zoom, m.page === "terminal", `${hash}: size knob up=${m.zoom} on page ${m.page}`);
    }

    /* The narrow widths (claunch-flugu, review of s7528-a). The 390px loop
       above ran ONE viewport, and 390px keeps a 55px title with or without
       the fix: a mutation that deletes `#m-title { min-width: 5ch }` left
       every assertion here green. Measured before the fix: the title was
       0px at 272px and the bar ran 155px past the column. The floor this
       holds is the issue's own completion evidence -- the title keeps more
       than nothing, and the bar does not overflow, at 272, 320 and 390. */
    for (const width of [272, 320, 390]) {
      await page.setViewportSize({ width, height: 844 });
      await page.evaluate(() => { location.hash = "#/s/s101"; });
      await page.waitForTimeout(400);
      const m = await page.evaluate(() => {
        const bar = document.getElementById("mobile-top");
        return {
          title: document.getElementById("m-title").getBoundingClientRect().width,
          barScroll: bar.scrollWidth, barClient: bar.clientWidth,
          dot: document.getElementById("m-dot").getBoundingClientRect().width > 0,
        };
      });
      assert.ok(m.title >= 40,
        `${width}px: the title is squeezed to ${m.title}px -- the narrow-width ` +
        "yield rules (#m-title min-width: 5ch, the @container phonebar steps) are what keep it. " +
        "Measured without them: 17px at 272px, 0px at 240px");
      assert.ok(m.barScroll <= m.barClient,
        `${width}px: the bar overflows (${m.barScroll} > ${m.barClient})`);
    }
    await page.setViewportSize({ width: 390, height: 844 });

    /* The notice bell is not a destructive control (claunch-flugu): the bar's
       `m-act` colour is kill's red, and the bell wore it until the markup
       stopped saying `m-act`. Held here in a real render, because the rule
       that leaked is a cascade question -- which declaration wins -- and a
       source check cannot answer it. The bell's own fill must stay one of
       the neutral ones (transparent, here), never the kill colour. */
    await page.evaluate(() => { location.hash = "#/s/s101"; });
    await page.waitForTimeout(400);
    const bellPaint = await page.evaluate(() => {
      const bell = document.getElementById("m-notice-bell");
      const kill = document.getElementById("m-kill");
      return { bell: getComputedStyle(bell).backgroundColor,
               kill: getComputedStyle(kill).backgroundColor,
               bellClass: bell.className };
    });
    assert.ok(!/\bm-act\b/.test(bellPaint.bellClass),
      `#m-notice-bell must not wear m-act: ${bellPaint.bellClass}`);
    assert.notEqual(bellPaint.bell, bellPaint.kill,
      `the bell is painted the same as kill (${bellPaint.bell}) -- the bar's destructive colour`);
    assert.match(bellPaint.bell, /^rgba\(0, 0, 0, 0\)$|^transparent$/,
      `the bell must keep the neutral .notice-bell fill; got ${bellPaint.bell}`);

    /* The link chip's own states reach the bar too (claunch-flugu): app.js
       gives it `m-act`, so the destructive fill overrode the amber
       `reconnecting` and the dusky `lost` both. A chip that says "try
       again" must not be painted the colour of ending the session. */
    for (const [state, want] of [["reconnecting", /^rgb\(77, 56, 0\)$/], ["lost", /^rgb\(68, 32, 34\)$/]]) {
      const paint = await page.evaluate((st) => {
        const chip = document.getElementById("m-link");
        chip.className = `m-act link-chip ${st}`;
        const bell = document.getElementById("m-notice-bell");
        return { bg: getComputedStyle(chip).backgroundColor,
                 kill: getComputedStyle(document.getElementById("m-kill")).backgroundColor,
                 bell: getComputedStyle(bell).backgroundColor };
      }, state);
      assert.match(paint.bg, want, `#m-link.${state} must keep its own fill, got ${paint.bg}`);
      assert.notEqual(paint.bg, paint.kill, `#m-link.${state} wears kill's red (${paint.bg})`);
    }

    /* The count is readable in both themes. The light page is where it broke:
       theme.js inverted the amber badge and its dark text into amber on
       near-white (1.73:1). The fix is a data-theme-own sheet, so this reads
       the rendered colours rather than the source. */
    for (const theme of ["dark", "light"]) {
      await page.evaluate((t) => { window.claunchTheme?.set(t); }, theme);
      await page.waitForTimeout(200);
      const count = await page.evaluate(() => {
        const badge = document.querySelector("#m-notice-bell .notice-bell-count");
        badge.textContent = "92";
        const s = getComputedStyle(badge);
        const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
        const lum = (c) => { const p = c.match(/[\d.]+/g).map(Number).slice(0, 3);
          return 0.2126 * f(p[0]) + 0.7152 * f(p[1]) + 0.0722 * f(p[2]); };
        const [x, y] = [s.color, s.backgroundColor].map(lum).sort((a, b) => b - a);
        return { fg: s.color, bg: s.backgroundColor, theme: document.documentElement.dataset.theme,
                 ratio: (x + 0.05) / (y + 0.05) };
      });
      assert.ok(count.ratio >= 4.5,
        `${theme}: the count badge is ${count.ratio.toFixed(2)}:1 (${count.fg} on ${count.bg})`);
    }

    // ⋯ opens the menu; the session's rare moves and the chip are in it.
    await page.evaluate(() => { location.hash = "#/s/s101"; });
    await page.waitForTimeout(400);
    const more = page.locator("#m-more");
    assert.equal(await more.getAttribute("aria-expanded"), "false");
    await more.click();
    assert.equal(await more.getAttribute("aria-expanded"), "true");
    for (const id of ["m-kill", "m-archive", "m-conn"]) {
      assert.equal(await page.locator(`#${id}`).isVisible(), true, `#${id} in the open menu`);
    }
    const menu = await page.evaluate(() => {
      const b = document.getElementById("m-more-menu").getBoundingClientRect();
      return { left: b.left, right: b.right, top: b.top,
               barBottom: document.getElementById("mobile-top").getBoundingClientRect().bottom };
    });
    assert.ok(menu.left >= 0 && menu.right <= 390, `the menu sits on screen: ${JSON.stringify(menu)}`);
    assert.ok(menu.top >= menu.barBottom - 1, `the menu hangs under the bar: ${JSON.stringify(menu)}`);

    // A tap outside closes it.
    await page.mouse.click(195, 600);
    assert.equal(await page.locator("#m-more-menu").isVisible(), false, "outside tap closes the menu");
    // Escape closes it.
    await more.click();
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#m-more-menu").isVisible(), false, "Escape closes the menu");
    // A route change closes it.
    await more.click();
    await page.evaluate(() => { location.hash = "#/beads"; });
    await page.waitForTimeout(300);
    assert.equal(await page.locator("#m-more-menu").isVisible(), false, "a route change closes the menu");
    // A pick closes it, and the pick reaches the header's control it mirrors.
    await page.evaluate(() => { location.hash = "#/s/s101"; });
    await page.waitForTimeout(300);
    await more.click();
    await page.evaluate(() => {
      window.__archived = 0;
      document.getElementById("term-archive").addEventListener("click", (e) => {
        e.stopImmediatePropagation(); window.__archived += 1;
      }, { capture: true });
    });
    await page.click("#m-archive");
    assert.equal(await page.evaluate(() => window.__archived), 1, "archive reaches #term-archive");
    assert.equal(await page.locator("#m-more-menu").isVisible(), false, "a pick closes the menu");

    assert.deepEqual(errors.filter((e) => /m-more|mobile-top|setMobileMore/.test(e)), []);
    console.log("mobiletop_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
