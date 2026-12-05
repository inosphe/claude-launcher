/* The session state filter chips reach their last chip at narrow widths
   (claunch-w7jl5).

   Before this, measured with nine chips whose counts are as wide as a
   long-lived daemon's (a four-digit archived count):
     - a desktop rail (830px wide window, rail 260px): the chip row held 247px
       and its chips needed 359px; the row scrolled inside itself, a touch
       screen showed no scrollbar, and the chips past the edge read as cut off;
     - a phone (465px): the row held 451px and needed 480px; the last chip's
       right edge sat at 487px, past the 465px viewport.

   Held here, in a real browser with touch emulated (hasTouch, isMobile):
     1. at 830px the row wraps: it does not scroll sideways (scrollWidth <=
        clientWidth), every chip lies inside the row and the viewport, and the
        chips keep their 26px height;
     2. at 465px the row, which scrolls sideways, fades its right edge while
        chips are still to scroll to (data-more) and drops the fade once it is
        scrolled to its end, where the last chip lies inside the viewport. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const TYPES = { ".js": "application/javascript", ".css": "text/css", ".html": "text/html" };
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.statusCode = 404;
    res.setHeader("Content-Type", "application/json");
    return res.end("{}");
  }
  const rel = url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, "");
  const file = path.join(root, rel);
  try {
    const body = fs.readFileSync(file);
    res.setHeader("Content-Type", TYPES[path.extname(file)] || "application/octet-stream");
    res.end(body);
  } catch { res.statusCode = 404; res.end(); }
});

// Counts as wide as a busy daemon's. The fixture's API answers nothing, so no
// poll rewrites them after this.
const COUNTS = ["42", "17", "3", "5", "2", "9", "1", "210", "7480"];

async function open(browser, width, height) {
  const context = await browser.newContext({
    viewport: { width, height }, hasTouch: true, isMobile: true,
  });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  await page.locator(".session-filter-buttons button").first().waitFor({ timeout: HARNESS_TIMEOUT });
  await page.evaluate((counts) => {
    document.querySelectorAll(".session-filter-buttons .session-filter-count")
      .forEach((c, i) => { c.textContent = counts[i] || "99"; });
  }, COUNTS);
  await page.waitForTimeout(150);
  return { context, page, errors };
}

const measure = (page) => page.evaluate(() => {
  const row = document.querySelector(".session-filter-buttons");
  const box = row.getBoundingClientRect();
  const chips = [...row.querySelectorAll("button")].map((b) => {
    const r = b.getBoundingClientRect();
    return { left: r.left, right: r.right, top: r.top, height: r.height };
  });
  return {
    innerWidth, rowLeft: box.left, rowRight: box.right,
    scroll: row.scrollWidth, client: row.clientWidth, scrollLeft: row.scrollLeft,
    lines: new Set(chips.map((c) => Math.round(c.top))).size,
    chips, last: chips[chips.length - 1],
  };
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    // 1. a desktop rail
    {
      const { context, page, errors } = await open(browser, 830, 600);
      const m = await measure(page);
      const seen = JSON.stringify({ ...m, chips: undefined });
      assert.equal(m.chips.length, 9, `nine chips: ${seen}`);
      assert.ok(m.scroll <= m.client, `830px: the row does not scroll sideways: ${seen}`);
      assert.ok(m.lines >= 2, `830px: the row wraps: ${seen}`);
      for (const c of m.chips) {
        assert.ok(c.left >= m.rowLeft - 0.5 && c.right <= m.rowRight + 0.5,
          `830px: every chip inside the row: ${JSON.stringify(c)} ${seen}`);
        assert.ok(c.right <= m.innerWidth + 0.5, `830px: every chip inside the viewport: ${seen}`);
        assert.ok(Math.abs(c.height - 26) < 1, `830px: chips keep 26px: ${JSON.stringify(c)}`);
      }
      assert.ok(!(await page.evaluate(
        () => document.querySelector(".session-filter-buttons").hasAttribute("data-more"))),
        "830px: a wrapping row shows no fade");
      console.log(`chipoverflow 830: lines ${m.lines}, chip height ${m.last.height}, `
        + `row ${m.client}px, content ${m.scroll}px`);
      assert.deepEqual(errors, []);
      await context.close();
    }

    // 2. a phone
    {
      const { context, page, errors } = await open(browser, 465, 900);
      const fade = () => page.evaluate(() => {
        const row = document.querySelector(".session-filter-buttons");
        return {
          more: row.hasAttribute("data-more"),
          mask: getComputedStyle(row).maskImage || getComputedStyle(row).webkitMaskImage,
        };
      });
      // The counts were rewritten after the page drew, which app.js measures after each
      // poll; a scroll event on the row stands in for that here.
      await page.evaluate(() => document.querySelector(".session-filter-buttons").dispatchEvent(new Event("scroll")));
      await page.waitForTimeout(100);
      let m = await measure(page);
      const seen0 = JSON.stringify({ ...m, chips: undefined });
      assert.ok(m.scroll > m.client, `465px: the fixture row overflows: ${seen0}`);
      // Chips are still to scroll to, so the right edge is faded and says so.
      let f = await fade();
      assert.ok(f.more && f.mask && f.mask !== "none",
        `465px: an overflowing row shows a fade: ${JSON.stringify(f)} ${seen0}`);
      // Scrolled to the end, the fade goes away and the last chip is inside the viewport.
      await page.evaluate(() => {
        const row = document.querySelector(".session-filter-buttons");
        row.scrollLeft = row.scrollWidth;
      });
      await page.waitForTimeout(150);
      m = await measure(page);
      f = await fade();
      const seen = JSON.stringify({ ...m, chips: undefined });
      assert.ok(m.last.right <= m.innerWidth + 0.5 && m.last.right <= m.rowRight + 0.5,
        `465px: the last chip is reachable inside the viewport: ${seen}`);
      assert.ok(!f.more && (!f.mask || f.mask === "none"),
        `465px: no fade once the row is scrolled to its end: ${JSON.stringify(f)} ${seen}`);
      console.log(`chipoverflow 465: lines ${m.lines}, chip height ${m.last.height}, `
        + `row ${m.client}px, content ${m.scroll}px, fade shown then cleared`);
      assert.deepEqual(errors, []);
      await context.close();
    }

    // 3. a window that changes width while the page stays open (a foldable
    //    switching between its outer and inner screen)
    {
      const { context, page, errors } = await open(browser, 465, 900);
      const state = () => page.evaluate(() => {
        const row = document.querySelector(".session-filter-buttons");
        return { more: row.hasAttribute("data-more"), scroll: row.scrollWidth, client: row.clientWidth,
          wrap: getComputedStyle(row).flexWrap };
      });
      await page.evaluate(() => document.querySelector(".session-filter-buttons").dispatchEvent(new Event("scroll")));
      await page.waitForTimeout(100);
      let st = await state();
      assert.ok(st.more && st.wrap === "nowrap", `465px: scrolling row with a fade: ${JSON.stringify(st)}`);
      await page.setViewportSize({ width: 830, height: 600 });
      await page.waitForTimeout(250);
      st = await state();
      assert.ok(!st.more && st.wrap === "wrap" && st.scroll <= st.client,
        `465 -> 830px: the row wraps and drops the fade: ${JSON.stringify(st)}`);
      await page.setViewportSize({ width: 465, height: 900 });
      await page.waitForTimeout(250);
      st = await state();
      assert.ok(st.more && st.wrap === "nowrap",
        `830 -> 465px: the row scrolls again and shows the fade: ${JSON.stringify(st)}`);
      console.log("chipoverflow resize: 465 -> 830 -> 465 follows the width");
      assert.deepEqual(errors, []);
      await context.close();
    }

    console.log("chipoverflow_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
