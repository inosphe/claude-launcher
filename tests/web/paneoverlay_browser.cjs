/* The phone's pane overlay (claunch-8czp7.7). Below the compact breakpoint
   (820px) the session header's pane buttons put their pane over the terminal
   instead of under it; above it they keep the docked split.

   What is held here, in a real browser with the shipped UI and a fixture
   daemon:

   - globalThis.PHONE_PANE_OVERLAY is true (the contract the phone header's
     ⋯ menu reads, claunch-8czp7.2 CONTRACT comment);
   - at 390px each of the twelve pane buttons opens its pane in #term-wf,
     laid over the terminal's own box, and the pane closes again by the same
     button, by the frame's ×, and by the browser's Back — rotating through
     the three;
   - while each pane opens and closes the terminal's height, xterm's columns
     and rows, the grid's resize events, the resize frames sent toward the
     PTY and the fit calls are all unchanged (0 resizes);
   - a phone press never writes the session's remembered layout
     (localStorage claunch_sesslayout), so the desktop opens what it had,
     and the frame's float box and ⤢ (which write it) are not drawn;
   - pressing another pane swaps the overlay, and one Back still closes it;
   - at 1280px ⬒ run is the docked split as before: the terminal gives up
     height to the pane, the bar is up, and the layout remembers it.

   The phone header hides these buttons (the ⋯ menu offers them), so the
   presses are the buttons' own click() — the handler the menu calls. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, atLeast, budgeted } = require("./harness_timeout.cjs");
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

// [header button, the pane kind it opens]
const PANES = [
  ["term-splitbtn", "run"], ["term-simsbtn", "sims"], ["term-categorybtn", "category"],
  ["term-clibtn", "cli"], ["term-wrapupbtn", "wrapup"], ["term-planbtn", "plan"],
  ["term-subprocbtn", "subprocs"], ["term-vmbtn", "vm"], ["term-qabtn", "qa"],
  ["term-threadsbtn", "threads"], ["term-rebrief", "packs"], ["term-chatbtn", "chat"],
];
const CLOSERS = ["button", "x", "back"];

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({
      viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
    });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      // Requests in flight, so the harness can wait for the page to settle.
      window.__inflight = 0;
      const f = window.fetch;
      window.fetch = (...a) => {
        window.__inflight += 1;
        return f(...a).finally(() => { window.__inflight -= 1; });
      };
    });
    const origin = `http://127.0.0.1:${server.address().port}`;
    await page.goto(origin + "/#/s/s101");
    await page.waitForFunction(() => typeof term !== "undefined" && term && term.cols > 0
      && document.body.dataset.page === "terminal", null, { timeout: HARNESS_TIMEOUT });
    await page.waitForTimeout(400);

    // Count every way the terminal could be resized: the grid's own resize
    // event, a resize frame on the session's socket (a stand-in that is
    // open, so a send would go through), and a fit.
    await page.evaluate(() => {
      window.__grid = 0; window.__frames = 0; window.__fits = 0;
      term.onResize(() => { window.__grid += 1; });
      ws = { readyState: WebSocket.OPEN, close() {}, send(frame) {
        if (String(frame).includes('"resize"')) window.__frames += 1;
      } };
      const fit = window.localFit;
      window.localFit = (...a) => { window.__fits += 1; window.__lastFit = performance.now(); return fit(...a); };
      const soon = window.refitSoon;
      window.refitSoon = (...a) => { window.__lastFit = performance.now(); return soon(...a); };
      window.__lastFit = performance.now();
    });
    // The terminal's own strips (queued, window, timers, procs) refit once
    // when their first fetch lands. Under load that is after the wait above
    // and would be counted against the first press. Let the page go quiet
    // (no request in flight, no fit or refit asked for 1s), then count from
    // zero.
    await page.waitForFunction(() => window.__inflight === 0
      && performance.now() - window.__lastFit > 1000, null, { timeout: atLeast(20000), polling: 100 });
    await page.evaluate(() => { window.__grid = 0; window.__frames = 0; window.__fits = 0; });

    const measure = () => page.evaluate(() => {
      const box = (id) => document.getElementById(id).getBoundingClientRect();
      const wf = document.getElementById("term-wf");
      const t = box("terminal"), w = box("term-wf");
      return {
        termH: t.height, termTop: t.top, cols: term.cols, rows: term.rows,
        grid: window.__grid, frames: window.__frames, fits: window.__fits,
        layout: localStorage.getItem(SESSLAYOUT_KEY),
        phone: document.body.classList.contains("split-phone"),
        split: document.body.classList.contains("term-split"),
        wfShown: !wf.classList.contains("hidden") && w.height > 0,
        wf: { top: w.top, bottom: w.bottom, left: w.left, right: w.right },
        term: { top: t.top, bottom: t.bottom, left: t.left, right: t.right },
        kind: wf.querySelector(".split-frame")?.dataset.kind || null,
        // The frame's float box and ⤢ write the desktop's layout; a phone
        // must not be able to press them.
        frameCtl: [...wf.querySelectorAll(".split-frame-float, .split-frame-max")]
          .filter((e) => e.getBoundingClientRect().width > 0).length,
        // The overlay is what a tap in the middle of the terminal reaches.
        onTop: wf.contains(document.elementFromPoint(t.left + t.width / 2, t.top + t.height / 2)),
        histPane: !!(history.state && history.state.phonePane),
      };
    });
    const same = (a, b, what) => {
      assert.equal(b.termH, a.termH, `${what}: terminal height ${a.termH} -> ${b.termH}`);
      assert.equal(b.termTop, a.termTop, `${what}: terminal top ${a.termTop} -> ${b.termTop}`);
      assert.equal(b.cols, a.cols, `${what}: xterm cols ${a.cols} -> ${b.cols}`);
      assert.equal(b.rows, a.rows, `${what}: xterm rows ${a.rows} -> ${b.rows}`);
      assert.equal(b.grid, a.grid, `${what}: ${b.grid - a.grid} grid resize(s)`);
      assert.equal(b.frames, a.frames, `${what}: ${b.frames - a.frames} resize frame(s) toward the PTY`);
      assert.equal(b.fits, a.fits, `${what}: ${b.fits - a.fits} fit(s)`);
      assert.equal(b.layout, a.layout, `${what}: the session's remembered layout changed`);
    };
    const press = (id) => page.evaluate((i) => document.getElementById(i).click(), id);
    const pressed = (id) => page.evaluate((i) => document.getElementById(i).getAttribute("aria-pressed"), id);
    const settle = () => page.waitForTimeout(350);

    assert.equal(await page.evaluate(() => globalThis.PHONE_PANE_OVERLAY), true,
      "PHONE_PANE_OVERLAY is not set");

    const rest = await measure();
    assert.equal(rest.phone, false);
    assert.equal(rest.wfShown, false, "a pane is up at rest");

    let n = 0;
    for (const [btn, kind] of PANES) {
      await press(btn);
      await settle();
      const open = await measure();
      assert.equal(open.phone, true, `${kind}: body.split-phone not set`);
      assert.equal(open.split, false, `${kind}: the docked split came up on a phone`);
      assert.equal(open.wfShown, true, `${kind}: #term-wf is not shown`);
      assert.equal(open.kind, kind, `${kind}: the overlay shows ${open.kind}`);
      assert.equal(open.onTop, true, `${kind}: the pane is not over the terminal`);
      assert.equal(open.frameCtl, 0, `${kind}: the frame's float box or ⤢ is pressable on a phone`);
      for (const side of ["top", "bottom", "left", "right"]) {
        assert.ok(Math.abs(open.wf[side] - open.term[side]) <= 1,
          `${kind}: overlay ${side} ${open.wf[side]} != terminal ${open.term[side]}`);
      }
      assert.equal(await pressed(btn), "true", `${kind}: ${btn} does not read pressed`);
      assert.equal(open.histPane, true, `${kind}: no history entry to go Back from`);
      same(rest, open, `opening ${kind}`);

      const how = CLOSERS[n++ % CLOSERS.length];
      if (how === "button") await press(btn);
      else if (how === "x") await page.locator("#term-wf .split-frame-close").click();
      else await page.goBack();
      await settle();
      const shut = await measure();
      assert.equal(shut.phone, false, `${kind}: still open after ${how}`);
      assert.equal(shut.wfShown, false, `${kind}: #term-wf still shown after ${how}`);
      assert.equal(shut.histPane, false, `${kind}: the pane's history entry is left after ${how}`);
      assert.equal(await pressed(btn), "false", `${kind}: ${btn} still pressed after ${how}`);
      assert.equal(await page.evaluate(() => document.body.dataset.page), "terminal",
        `${kind}: ${how} left the terminal page`);
      same(rest, shut, `closing ${kind} by ${how}`);
    }

    // Another pane's press swaps the overlay; one Back still closes it.
    await press("term-splitbtn");
    await settle();
    await press("term-planbtn");
    await settle();
    let m = await measure();
    assert.equal(m.kind, "plan", "the second press did not swap the pane");
    assert.equal(await pressed("term-splitbtn"), "false");
    await page.goBack();
    await settle();
    m = await measure();
    assert.equal(m.phone, false, "one Back did not close the swapped pane");
    assert.equal(await page.evaluate(() => document.body.dataset.page), "terminal");
    same(rest, m, "swapping panes");

    // A pane ended by something other than its closers leaves its history
    // entry behind. Back can land on that entry later, and the next pane must
    // still close in one Back there (claunch-8czp7.7 review, s7160-rev):
    // (C) open, leave the session's route, come back by Back; (A) open,
    // widen past the breakpoint, narrow again.
    const backCloses = async (what) => {
      await press("term-planbtn");
      await settle();
      let r = await measure();
      assert.equal(r.phone, true, `${what}: the pane did not open`);
      assert.equal(r.kind, "plan");
      await page.goBack();
      await settle();
      r = await measure();
      assert.equal(r.phone, false, `${what}: one Back did not close the pane`);
      assert.equal(r.wfShown, false, `${what}: #term-wf still shown after Back`);
      assert.equal(await pressed("term-planbtn"), "false", `${what}: plan still pressed after Back`);
      assert.equal(await page.evaluate(() => document.body.dataset.page), "terminal",
        `${what}: Back left the terminal page`);
    };
    await press("term-splitbtn");
    await settle();
    await page.evaluate(() => { location.hash = "#/"; });
    await page.waitForFunction(() => document.body.dataset.page !== "terminal", null, { timeout: HARNESS_TIMEOUT });
    await settle();
    await page.goBack();
    await page.waitForFunction(() => document.body.dataset.page === "terminal", null, { timeout: HARNESS_TIMEOUT });
    await settle();
    assert.equal((await measure()).phone, false, "(C) the pane came back with the session");
    await backCloses("(C) after a route round trip");

    await press("term-splitbtn");
    await settle();
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.waitForTimeout(500);
    assert.equal((await measure()).phone, false, "(A) the overlay stayed up at 1280px");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(500);
    assert.equal((await measure()).phone, false, "(A) the pane came back at 390px");
    await backCloses("(A) after a width round trip");
    assert.equal((await measure()).layout, rest.layout, "(A) the width round trip wrote the layout");

    // 1280px: the docked split as before, and remembered.
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.waitForTimeout(500);
    const wide = await measure();
    await press("term-splitbtn");
    await settle();
    m = await measure();
    assert.equal(m.split, true, "1280px: ⬒ run is not the docked split");
    assert.equal(m.phone, false, "1280px: the phone overlay came up");
    assert.equal(m.kind, "run");
    assert.equal(await page.evaluate(() => !document.getElementById("term-split").classList.contains("hidden")),
      true, "1280px: the split bar is not up");
    assert.ok(m.termH < wide.termH - 50, `1280px: the terminal did not give up height (${wide.termH} -> ${m.termH})`);
    assert.ok(m.wf.top >= m.term.bottom, "1280px: the pane is not under the terminal");
    const lay = JSON.parse(m.layout || "{}").s101 || {};
    assert.equal(lay.split, true, "1280px: the layout does not remember the split");
    assert.equal(lay.pane, "run");
    await press("term-splitbtn");
    await settle();
    m = await measure();
    assert.equal(m.split, false, "1280px: ⬒ run did not close the split");
    assert.ok(Math.abs(m.termH - wide.termH) <= 1, "1280px: the terminal did not take its height back");

    assert.deepEqual(errors, []);
    console.log("paneoverlay_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
