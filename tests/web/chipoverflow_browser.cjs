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
     2. at 465px the last chip lies inside the viewport, or the row scrolls to
        bring it there. */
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
      console.log(`chipoverflow 830: lines ${m.lines}, chip height ${m.last.height}, `
        + `row ${m.client}px, content ${m.scroll}px`);
      assert.deepEqual(errors, []);
      await context.close();
    }

    // 2. a phone
    {
      const { context, page, errors } = await open(browser, 465, 900);
      let m = await measure(page);
      if (m.last.right > m.innerWidth + 0.5) {
        await page.evaluate(() => {
          const row = document.querySelector(".session-filter-buttons");
          row.scrollLeft = row.scrollWidth;
        });
        await page.waitForTimeout(100);
        m = await measure(page);
      }
      const seen = JSON.stringify({ ...m, chips: undefined });
      assert.ok(m.last.right <= m.innerWidth + 0.5 && m.last.right <= m.rowRight + 0.5,
        `465px: the last chip is reachable inside the viewport: ${seen}`);
      console.log(`chipoverflow 465: lines ${m.lines}, chip height ${m.last.height}, `
        + `row ${m.client}px, content ${m.scroll}px`);
      assert.deepEqual(errors, []);
      await context.close();
    }

    console.log("chipoverflow_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
