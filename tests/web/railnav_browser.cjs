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
        pin opens it, and the layout is as tall as the window, also when pinch-zoomed;
     8. the 601-820px band folds the same way (claunch-mhepa);
     9. a window shorter than the open nav keeps every link reachable on hover
        (claunch-hdqjc). */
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

    // 8. the 601-820px band (claunch-mhepa): the stacked layout of narrow
    //    windows and tablets. Unfolded the nav took five rows (300px) under
    //    the session list there; it folds to one row like the desktop's.
    //    Judged by the nav's height and the number of distinct row tops of
    //    the links that show, not by visibility alone: a later equal-
    //    specificity rule could keep a row height the fold did not re-declare.
    const rowsShown = () => {
      const nav = document.getElementById("rail-nav");
      const box = nav.getBoundingClientRect();
      const tops = new Set();
      for (const a of nav.querySelectorAll("a")) {
        const r = a.getBoundingClientRect();
        if (r.height > 0 && r.top >= box.top - 0.5 && r.bottom <= box.bottom + 0.5
          && r.bottom <= window.innerHeight + 0.5) tops.add(Math.round(r.top));
      }
      const link = nav.querySelector("a");
      return { rows: tops.size, navHeight: box.height, rowHeight: parseFloat(
        getComputedStyle(document.getElementById("rail-nav-dock")).getPropertyValue("--rail-nav-row")),
        linkFits: link.scrollHeight <= link.getBoundingClientRect().height + 0.5 };
    };
    for (const width of [601, 700, 820]) {
      const band = await browser.newContext({ viewport: { width, height: 1000 } });
      const bp = await band.newPage();
      bp.on("pageerror", (e) => errors.push(String(e)));
      await bp.goto(base);
      await bp.mouse.move(width / 2, 100);
      await settle(bp);
      const bfold = { ...(await bp.evaluate(measure)), ...(await bp.evaluate(rowsShown)) };
      assert.equal(bfold.rows, 1, `${width}px: one row of links shows: ${JSON.stringify(bfold)}`);
      assert.ok(Math.abs(bfold.navHeight - bfold.rowHeight) < 1,
        `${width}px: the folded nav is one row tall: ${bfold.navHeight} / ${bfold.rowHeight}`);
      assert.ok(Math.abs(bfold.dockHeight - (bfold.rowHeight + 1)) < 1,
        `${width}px: the dock holds one row: ${bfold.dockHeight}`);
      assert.ok(bfold.linkFits, `${width}px: a link's label fits in the folded row`);
      assert.ok(bfold.total > bfold.visible.length, `${width}px: the rest is folded away`);
      // hover opens every row; the dock (and the list above it) stays put
      await bp.hover("#rail-nav a[data-page=observer]");
      await settle(bp);
      const bopen = await bp.evaluate(measure);
      assert.equal(bopen.visible.length, bopen.total, `${width}px: every link shows on hover`);
      assert.equal(bopen.dockHeight, bfold.dockHeight, `${width}px: hovering does not move the list`);
      await bp.mouse.move(width / 2, 100);
      await settle(bp);
      assert.equal((await bp.evaluate(rowsShown)).rows, 1, `${width}px: folds when the pointer leaves`);
      if (width !== 700) { await band.close(); continue; }
      // keyboard focus opens it
      await bp.focus("#rail-nav a[data-page=worktrees]");
      await bp.keyboard.press("Tab");
      await settle(bp);
      assert.equal((await bp.evaluate(measure)).visible.length, bfold.total, "700px: focus opens it");
      await bp.evaluate(() => document.activeElement.blur());
      // the pin, under the same per-browser key
      await bp.click("#rail-nav-pin");
      await bp.mouse.move(width / 2, 100);
      await settle(bp);
      const bpin = await bp.evaluate(measure);
      assert.ok(bpin.dockHeight > bfold.dockHeight * 2 && bpin.dockBottom <= bpin.innerHeight + 1,
        `700px: the pin keeps every row shown in the window: ${JSON.stringify(bpin)}`);
      assert.ok(bpin.scrolled >= bpin.total / bpin.columns * bfold.rowHeight - 1,
        `700px: every row is in the pinned nav: ${bpin.scrolled}`);
      assert.equal(await bp.evaluate(() => {
        const k = Object.keys(localStorage).find((k) => k.startsWith("claunch_rail_nav_pinned:"));
        return k ? localStorage.getItem(k) : null;
      }), "1", "700px: the pin is stored under the desktop's key");
      await bp.click("#rail-nav-pin");
      await bp.mouse.move(width / 2, 100);  // the click left the pointer on the dock
      await settle(bp);
      assert.equal((await bp.evaluate(rowsShown)).rows, 1, "700px: unpinning folds it");
      await band.close();
    }
    // a tablet at 700px has no hover: a tap on the pin is what opens it
    const tab = await browser.newContext({
      viewport: { width: 700, height: 1000 }, hasTouch: true, isMobile: true });
    const tbp = await tab.newPage();
    tbp.on("pageerror", (e) => errors.push(String(e)));
    await tbp.goto(base);
    await settle(tbp);
    const ttfold = await tbp.evaluate(rowsShown);
    assert.equal(ttfold.rows, 1, `touch 700px: one row of links shows: ${JSON.stringify(ttfold)}`);
    await tbp.tap("#rail-nav-pin");
    await settle(tbp);
    const ttopen = await tbp.evaluate(measure);
    assert.ok(ttopen.dockHeight > ttfold.navHeight * 2 && ttopen.dockBottom <= ttopen.innerHeight + 1,
      `touch 700px: a tap on the pin opens every row in the window: ${JSON.stringify(ttopen)}`);
    await tbp.tap("#rail-nav-pin");
    await settle(tbp);
    assert.equal((await tbp.evaluate(rowsShown)).rows, 1, "touch 700px: a second tap folds it");
    await tab.close();
    // a phone is unchanged: no dock, the five bottom tabs stand in for it
    const ph = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const php = await ph.newPage();
    php.on("pageerror", (e) => errors.push(String(e)));
    await php.goto(base);
    await settle(php);
    const phone2 = await php.evaluate(() => ({
      dock: getComputedStyle(document.getElementById("rail-nav-dock")).display,
      tabs: getComputedStyle(document.getElementById("mobile-tabs")).display,
      tabLinks: document.querySelectorAll("#mobile-tabs a").length }));
    assert.deepEqual(phone2, { dock: "none", tabs: "grid", tabLinks: 5 }, "390px: the phone keeps its tabs");
    await ph.close();

    // 9. a window shorter than the open nav (claunch-hdqjc): the nav opens up
    //    from the dock on the window's bottom edge, so its farthest rows used to
    //    run past the top edge and no pointer could reach them. The open nav
    //    stays inside the window and every link is reachable, at the scroll
    //    it opens with or after a wheel turn. The count is read off the page,
    //    not written here: the page list keeps growing.
    for (const width of [821, 1024, 1280]) {
      const shortWin = await browser.newContext({ viewport: { width, height: 600 } });
      const sp = await shortWin.newPage();
      sp.on("pageerror", (e) => errors.push(String(e)));
      await sp.goto(base);
      await sp.hover("#rail-nav a[data-page=observer]");
      await settle(sp);
      const seen = () => sp.evaluate(() => {
        const nav = document.getElementById("rail-nav");
        const box = nav.getBoundingClientRect();
        const links = [...nav.querySelectorAll("a")];
        return {
          total: links.length, navTop: box.top,
          shown: links.filter((a) => {
            const r = a.getBoundingClientRect();
            return r.height > 0 && r.top >= Math.max(box.top, 0) - 0.5
              && r.bottom <= Math.min(box.bottom, window.innerHeight) + 0.5;
          }).map((a) => a.dataset.page),
        };
      });
      const first = await seen();
      assert.ok(first.navTop >= -0.5, `${width}x600: the open nav stays in the window: ${first.navTop}`);
      await sp.mouse.wheel(0, 2000);
      await settle(sp);
      const second = await seen();
      const reached = new Set([...first.shown, ...second.shown]);
      assert.equal(reached.size, first.total,
        `${width}x600: every link is reachable on hover: ${JSON.stringify({ first, second })}`);
      await shortWin.close();
    }

    assert.deepEqual(errors, []);
    console.log("railnav_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
