/* The floating session window's grip resizes the box the grid is drawn in, and
   the grid has to follow it (claunch-arhf5.1).

   What went wrong without this: a window's box is painted as the four CSS
   variables app.js writes (--float-w/-h/-right/-bottom), and #terminal is
   flex-sized from it. Nothing in that path raises the page's `resize` event,
   so no refit was ever asked for — the grid stayed at the size it had. A
   grown window drew the session into a corner of it, and a shrunk one drew
   past #terminal's edge, where `overflow: hidden` cut the output off. The
   promise here is the one the reader asked for: the canvas is redrawn to fit
   the window, with no scrolling inside it.

   Three things have to hold, and this drives the shipped app.js in a real
   browser to check them:
     follow -- the grid refits while the hand is still dragging, not only at
               the release, so the session is never drawn at a size its window
               does not have;
     inside -- the drawn screen ends inside #terminal's content box at both a
               larger and a smaller box, and #terminal has nothing to scroll;
     once   -- one manipulation sends the PTY one size frame. A refit per
               pointermove would reflow the session's TUI dozens of times per
               drag (floatFitQuiet, floatFitSettle in app.js). */
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../../src/claude_launcher/web/static");

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    await page.addInitScript(() => { window.setInterval = () => 0; });
    await page.route("http://refit.test/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith("/api/")) return route.fulfill({ json: {} });
      const name = url.pathname === "/" ? "index.html"
        : url.pathname.replace(/^\/static\//, "").replace(/^\//, "");
      let body;
      try { body = fs.readFileSync(path.join(root, name)); }
      catch { return route.fulfill({ status: 404, body: "" }); }
      // boot() wants a daemon; this harness sets up the one screen it measures.
      if (name === "app.js") body = body.toString().replace(/^boot\(\);$/m, '');
      const type = name.endsWith(".js") ? "text/javascript"
        : name.endsWith(".css") ? "text/css" : "text/html";
      return route.fulfill({ body, contentType: type });
    });
    await page.goto("http://refit.test/");

    const setup = await page.evaluate(() => {
      currentName = "refit";
      currentPage = "terminal";
      setSessLayout("refit", { float: true, floatPanes: [] });
      syncSplitPane();
      term = new Terminal({ fontSize: 13, scrollback: 1000 });
      fitAddon = new FitAddon.FitAddon();
      term.loadAddon(fitAddon);
      term.open(document.getElementById("terminal"));
      // A socket that records what this viewer would have told the PTY.
      ws = {
        readyState: 1,
        send(raw) {
          const frame = JSON.parse(raw);
          if (frame.type === "resize") window.__probe.frames.push(frame);
        },
      };
      window.__probe = { grid: 0, frames: [] };
      // The shipped pair of listeners, in the order freshAttach wires them:
      // the size this viewer sends, then the count of grid changes.
      localFit();
      term.onResize(sendOwnSize);
      term.onResize(() => { window.__probe.grid += 1; });
      localFit();
      return {
        floating: document.body.classList.contains("split-float"),
        inWindow: document.getElementById("terminal").parentNode.id,
        cols: term.cols,
        rows: term.rows,
      };
    });
    assert.equal(setup.floating, true, "the page did not enter floating mode");
    assert.equal(setup.inWindow, "term-session-body",
                 "the terminal did not move into the session window");

    const snap = () => page.evaluate(() => {
      const host = document.getElementById("terminal");
      const screen = host.querySelector(".xterm-screen");
      const win = document.getElementById("term-session").getBoundingClientRect();
      const cs = getComputedStyle(host);
      const padL = parseFloat(cs.paddingLeft) || 0;
      const padR = parseFloat(cs.paddingRight) || 0;
      const padB = parseFloat(cs.paddingBottom) || 0;
      const box = host.getBoundingClientRect();
      const drawn = screen ? screen.getBoundingClientRect() : null;
      return {
        cols: term.cols, rows: term.rows,
        win: { w: Math.round(win.width), h: Math.round(win.height) },
        // #terminal is content-box: clientWidth/Height include its padding.
        content: {
          right: box.left + host.clientWidth - padR,
          bottom: box.top + host.clientHeight - padB,
          left: box.left + padL,
        },
        drawn: drawn && { right: drawn.right, bottom: drawn.bottom, left: drawn.left },
        overflows: host.scrollWidth > host.clientWidth + 1
          || host.scrollHeight > host.clientHeight + 1,
        grid: window.__probe.grid,
        frames: window.__probe.frames.length,
      };
    });

    const gripBox = await page.evaluate(() => {
      const g = document.querySelector("#term-session .split-frame-grip");
      const r = g.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    const dragFrom = async (dx, dy, steps = 8) => {
      await page.mouse.move(gripBox.x, gripBox.y);
      await page.mouse.down();
      for (let i = 1; i <= steps; i++) {
        await page.mouse.move(gripBox.x + (dx * i) / steps, gripBox.y + (dy * i) / steps);
      }
    };

    const before = await snap();
    assert.equal(before.overflows, false, "the grid already overflowed its box before any drag");

    // ---- shrink first: the window opens at the box the docked column gave it,
    //      so there is room to take away but little to add ----
    await dragFrom(-260, -170);
    await page.waitForTimeout(120);        // a frame or two for the live refit
    const midShrink = await snap();
    assert.ok(midShrink.rows < before.rows || midShrink.cols < before.cols,
              `the grid did not follow the shrinking box mid-drag: ${before.cols}x${before.rows} -> ${midShrink.cols}x${midShrink.rows}`);
    assert.equal(midShrink.frames, 0,
                 "a pointermove sent the PTY a size frame; the drag must settle once at the release");

    await page.mouse.up();
    await page.waitForTimeout(120);
    const shrunk = await snap();
    assert.equal(shrunk.frames, 1, `a shrink drag sent ${shrunk.frames} resize frames, not 1`);
    assert.ok(shrunk.win.w < before.win.w && shrunk.win.h < before.win.h,
              `the window did not shrink: ${JSON.stringify(before.win)} -> ${JSON.stringify(shrunk.win)}`);
    assert.ok(shrunk.cols < before.cols || shrunk.rows < before.rows,
              "the window shrank and the grid did not");
    assert.equal(shrunk.overflows, false, "the shrunk box clips the grid — overflow:hidden cut the session");
    assert.ok(shrunk.drawn.right <= shrunk.content.right + 0.5,
              `the drawn screen runs past the content box: ${shrunk.drawn.right} > ${shrunk.content.right}`);
    assert.ok(shrunk.drawn.bottom <= shrunk.content.bottom + 0.5,
              `the drawn screen runs below the content box: ${shrunk.drawn.bottom} > ${shrunk.content.bottom}`);

    // ---- grow back: still one frame, and the grid fills the new box ----
    const grip2 = await page.evaluate(() => {
      const g = document.querySelector("#term-session .split-frame-grip");
      const r = g.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    await page.mouse.move(grip2.x, grip2.y);
    await page.mouse.down();
    for (let i = 1; i <= 8; i++) {
      await page.mouse.move(grip2.x + (200 * i) / 8, grip2.y + (120 * i) / 8);
    }
    await page.mouse.up();
    await page.waitForTimeout(120);
    const grown = await snap();
    assert.equal(grown.frames, 2, `the second drag did not send exactly one more frame (${grown.frames})`);
    assert.ok(grown.win.w > shrunk.win.w && grown.win.h > shrunk.win.h,
              `the window did not grow back: ${JSON.stringify(shrunk.win)} -> ${JSON.stringify(grown.win)}`);
    assert.ok(grown.cols > shrunk.cols || grown.rows > shrunk.rows,
              "the window grew and the grid did not");
    assert.equal(grown.overflows, false, "the grown box clips the grid");
    assert.ok(grown.drawn.right <= grown.content.right + 0.5
              && grown.drawn.bottom <= grown.content.bottom + 0.5,
              "the drawn screen left the content box after the grow");

    // ---- a size the grid cannot reach stays honest: the frame still goes out
    //      once even when the live refit already landed on the final grid ----
    const grip3 = await page.evaluate(() => {
      const g = document.querySelector("#term-session .split-frame-grip");
      const r = g.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    await page.mouse.move(grip3.x, grip3.y);
    await page.mouse.down();
    await page.mouse.move(grip3.x + 40, grip3.y + 30);
    await page.waitForTimeout(80);
    await page.mouse.up();
    await page.waitForTimeout(120);
    const settled = await snap();
    assert.equal(settled.frames, 3,
                 `a small nudge sent ${settled.frames - 2} frames; the release must always settle once`);

    // ---- a box that changes with no drag at all: this is what clampFloatWins
    //      does when the page shrinks under a window, and the session window
    //      opening or closing. Nothing here calls the drag path, so only the
    //      observer on #terminal can be what refits the grid ----
    await page.evaluate(() => {
      const win = document.getElementById("term-session");
      win.style.setProperty("--float-w", "520px");
      win.style.setProperty("--float-h", "330px");
    });
    await page.waitForTimeout(200);
    const clamped = await snap();
    assert.ok(clamped.win.w < settled.win.w && clamped.win.h < settled.win.h,
              `the window box did not change: ${JSON.stringify(settled.win)} -> ${JSON.stringify(clamped.win)}`);
    assert.ok(clamped.cols < settled.cols || clamped.rows < settled.rows,
              `the box shrank with no drag and the grid did not follow: ${settled.cols}x${settled.rows} -> ${clamped.cols}x${clamped.rows}`);
    assert.equal(clamped.overflows, false, "the clamped box clips the grid");
    assert.ok(clamped.drawn.right <= clamped.content.right + 0.5
              && clamped.drawn.bottom <= clamped.content.bottom + 0.5,
              "the drawn screen left the content box after a box change with no drag");
    assert.equal(clamped.frames, 4,
                 `a box change outside a drag sent ${clamped.frames - 3} frames, not 1`);

    console.log("ok: float session window refit");
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
