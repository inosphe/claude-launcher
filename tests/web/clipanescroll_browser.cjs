/* The session cli pane's terminal: it fills its box, keeps the newest line
   inside it, and says there is scrollback (claunch-0ujpi).

   What went wrong without this: the pane's ResizeObserver watched `.cli-pane`,
   the pane's root. The proposal strip growing above the terminal takes height
   off the terminal's box and leaves the root's height alone, so no fit ran.
   The grid kept the row count it had for the taller box, xterm drew past the
   bottom of the box, and the newest line (the prompt under it) sat outside the
   visible area -- the report "it works only after you resize the panel once",
   since a panel resize is what finally moved the root.

   Three things have to hold, on the shipped page with the real cli-pane.js:
     fit     -- the grid ends inside `.cli-pane-term` at mount, after output,
                and after the proposal strip takes height off the box;
     newest  -- the last row xterm holds is drawn inside the box (that row is
                the prompt the reader types at);
     bar     -- xterm's own vertical scrollbar is on screen, not only while
                the wheel turns, as soon as there is scrollback, and nothing
                of it is drawn when there is none. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

/* The shipped page, minus its boot: the harness opens the one split pane it
   measures and never asks the fixture for a session list. */
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    return res.end("{}");
  }
  const name = url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, "");
  try {
    let body = fs.readFileSync(path.join(root, name));
    if (name === "app.js") body = body.toString().replace(/^boot\(\);$/m, "");
    res.setHeader("Content-Type", name.endsWith(".js") ? "application/javascript"
      : name.endsWith(".css") ? "text/css" : "text/html");
    res.end(body);
  } catch { res.statusCode = 404; res.end(); }
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.waitForFunction(() => globalThis.CliPane && globalThis.SplitFrame
      && typeof syncSplitPane === "function", null, { timeout: HARNESS_TIMEOUT });

    /* Mount the pane the way the page does: a floating window at a fixed box,
       then the daemon's init frame. The socket is a stub -- this measures
       geometry, not the daemon. */
    await page.evaluate(async () => {
      window.WebSocket = class {
        constructor(url) { this.url = url; this.readyState = 1; window.__ws = this; }
        send() {} close() { this.readyState = 3; }
        frame(o) { this.onmessage({ data: JSON.stringify(o) }); }
        bin(bytes) { this.onmessage({ data: bytes.buffer }); }
      };
      const T = globalThis.Terminal;
      globalThis.Terminal = function (opts) { const t = new T(opts); window.__term = t; return t; };
      globalThis.Terminal.prototype = T.prototype;
      currentName = "clipane";
      currentPage = "terminal";
      setSessLayout("clipane", {
        float: true, split: false, max: false, floatPanes: ["cli"],
        floats: { cli: { w: 600, h: 440, right: 10, bottom: 10 } },
      });
      syncSplitPane();
      await new Promise((r) => setTimeout(r, 400));
      window.__ws.frame({ type: "init", cols: 72, rows: 24, exited: false,
        session: "clipane", suggestions: [] });
      await new Promise((r) => setTimeout(r, 300));
    });

    const look = () => page.evaluate(() => {
      const host = document.querySelector('.float-win[data-kind="cli"]');
      const box = host.querySelector(".cli-pane-term");
      const term = window.__term;
      const bar = box.querySelector(".xterm .xterm-scrollable-element > .scrollbar.vertical");
      const slider = bar && bar.querySelector(".slider");
      const screen = box.querySelector(".xterm-screen").getBoundingClientRect();
      const area = box.getBoundingClientRect();
      const barBox = bar ? bar.getBoundingClientRect() : null;
      // What a click on the scrollbar's lane would land on: the bar has to own
      // it only while the bar is shown, or the empty lane swallows presses
      // meant for the terminal's right edge.
      const inLane = barBox && barBox.width > 0
        ? document.elementFromPoint(
            Math.round(barBox.left + barBox.width / 2),
            Math.round(barBox.top + barBox.height / 2))
        : null;
      return {
        rows: term.rows, cols: term.cols,
        baseY: term.buffer.active.baseY,
        boxH: Math.round(area.height), boxW: Math.round(area.width),
        screenH: Math.round(screen.height),
        screenBottom: Math.round(screen.bottom - area.top),
        axis: term._core._renderService.dimensions.css.cell.height,
        bar: bar ? {
          classes: String(bar.className),
          opacity: getComputedStyle(bar).opacity,
          events: getComputedStyle(bar).pointerEvents,
          width: Math.round(barBox.width),
          height: Math.round(barBox.height),
          slider: slider ? Math.round(slider.getBoundingClientRect().height) : 0,
          // What is painted in the lane: the bar's own background when it is
          // shown, the terminal's when it is not (xterm's classes are the
          // switch; the CSS may only widen or narrow their effect).
          inLane: inLane ? String(inLane.className || inLane.tagName) : null,
          laneOwnsClick: !!(inLane && bar.contains(inLane)),
        } : null,
      };
    });

    const fits = (s, where) => {
      // The drawn grid never outgrows the box it is measured against. A row of
      // slack covers the sub-pixel the cell height carries.
      assert.ok(s.screenH <= s.boxH + Math.ceil(s.axis),
                `${where}: the grid (${s.screenH}px) outgrew its box (${s.boxH}px)`);
    };

    // ---- 1. at mount: the grid fits, and the bar says nothing is above ----
    // A bar that is drawn here would be a lane of paint on an empty terminal
    // and a click target over the grid's right edge, so the state xterm gives
    // an empty buffer (`invisible scrollbar vertical`) has to be left alone.
    const mounted = await look();
    fits(mounted, "at mount");
    assert.equal(mounted.bar && mounted.bar.height, mounted.screenH,
                 `the scrollbar does not stand beside the grid: ${JSON.stringify(mounted)}`);
    assert.equal(mounted.bar.slider, mounted.bar.height,
                 `with no scrollback the slider fills the bar: ${JSON.stringify(mounted.bar)}`);
    assert.equal(mounted.bar.opacity, "0",
                 `no scrollback, but the bar is painted: ${JSON.stringify(mounted.bar)}`);
    assert.equal(mounted.bar.events, "none",
                 `no scrollback, but the bar takes presses: ${JSON.stringify(mounted.bar)}`);
    assert.equal(mounted.bar.laneOwnsClick, false,
                 `a press on the empty lane lands on the bar, not the terminal: ${JSON.stringify(mounted.bar)}`);

    // ---- 2. light output: still no scrollback, still nothing to point at ----
    await page.evaluate(async () => {
      window.__ws.bin(new TextEncoder().encode("$ echo hi\r\nhi\r\n$ "));
      await new Promise((r) => setTimeout(r, 400));
    });
    const light = await look();
    fits(light, "after a line of output");
    assert.equal(light.baseY, 0, "two lines are no scrollback");
    assert.equal(light.bar.opacity, "0",
                 `two lines are no scrollback, but the bar is painted: ${JSON.stringify(light.bar)}`);
    assert.equal(light.bar.laneOwnsClick, false,
                 `the empty lane takes the press after two lines: ${JSON.stringify(light.bar)}`);

    // ---- 3. long output: the newest row stays inside the box, and the bar
    //         is on screen without the wheel (the report's "a scrollbar"). ----
    await page.evaluate(async () => {
      let text = "";
      for (let i = 0; i < 400; i += 1) text += `out ${i}\r\n`;
      window.__ws.bin(new TextEncoder().encode(text));
      await new Promise((r) => setTimeout(r, 700));
    });
    const long = await look();
    fits(long, "after 400 lines");
    assert.ok(long.baseY > 0, "400 lines are scrollback");
    assert.equal(long.screenBottom, long.screenH, "the drawn screen starts at the box's top");
    assert.ok(long.bar && long.bar.opacity === "1" && long.bar.events === "auto",
              `the scrollbar is not on screen while idle: ${JSON.stringify(long.bar)}`);
    assert.ok(long.bar.slider > 0 && long.bar.slider < long.bar.height,
              `the slider does not show a history: ${JSON.stringify(long.bar)}`);
    assert.equal(long.bar.laneOwnsClick, true,
                 `the shown bar does not own its lane: ${JSON.stringify(long.bar)}`);

    // ---- 4. the proposal strip: it takes height off the terminal's box with
    //         no panel resize. The grid has to follow, or the newest line goes
    //         under the clip -- the reported case. ----
    const beforeStrip = await look();
    await page.evaluate(async () => {
      window.__ws.frame({ type: "suggestions", items: [1, 2, 3, 4, 5].map((i) => ({
        id: `sug${i}`, session: "clipane", text: `run something ${i}`, why: "a reason",
      })) });
      await new Promise((r) => setTimeout(r, 700));
    });
    const stripped = await look();
    assert.ok(stripped.boxH < beforeStrip.boxH,
              `the strip did not take height off the box: ${beforeStrip.boxH} -> ${stripped.boxH}`);
    fits(stripped, "after the proposal strip appeared");
    assert.equal(stripped.screenBottom, stripped.screenH,
                 "the drawn screen no longer starts at the box's top");
    assert.ok(stripped.rows < beforeStrip.rows,
              `the grid kept the taller box's rows (${beforeStrip.rows} -> ${stripped.rows})`);

    // And the prompt's row is inside: the last row is drawn within the box.
    const lastRow = await page.evaluate(() => {
      const box = document.querySelector('.float-win[data-kind="cli"] .cli-pane-term');
      const area = box.getBoundingClientRect();
      const rows = [...box.querySelectorAll(".xterm-rows > div")];
      const last = rows[rows.length - 1];
      if (!last) return null;
      return { bottom: Math.round(last.getBoundingClientRect().bottom - area.top),
               text: (last.textContent || "").trim() };
    });
    if (lastRow) {
      assert.ok(lastRow.bottom <= stripped.boxH + 1,
                `the newest row is outside the box: ${JSON.stringify(lastRow)} of ${stripped.boxH}px`);
    }

    assert.deepEqual(errors, [], "the page raised an error");
    console.log("ok: session cli pane fits and shows its scrollbar");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
