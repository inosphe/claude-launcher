/* On a phone the app is laid out on the visible area, which is a rectangle
   and not only a height (claunch-q9e00). When iOS raises the keyboard it can
   move that rectangle down the page (visualViewport.offsetTop); #layout has
   to move with it, or the visible area shows its lower part over blank page.

   Chromium does not raise an iOS keyboard, so the visual viewport's height,
   offsetTop and scale are replaced on the instance and its events are sent
   by hand. What is held:
     1. the page has nothing below the window on the home page and on a
        session page: scrollHeight <= innerHeight, so taking a page scroll
        back to the top takes nothing from the user;
     2. a keyboard that shortens the visible area and moves it down: --app-h
        is its height, --app-top its offset, and #layout's box is exactly
        that rectangle (a half-screen keyboard is the same case);
     3. only a vv `scroll` (offset moved, size unchanged) is enough;
     4. while pinch-zoomed (scale > 1) the offset is the user's panning:
        #layout stays at the top;
     5. a scroll of the page itself is taken back to 0 on focus;
     6. above the phone breakpoint #layout does not move;
     7. with the keyboard closed again #layout is back at the top. */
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

// Replace the visual viewport's readings before the page's own script runs,
// so syncViewportHeight reads the stand-ins from its first call.
const STUB = () => {
  const vv = window.visualViewport;
  window.__vv = null;
  for (const key of ["height", "offsetTop", "scale"]) {
    const real = Object.getOwnPropertyDescriptor(VisualViewport.prototype, key).get;
    Object.defineProperty(vv, key, {
      configurable: true,
      get() { return window.__vv && key in window.__vv ? window.__vv[key] : real.call(vv); },
    });
  }
};

async function open(context, hash) {
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.addInitScript(STUB);
  await page.goto(`http://127.0.0.1:${server.address().port}/${hash}`);
  await page.locator("#layout").waitFor({ timeout: HARNESS_TIMEOUT });
  await page.waitForTimeout(150);
  return { page, errors };
}

const keyboard = (page, values, event) => page.evaluate(([v, ev]) => {
  window.__vv = v;
  window.visualViewport.dispatchEvent(new Event(ev));
}, [values, event]);

const box = (page) => page.evaluate(() => {
  const r = document.getElementById("layout").getBoundingClientRect();
  const s = document.documentElement.style;
  return { top: r.top, height: r.height, appH: s.getPropertyValue("--app-h"),
    appTop: s.getPropertyValue("--app-top") };
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const phone = () => browser.newContext({
      viewport: { width: 390, height: 800 }, hasTouch: true, isMobile: true,
    });

    // 1. nothing below the window to scroll to, on home and a session page
    {
      const context = await phone();
      for (const hash of ["", "#/s/q9e00-probe"]) {
        const { page, errors } = await open(context, hash);
        const m = await page.evaluate(() => ({
          sh: document.scrollingElement.scrollHeight, ih: window.innerHeight }));
        assert.ok(m.sh <= m.ih, `${hash || "home"}: the page is no taller than the window: ${JSON.stringify(m)}`);
        assert.deepEqual(errors, []);
        await page.close();
      }
      await context.close();
    }

    {
      const context = await phone();
      const { page, errors } = await open(context, "");
      const before = await box(page);
      assert.equal(before.top, 0, `#layout starts at the top: ${JSON.stringify(before)}`);

      // 2. keyboard: the visible area is 380px tall and starts 220px down
      await keyboard(page, { height: 380, offsetTop: 220, scale: 1 }, "resize");
      let b = await box(page);
      assert.equal(b.appH, "380px", `--app-h is the visible height: ${JSON.stringify(b)}`);
      assert.equal(b.appTop, "220px", `--app-top is the visible offset: ${JSON.stringify(b)}`);
      assert.equal(b.top, 220, `#layout starts where the visible area does: ${JSON.stringify(b)}`);
      assert.equal(b.height, 380, `#layout is the visible height: ${JSON.stringify(b)}`);

      // the half-screen keyboard of a folding phone: upper half visible
      await keyboard(page, { height: 400, offsetTop: 0, scale: 1 }, "resize");
      b = await box(page);
      assert.deepEqual([b.top, b.height], [0, 400], `upper half: ${JSON.stringify(b)}`);

      // 3. the offset moves without a resize
      await keyboard(page, { height: 400, offsetTop: 150, scale: 1 }, "scroll");
      b = await box(page);
      assert.equal(b.top, 150, `a vv scroll alone moves #layout: ${JSON.stringify(b)}`);

      // 4. pinch-zoomed: the offset is panning, #layout stays put
      await keyboard(page, { height: 400, offsetTop: 150, scale: 2 }, "scroll");
      b = await box(page);
      assert.equal(b.appTop, "0px", `no --app-top while zoomed: ${JSON.stringify(b)}`);
      assert.equal(b.top, 0, `#layout at the top while zoomed: ${JSON.stringify(b)}`);

      // 7. keyboard closed
      await keyboard(page, { height: 800, offsetTop: 0, scale: 1 }, "resize");
      b = await box(page);
      assert.deepEqual([b.top, b.height], [0, 800], `closed: ${JSON.stringify(b)}`);

      // 5. a page scroll is taken back on focus. The page has nothing to
      // scroll (1), so the root is made taller to give it something (a
      // block inside body would overflow body, not the window).
      const scrolled = await page.evaluate(async () => {
        document.documentElement.style.height = "3000px";
        window.scrollTo(0, 500);
        const at = window.scrollY;
        const field = document.createElement("textarea");
        document.getElementById("layout").append(field);
        field.focus();
        await new Promise((r) => setTimeout(r, 50));
        return { at, after: window.scrollY };
      });
      assert.ok(scrolled.at > 0, `the stand-in scroll happened: ${JSON.stringify(scrolled)}`);
      assert.equal(scrolled.after, 0, `focus takes the page scroll back: ${JSON.stringify(scrolled)}`);
      assert.deepEqual(errors, []);
      await context.close();
    }

    // 6. desktop width: --app-top is not read
    {
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
      const { page, errors } = await open(context, "");
      await keyboard(page, { height: 500, offsetTop: 200, scale: 1 }, "resize");
      const b = await box(page);
      assert.equal(b.top, 0, `#layout does not move above the breakpoint: ${JSON.stringify(b)}`);
      assert.deepEqual(errors, []);
      await context.close();
    }
    console.log("viewportoffset: no page scroll, #layout on the visible rectangle, zoom and desktop unmoved");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
