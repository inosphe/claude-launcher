/* The rail's page nav folds to one row on a desktop (claunch-cka36).

   Serves the real index.html against a fixture whose API answers nothing,
   and measures the nav in a real browser:
     1. on a desktop rail the nav shows one row: the dock is one row tall and
        only the first row's links are visible, the rest clipped away;
     2. hovering the nav opens every row over the session list, the dock
        keeps its height (the list does not move), and the first row stays
        where it was under the pointer;
     3. moving the pointer away folds it again;
     4. keyboard focus on a link opens it too, and the focus a click leaves
        on a link does not (3 runs right after a click);
     5. the pin keeps every row shown with the pointer away, the dock grows
        to hold them (the list gives up its room), the choice survives a
        reload through localStorage, and unpinning folds it again;
     6. on a phone width the whole nav shows, as before, without the pin;
     7. on a touch screen wider than a phone the nav folds to one row, the
        pin opens it, and the layout is as tall as the window, also when pinch-zoomed. */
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

// Which links a person can see: inside the nav's clipped box and the viewport.
function measure() {
  const nav = document.getElementById("rail-nav");
  const dock = document.getElementById("rail-nav-dock");
  const box = nav.getBoundingClientRect();
  const links = Array.from(nav.querySelectorAll("a"));
  const visible = links.filter((a) => {
    const r = a.getBoundingClientRect();
    return r.height > 0 && r.top >= box.top - 0.5 && r.bottom <= box.bottom + 0.5
      && r.bottom <= window.innerHeight + 0.5;
  }).map((a) => a.dataset.page);
  const first = links[0].getBoundingClientRect();
  return {
    total: links.length, visible,
    dockHeight: dock.getBoundingClientRect().height,
    dockBottom: dock.getBoundingClientRect().bottom,
    dockTop: dock.getBoundingClientRect().top,
    innerHeight: window.innerHeight,
    scrolled: nav.scrollHeight, shown: nav.clientHeight,
    navHeight: box.height,
    firstTop: first.top,
    columns: getComputedStyle(nav).gridTemplateColumns.split(" ").length,
  };
}

async function settle(page) {
  await page.waitForTimeout(250);  // past the 120ms max-height transition
}

(async () => {
  await safeListen(server);
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    // 860 tall: with the pin every link is listed, and the VM tab made the
    // list one row longer than an 800 px viewport holds.
    const context = await browser.newContext({ viewport: { width: 1200, height: 860 } });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(base);
    await page.mouse.move(1100, 400);
    await settle(page);

    // 1. one row
    const folded = await page.evaluate(measure);
    assert.ok(folded.total > folded.columns, `the nav has more than one row: ${JSON.stringify(folded)}`);
    assert.ok(Math.abs(folded.dockHeight - 47) < 1, `the dock is one row: ${folded.dockHeight}`);
    assert.equal(folded.visible.length, folded.columns, `one row of links shows: ${folded.visible}`);
    assert.equal(folded.visible[0], "observer", "the first row is the nav's first links");

    // 2. hover opens every row above, the dock and the first row stay put
    await page.hover("#rail-nav a[data-page=observer]");
    await settle(page);
    const open = await page.evaluate(measure);
    assert.equal(open.visible.length, open.total, `every link shows on hover: ${open.visible}`);
    assert.ok(open.navHeight > folded.navHeight * 2, "the nav grew");
    assert.equal(open.dockHeight, folded.dockHeight, "the dock (and so the list above) did not move");
    assert.ok(Math.abs(open.firstTop - folded.firstTop) < 1,
      `the first row stays under the pointer: ${folded.firstTop} -> ${open.firstTop}`);
    await page.click("#rail-nav a[data-page=settings]");
    assert.match(page.url(), /#\/settings$/, "a link in an opened row is clickable");

    // 3. leaving folds it
    await page.mouse.move(1100, 400);
    await settle(page);
    assert.equal((await page.evaluate(measure)).visible.length, folded.columns, "folds when the pointer leaves");

    // 4. keyboard focus opens it (the click in 2 left focus on a link and
    //    did not keep it open: only keyboard focus, :focus-visible, does)
    //
    // What Tab moves to is read off the nav rather than named here: the page
    // list grows (Artifacts was added between worktrees and glossary), and a
    // harness that pins the neighbour's name goes red the moment a page is
    // added. The claim is "Tab goes to the next link", not "the next link is
    // glossary".
    const after = await page.evaluate(() => {
      const links = [...document.querySelectorAll("#rail-nav a[data-page]")];
      const at = links.findIndex((a) => a.dataset.page === "worktrees");
      return at >= 0 && at + 1 < links.length ? links[at + 1].dataset.page : null;
    });
    assert.ok(after, "worktrees has a link after it to move to");
    await page.focus("#rail-nav a[data-page=worktrees]");
    await page.keyboard.press("Tab");
    assert.equal(await page.evaluate(() => document.activeElement.dataset.page), after,
      `Tab moves to the link after worktrees (${after})`);
    await settle(page);
    assert.equal((await page.evaluate(measure)).visible.length, folded.total, "focus opens it");
    await page.evaluate(() => document.activeElement.blur());

    // 5. the pin
    const pinKey = await page.evaluate(() =>
      Object.keys(localStorage).find((k) => k.startsWith("claunch_rail_nav_pinned:")) || null);
    assert.equal(pinKey, null, "nothing is stored before the pin is used");
    assert.equal(await page.getAttribute("#rail-nav-pin", "aria-pressed"), "false");
    await page.click("#rail-nav-pin");
    await page.mouse.move(1100, 400);
    await settle(page);
    const pinned = await page.evaluate(measure);
    // The page list outgrew the rail: 27 links at this width are 14 rows,
    // and the pinned dock cannot hold all of them under the header in an
    // 800px window. Pinned therefore means "reachable", not "all at once":
    // the dock stays inside the window and the nav scrolls to the rows that
    // do not fit. Before this the dock grew past the window's bottom edge,
    // where nothing could scroll to them.
    assert.ok(pinned.dockBottom <= pinned.innerHeight + 1,
      `the pinned dock stays in the window: ${pinned.dockBottom} / ${pinned.innerHeight}`);
    assert.ok(pinned.dockTop >= -1, `the pinned dock starts in the window: ${pinned.dockTop}`);
    assert.ok(pinned.dockHeight > folded.dockHeight * 2, `the dock holds more than one row: ${pinned.dockHeight}`);
    assert.ok(pinned.scrolled >= pinned.navHeight - 1,
      `every row is inside the scroller: ${pinned.scrolled} / ${pinned.navHeight}`);
    assert.ok(Math.abs(pinned.dockHeight - pinned.navHeight) < 2,
      `the nav stands in the dock, not over the list: ${pinned.dockHeight} / ${pinned.navHeight}`);
    const reach = await page.evaluate(() => {
      const nav = document.getElementById("rail-nav");
      nav.scrollTop = nav.scrollHeight;
      const links = [...nav.querySelectorAll("a")];
      const box = nav.getBoundingClientRect();
      const last = links[links.length - 1].getBoundingClientRect();
      return { page: links[links.length - 1].dataset.page,
        inBox: last.top >= box.top - 0.5 && last.bottom <= box.bottom + 0.5 };
    });
    assert.deepEqual(reach, { page: "settings", inBox: true },
      "scrolling the pinned nav reaches its last link");
    await page.evaluate(() => { document.getElementById("rail-nav").scrollTop = 0; });
    assert.equal(await page.getAttribute("#rail-nav-pin", "aria-pressed"), "true");
    const stored = () => page.evaluate(() => {
      const k = Object.keys(localStorage).find((k) => k.startsWith("claunch_rail_nav_pinned:"));
      return k ? localStorage.getItem(k) : null;
    });
    assert.equal(await stored(), "1", "the pin is stored");
    await page.reload();
    await page.mouse.move(1100, 400);
    await settle(page);
    const reloaded = await page.evaluate(measure);
    assert.ok(reloaded.dockBottom <= reloaded.innerHeight + 1 && reloaded.dockHeight > folded.dockHeight * 2,
      `pinned after a reload: the dock still holds more than a row and stays in the window (${reloaded.dockBottom})`);
    await page.click("#rail-nav-pin");
    await page.mouse.move(1100, 400);
    await settle(page);
    const unpinned = await page.evaluate(measure);
    assert.equal(unpinned.visible.length, folded.columns, "unpinning folds it to one row");
    assert.ok(Math.abs(unpinned.dockHeight - folded.dockHeight) < 1, "and the dock is one row again");
    assert.equal(await stored(), "0", "the unpin is stored");

    // 6. phone: the whole nav, no pin
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(base);
    await settle(page);
    const phone = await page.evaluate(() => {
      const nav = document.getElementById("rail-nav");
      return { transform: getComputedStyle(nav).transform, overflow: getComputedStyle(nav).overflow,
               position: getComputedStyle(nav).position,
               pin: getComputedStyle(document.getElementById("rail-nav-pin")).display };
    });
    assert.deepEqual(phone, { transform: "none", overflow: "visible", position: "static", pin: "none" },
      "a phone keeps the plain nav");

    // 7. a touch screen wider than a phone (an iPad): no hover, so nothing
    //    opens the nav by itself. It folds to one row like the desktop's, the
    //    pin opens it, and the layout is as tall as the dynamic viewport
    //    (100dvh), not the 100vh that runs under Safari's toolbar, and it
    //    keeps that height when the page is pinch-zoomed.
    const touch = await browser.newContext({
      viewport: { width: 1024, height: 700 }, hasTouch: true, isMobile: true });
    const tp = await touch.newPage();
    tp.on("pageerror", (e) => errors.push(String(e)));
    await tp.goto(base);
    await settle(tp);
    assert.equal(await tp.evaluate(() => matchMedia("(hover: hover)").matches), false,
      "the touch context has no hover");
    const tfold = await tp.evaluate(measure);
    assert.ok(Math.abs(tfold.dockHeight - 47) < 1, `touch: the dock is one row: ${tfold.dockHeight}`);
    assert.equal(tfold.visible.length, tfold.columns, `touch: one row of links shows: ${tfold.visible}`);
    await tp.tap("#rail-nav-pin");
    await settle(tp);
    const topen = await tp.evaluate(measure);
    assert.ok(topen.dockHeight > tfold.dockHeight * 2, `touch: the pin opens every row: ${topen.dockHeight}`);
    assert.ok(topen.dockBottom <= topen.innerHeight + 1, "touch: the pinned dock stays in the window");
    const layoutH = () => tp.evaluate(() => ({
      layout: document.getElementById("layout").getBoundingClientRect().height,
      inner: window.innerHeight }));
    const plain = await layoutH();
    assert.ok(Math.abs(plain.layout - plain.inner) <= 1, `the layout fills the window: ${JSON.stringify(plain)}`);
    // a pinch zoom halves visualViewport.height but not the layout viewport
    const cdp = await touch.newCDPSession(tp);
    await cdp.send("Emulation.setPageScaleFactor", { pageScaleFactor: 2 });
    await settle(tp);
    const zoomed = await layoutH();
    assert.ok(Math.abs(zoomed.layout - zoomed.inner) <= 1, `zoomed x2 the layout still fills the window: ${JSON.stringify(zoomed)}`);
    await touch.close();

    assert.deepEqual(errors, []);
    console.log("railnav_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
