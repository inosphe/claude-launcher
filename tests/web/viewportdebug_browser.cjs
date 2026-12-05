/* The viewport debug overlay is off by default and reads the page's heights
   when asked for (claunch-npk4c).

   Held here, in a real browser with touch emulated (hasTouch, isMobile):
     1. without `?debug=viewport` no overlay exists and nothing is stored;
     2. with `?debug=viewport` the overlay lists the nine readings, takes no
        pointer input, and its innerHeight reading follows a resize;
     3. the request is kept in localStorage, so a later load without the
        parameter still shows it, and `?debug=off` removes it again;
     4. the overlay changes no layout: #layout has the same height with it
        on as with it off. */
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

const NAMES = ["innerHeight", "vv.height", "vv.scale", "vv.offsetTop", "clientHeight",
  "--app-h", "#layout h", "safe top", "safe bottom"];

async function open(context, query) {
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.goto(`http://127.0.0.1:${server.address().port}/${query}`);
  await page.locator("#layout").waitFor({ timeout: HARNESS_TIMEOUT });
  await page.waitForTimeout(150);
  return { page, errors };
}

const readings = (page) => page.evaluate(() => {
  const box = document.getElementById("viewport-debug");
  if (!box) return null;
  return [...box.children].map((row) => [row.children[0].textContent, row.children[1].textContent]);
});

const layoutHeight = (page) => page.evaluate(
  () => document.getElementById("layout").getBoundingClientRect().height);

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const fresh = () => browser.newContext({
      viewport: { width: 465, height: 800 }, hasTouch: true, isMobile: true,
    });

    // 1. off by default, and off leaves nothing behind
    let offHeight;
    {
      const context = await fresh();
      const { page, errors } = await open(context, "");
      assert.equal(await readings(page), null, "no overlay without the parameter");
      assert.equal(await page.evaluate(() => localStorage.getItem("claunch.debugViewport")), null,
        "nothing stored without the parameter");
      offHeight = await layoutHeight(page);
      assert.deepEqual(errors, []);
      await context.close();
    }

    // 2 and 4. on with the parameter
    {
      const context = await fresh();
      const { page, errors } = await open(context, "?debug=viewport");
      const rows = await readings(page);
      assert.ok(rows, "the overlay exists with ?debug=viewport");
      assert.deepEqual(rows.map((r) => r[0]), NAMES, "the nine readings, in order");
      const value = (name) => rows.find((r) => r[0] === name)[1];
      assert.equal(value("innerHeight"), "800px", `innerHeight reads the window: ${JSON.stringify(rows)}`);
      assert.match(value("--app-h"), /^\d+px$/, `--app-h reads the variable: ${JSON.stringify(rows)}`);
      assert.match(value("safe top"), /^-?[\d.]+px$/, `safe top is in pixels: ${JSON.stringify(rows)}`);
      assert.equal(await page.evaluate(
        () => getComputedStyle(document.getElementById("viewport-debug")).pointerEvents), "none",
        "the overlay takes no pointer input");
      assert.equal(await layoutHeight(page), offHeight, "the overlay does not change #layout");

      await page.setViewportSize({ width: 465, height: 600 });
      await page.waitForFunction(() => {
        const row = [...document.querySelectorAll("#viewport-debug div")]
          .find((r) => r.children[0].textContent === "innerHeight");
        return row && row.children[1].textContent === "600px";
      }, null, { timeout: HARNESS_TIMEOUT });
      assert.deepEqual(errors, []);

      // 3. kept for the next load, removed by ?debug=off
      const again = await open(context, "");
      assert.ok(await readings(again.page), "a later load without the parameter still shows it");
      assert.deepEqual(again.errors, []);
      const off = await open(context, "?debug=off");
      assert.equal(await readings(off.page), null, "?debug=off hides it");
      assert.equal(await off.page.evaluate(() => localStorage.getItem("claunch.debugViewport")), null,
        "?debug=off clears the stored request");
      assert.deepEqual(off.errors, []);
      await context.close();
    }
    console.log("viewportdebug: off by default, nine readings on, kept and cleared, layout unchanged");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
