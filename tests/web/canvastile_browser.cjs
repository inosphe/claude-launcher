/* A canvas tile is a real terminal with the session's own header on it.

   Contract `claunch-canvas-view-mode-e6w1s` 4절 3단계, and the reason the
   stage exists: stage 1 drew a tile's session as a rendered capture string
   (`canvas-tile-capture`), which is a picture of a terminal rather than one.
   The user's request was the opposite — the tile shows the session the way
   the session screen does.

   What has to hold, and what this harness measures:

     grid      -- the tile holds a mounted xterm (`.xterm` in the tile's
                  `.canvas-tile-term`), not only a `<pre>`, once it is attached;
     header    -- every tile mounts the session header, carrying `data-sh`
                  names rather than ids (an id may appear once per document),
                  with the same control count as the session screen's bar;
     focus     -- exactly one tile is focused; the others' headers are dimmed
                  (opacity < 1) because their controls do not act on them;
     names     -- a tile's controls run against ITS session: pressing the
                  kill control in tile B asks for B, not for the focused tile;
     stop      -- a tile with no channel keeps the capture it had (a stopped
                  window is what 3b draws), and it has no grid of its own.

   The channel itself is stubbed at the page's own seam (`openChannel`), which
   is what `CanvasPage.create` receives from app.js: the harness measures what
   the canvas does with the transport, not the transport (that is
   `tests/test_canvas_attach.py` and `tests/test_terminal_channels.py`). */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");

/* The header template plus its host, exactly as index.html carries them: a
   tile's mount clones the template, so a fixture without it mounts nothing. */
function headerFixture() {
  const open = '<template id="term-header-template">';
  const at = html.indexOf(open);
  const end = html.indexOf("</template>", at) + "</template>".length;
  return '<div id="term-header-host"></div>' + html.slice(at, end);
}

/* The tile's terminal is the one app.js hands the canvas, not a stand-in: a
   stub here measured its own recipe (`disableStdin: true`, no refit) and
   stayed green while the shipped grid took no keys (th-0cdcb8 review,
   m-8374a6f6). So the function named as `terminal:` in app.js's
   `CanvasPage.create({...})` is sliced out of app.js and run as it is; only
   the page-wide globals it may read are given here. */
const app = fs.readFileSync(path.join(root, "app.js"), "utf8");

function sliceFn(name) {
  const start = app.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const open = app.indexOf(") {", start);
  let depth = 0;
  for (let j = open + 2; j < app.length; j++) {
    if (app[j] === "{") depth++;
    else if (app[j] === "}") { depth--; if (!depth) return app.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

const hookName = (() => {
  const m = /CanvasPage\.create\(\{[\s\S]*?\bterminal:\s*([A-Za-z_$][\w$]*)/.exec(app);
  if (!m) throw new Error("app.js hands CanvasPage.create no terminal hook");
  return m[1];
})();

/* The shared terminal module, when the page has one (term-fit.js): the hook
   builds its grid through it, so it is loaded as the page loads it. */
const termFit = path.join(root, "term-fit.js");

/* Kept as plain lines rather than one template literal: the code below is JS
   too, and its own backticks and ${} would be read as this string's. */
const HARNESS = [
  "window.__tiles = [];",
  "window.__asked = [];",
  "window.__terms = {};",
  "window.__bytes = [];",
  "window.__sent = [];",
  // The session window's pause badge, as app.js draws it.
  "const WIN_PAUSE_TEXT = FloatPool.PAUSE_TEXT;",
  "function floatWinKeyOf() { return null; }",
  "function resumeFloatWin() {}",
  `${sliceFn("el")}\n${sliceFn("winSelector")}\n${sliceFn("paintWinPause")}`,
  "window.__paintWinPause = paintWinPause;",
  // The session header's painter, as app.js runs it for the session screen
  // and hands it to the canvas (paintHeaderState), with what it reads.
  "const killUiState = new Map();",
  "function isSessionPinned() { return false; }",
  "function $(id) { return document.getElementById(id); }",
  ["syncTermLife", "paintPinChip", "killControlState", "lifeAllows", "paintKillButton",
    "paintHeaderState"].map(sliceFn).join("\n"),
  "window.__paintHeader = paintHeaderState;",
  // The hook with the page helper it reads (the terminal background).
  `window.__makeTerminal = (function () {\n${sliceFn("terminalPageBackground")}\n`
    + `${sliceFn(hookName)}\nreturn ${hookName};\n})();`,
].join("\n");

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));

    await page.route("**/*", (route) => {
      const url = route.request().url();
      const name = url.split("/").pop().split("?")[0];
      if (url.endsWith("/index.html") || url === "http://cli.test/") {
        return route.fulfill({
          contentType: "text/html",
          body: `<!doctype html><meta charset="utf-8"><div id="layout">`
            + `<div id="canvas-view"></div>${headerFixture()}</div>`,
        });
      }
      if (name.endsWith(".js") || name.endsWith(".css")) {
        const file = path.join(root, name.includes("xterm") ? "vendor/" + name : name);
        return route.fulfill({
          contentType: name.endsWith(".css") ? "text/css" : "text/javascript",
          body: fs.readFileSync(file, "utf8"),
        });
      }
      return route.fulfill({ contentType: "text/plain", body: "" });
    });
    await page.goto("http://cli.test/");
    // The page's two stylesheets in its own order (index.html): xterm's,
    // then the page's. Without xterm's the grid's rows are laid out as plain
    // blocks below the screen and every fit measures as an overflow.
    await page.addStyleTag({ path: path.join(root, "vendor/xterm.css") });
    await page.addStyleTag({ path: path.join(root, "style.css") });
    await page.addScriptTag({ path: path.join(root, "float-pool.js") });
    await page.addScriptTag({ path: path.join(root, "split-frame.js") });
    await page.addScriptTag({ path: path.join(root, "session-header.js") });
    await page.addScriptTag({ path: path.join(root, "term-view.js") });
    await page.addScriptTag({ path: path.join(root, "canvas-page.js") });
    // toolbar.js last, as the page loads it: the tile mounts call Toolbar.of.
    await page.addScriptTag({ path: path.join(root, "toolbar.js") });
    await page.addScriptTag({ path: path.join(root, "vendor/xterm.js") });
    await page.addScriptTag({ path: path.join(root, "vendor/addon-fit.js") });
    if (fs.existsSync(termFit)) await page.addScriptTag({ path: termFit });
    await page.addScriptTag({ content: HARNESS });

    const result = await page.evaluate(() => {
      // The four sessions the canvas may name, one of them held and one
      // unknown to the daemon: those two are what a tile draws as stopped.
      globalThis.sessionsCache = [
        { name: "s1", status: "running", project: "claunch" },
        { name: "s2", status: "running", project: "claunch" },
        { name: "s3", status: "exited", exit_code: 3, project: "claunch" },
        { name: "s4", status: "exited", held_at: "2026-11-16T00:00:00Z",
          project: "claunch" },
        // Opened later by a press (openTile), at a grid no default box has:
        // the tile must start at this size (th-0cdcb8 m-ed983191).
        { name: "s5", status: "running", project: "claunch" },
        // Opened while this page's own session screen holds its size
        // (th-0cdcb8 m-9bbe2df7): the tile takes the size at attach.
        { name: "s6", status: "running", project: "claunch" },
        // A session screen far larger than a default tile (th-0cdcb8
        // m-9caafde1 「세션 페이지에서 800x600 … canvas 에서도 800x600」), and
        // one whose tile is dragged, closed and opened again (m-a8ff5da9).
        { name: "s7", status: "running", project: "claunch" },
        { name: "s8", status: "running", project: "claunch" },
      ];
      // The PTY's grid per session, which only the daemon's `init` carries:
      // the records above are shaped as the dashboard's poll delivers them,
      // and that poll has no `cols`/`rows` (the session list's field
      // whitelist, daemon/api.py). A record carrying them here is what let
      // this harness pass while every live tile opened at the default box
      // (th-0cdcb8 m-115e1410: measured 1246 polled records, none with cols).
      window.__pty = { s5: { cols: 100, rows: 30 }, s6: { cols: 90, rows: 28 },
        s7: { cols: 150, rows: 45 }, s8: { cols: 70, rows: 18 } };
      // Sessions whose size another viewer holds when a tile attaches: the
      // daemon's `init` says `owner: false` unless the attach asked to steal.
      window.__heldElsewhere = new Set(["s6"]);
      // The session the page's own session screen holds the size of.
      window.__screenHolds = "s6";
      globalThis.railMetaText = (s) => {
        if (!s) return "";
        if (s.held_at) return "hold";
        return s.status === "exited" ? `exit ${s.exit_code}` : "";
      };
      const tiles = [];
      CanvasPage.create({
        api: async () => ({ ok: true, json: async () => ({ answers: {} }) }),
        terminal: (spec) => {
          const t = window.__makeTerminal(spec);
          tiles.push({ name: spec.name, tile: t });
          window.__terms[spec.name] = t;
          return t;
        },
        openChannel: (name, opts) => {
          window.__asked.push({ name, opts });
          const link = {
            readyState: 1, name,
            send(frame) {
              if (typeof frame !== "string") {
                // Keystrokes: the bytes a grid typed into this channel.
                window.__bytes.push({ name, n: frame.length || frame.byteLength || 0 });
                return;
              }
              let msg = null;
              try { msg = JSON.parse(frame); } catch {}
              if (msg) window.__sent.push({ name, type: msg.type, cols: msg.cols, rows: msg.rows });
              // The daemon's side of a resize: the PTY takes the grid
              // (session.resize), so the next attach's `init` carries it.
              if (msg && msg.type === "resize") window.__pty[name] = { cols: msg.cols, rows: msg.rows };
              if (msg && msg.type === "focus") window.__focusFrames.push({ name, on: msg.focused });
            },
            close() { this.readyState = 3; },
          };
          window.__links[name] = link;
          // An attach that succeeds: the daemon's `attached`, then its `init`,
          // both on the next turn so the tile's own handlers are in place.
          setTimeout(() => {
            if (link.onopen) link.onopen({});
            // The session's own status, as the daemon's `init` carries it.
            const rec = globalThis.sessionsCache.find((r) => r.name === name) || {};
            const status = rec.status || "running";
            // daemon/ws.py: the attach claims the size when nobody holds it,
            // or when it asks to steal (session.claim_size(force=steal)).
            const owner = !!(opts && opts.steal) || !window.__heldElsewhere.has(name);
            const init = JSON.stringify({
              type: "init", cols: (window.__pty[name] || {}).cols || 80,
              rows: (window.__pty[name] || {}).rows || 24, status,
              pid: 11, owner, exited: status === "exited", alt: false, mouse: false,
            });
            if (link.onmessage) link.onmessage({ data: init });
          }, 0);
          return link;
        },
        setLinkFocus: (link, on) => {
          if (link) window.__focusFrames.push({ name: link.name, on });
        },
        verb: (id, name) => { window.__actions.push({ verb: id, name }); },
        forward: (name, id, value) => { window.__forwarded.push({ name, id, value }); },
        screenHoldsSize: (name) => name === window.__screenHolds,
        maxChannels: () => 16,
        pause: (node, on, onPress) => window.__paintWinPause(node, on, onPress),
        header: (name, status, find) => window.__paintHeader(name, status, find),
        font: { min: () => 8, max: () => 28, size: () => 13 },
      });
      window.__focusFrames = [];
      window.__actions = [];
      window.__forwarded = [];
      window.__links = {};
      // The preset is SEEDED, so the tiles are built by the restore path
      // (`placePreset` → `restoreAttach`), which is the one that must not
      // wake anything: contract 2.2 「복원·프리셋 전환」. A tile opened by a
      // press is measured afterwards, on its own.
      const members = ["s1", "s2", "s3", "s4"].map((session, i) => ({
        session, w: 460, h: 300, right: 24 + i * 26, bottom: 24 + i * 26,
        scale: 1, use: 10 - i, z: 0,
      }));
      // s2 was saved with its own box and text size. A restored tile does not
      // take them (plan q2, user decision 2026-11-18): it opens at its
      // session's PTY grid and the page font, so opening the canvas resizes
      // no session.
      Object.assign(members[1], { w: 540, h: 340, font: 17 });
      localStorage.setItem("claunch_canvaslayout:/", JSON.stringify({
        v: 1,
        projects: {
          claunch: { last: "p1", presets: [
            { id: "p1", name: "캔버스 1", budget: 5, focus: "s1", members },
          ] },
        },
      }));
      CanvasPage.open("claunch");
      return { open: true };
    });
    assert(result.open);

    // The tiles attach on rAF/settle timers of their own.
    const settle = () => page.evaluate(() => new Promise((done) => {
      let n = 8;
      const step = () => (--n ? setTimeout(step, 10) : done());
      setTimeout(step, 10);
    }));
    await settle();
    await settle();
    await page.waitForTimeout(400);

    // The restored tile with a saved box and font (decision Q2), read before
    // anything below touches it.
    const restoredS2 = await page.evaluate(() => {
      const node = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s2");
      const t = window.__terms.s2;
      return {
        w: node ? Math.round(node.getBoundingClientRect().width) : null,
        h: node ? Math.round(node.getBoundingClientRect().height) : null,
        font: t ? t.grid.options.fontSize : null,
        cols: t ? t.grid.cols : null,
        rows: t ? t.grid.rows : null,
        resizes: window.__sent.filter((m) => m.name === "s2" && m.type === "resize"),
        allSent: window.__sent.slice(),
      };
    });

    // Make the focus move visibly: the last tile opened was the held one,
    // which attaches nothing, so the focus is moved to a live tile here and
    // the frames it produces are what this measures.
    const focusFrames = await page.evaluate(() => {
      window.__focusFrames.length = 0;
      CanvasPage.focusTile("s2");
      return window.__focusFrames.slice();
    });
    const state = await page.evaluate(() => {
      const tiles = [...document.querySelectorAll(".canvas-tile")];
      const read = (node) => {
        const head = node.querySelector(".canvas-tile-head .term-header");
        return {
          session: node.dataset.session,
          focused: node.classList.contains("focused"),
          hasHeader: !!head,
          headerIds: head ? head.querySelectorAll("[id]").length : -1,
          dataSh: head ? head.querySelectorAll("[data-sh]").length : -1,
          opacity: head ? Number(getComputedStyle(head).opacity) : null,
          hasGrid: !!node.querySelector(".canvas-tile-term .xterm"),
          gridHidden: node.querySelector(".canvas-tile-term")
            ? node.querySelector(".canvas-tile-term").hidden : null,
          captureHidden: node.querySelector(".canvas-tile-capture")
            ? node.querySelector(".canvas-tile-capture").hidden : null,
          title: head ? (head.querySelector('[data-sh="term-title"]') || {}).textContent : null,
          badge: head ? (head.querySelector('[data-sh="term-status"]') || {}).textContent : null,
        };
      };
      return {
        tiles: tiles.map(read),
        asks: window.__asked.slice(),
        focusFrames: window.__focusFrames.slice(),
        screenHeaderIds: document.querySelectorAll("#term-header [id]").length,
        headerInDoc: document.querySelectorAll("#term-header").length,
      };
    });

    const byName = (n) => state.tiles.find((t) => t.session === n) || {};
    const s1 = byName("s1");
    const s2 = byName("s2");
    const s3 = byName("s3");
    const s4 = byName("s4");

    // Every tile has the session's own header, without ids.
    assert.equal(state.tiles.length, 4, "the canvas did not lay out four tiles");
    for (const t of state.tiles) {
      assert(t.hasHeader, `${t.session} has no session header`);
      assert.equal(t.headerIds, 0,
        `${t.session}'s header carries ${t.headerIds} ids; a copy must carry data-sh instead`);
      assert(t.dataSh >= 40,
        `${t.session}'s header carries only ${t.dataSh} data-sh names`);
      assert.equal(t.title, t.session, `${t.session}'s header names ${t.title}`);
    }
    // The session screen's own header is still the only one with ids.
    assert(state.headerInDoc <= 1, "a copy kept the #term-header id");

    // The attach options: no visit, no wake, and exactly one focused tile.
    // The attach options (contract 2.2/2.4). Every tile attaches as a
    // browse-only viewer; `wake: true` is the PRESS on a tile, and only the
    // tile the reader opened may carry it — a restore or a budget resume must
    // not resurrect every held session the canvas shows.
    for (const ask of state.asks) {
      assert.equal(ask.opts.visit, false, `${ask.name} attached as a visit`);
      assert.equal(typeof ask.opts.focused, "boolean",
        `${ask.name} attached without saying whether it is focused`);
      if (ask.opts.wake) {
        assert(ask.opts.focused,
          `${ask.name} attached with wake:true and without focus; a restore `
          + "resurrected a session nobody pressed");
      }
    }
    // The page opens one tile per call, and opening a tile focuses it, so the
    // attach timestamps legitimately accumulate focus. What must hold is the
    // END state: exactly one tile is focused (asserted below), and the focus
    // frames sent after the last attach left only that one on.
    const finalFocus = {};
    for (const f of state.focusFrames) finalFocus[f.name] = f.on;
    const focused = state.tiles.filter((t) => t.focused);
    assert.equal(focused.length, 1, `${focused.length} tiles are focused`);
    assert.equal(finalFocus[focused[0].session], true,
      "the focused tile was never told it holds the focus: "
        + JSON.stringify(state.focusFrames));

    // A running tile is a real grid; the capture is what a tile that cannot
    // attach shows instead. An exited session still attaches (its final
    // screen is a real screen, and `init.exited` is how the tile learns it),
    // while a HELD one does not: `held` is a stopped window a press wakes
    // (contract 2.2 「hold 세션」).
    assert(s1.hasGrid, "s1 has no mounted xterm");
    assert.equal(s1.gridHidden, false, "s1's grid is hidden while attached");
    assert.equal(s1.captureHidden, true, "s1 still shows a capture over its grid");
    assert.equal(s4.hasGrid, false,
      "the held tile attached, so an auto attach woke the held session");
    assert.equal(state.asks.some((a) => a.name === "s4"), false,
      "an automatic attach reached the held session");

    // The dimming is a computed style, not a class name: it is what a reader
    // sees, and only the focused tile's header is at full strength.
    const dimmed = state.tiles.filter((t) => t.opacity !== null && t.opacity < 1);
    assert.equal(dimmed.length, state.tiles.length - 1,
      `expected ${state.tiles.length - 1} dimmed headers, got ${dimmed.length}`);
    assert.equal((focused[0] || {}).opacity, 1, "the focused tile's header is dimmed");

    // A tile's control acts on that tile's session. Kill is bound on the
    // SECOND tile, which is not the focused one: the hazard this guards is a
    // tile's bar acting on the session screen's session instead.
    const acted = await page.evaluate(() => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((n) => n.dataset.session === "s2");
      const kill = tile.querySelector('.canvas-tile-head [data-sh="term-kill"]');
      if (!kill) return { pressed: false };
      kill.click();
      return { pressed: true, actions: window.__actions.slice() };
    });
    // Which hook name the press reaches is the verb check further down; this
    // one guards the session the press acts on (claunch-1ltfz.1 review (b)).
    assert(acted.actions.some((a) => /kill$/.test(a.verb) && a.name === "s2"),
      "a tile's kill did not act on that tile's session: "
        + JSON.stringify(acted.actions));

    // The press: a reader pressing a held tile is what asks for the wake
    // (contract 2.4 「hold 타일 누름」). The restore above left it stopped, so
    // the attach it makes now is the one carrying `wake: true`.
    const pressed = await page.evaluate(() => {
      window.__asked.length = 0;
      CanvasPage.focusTile("s4");
      return window.__asked.slice();
    });
    assert(pressed.some((a) => a.name === "s4" && a.opts.wake === true),
      "pressing a held tile did not attach it with wake:true: "
        + JSON.stringify(pressed));

    // The bar fits the tile's own column: the tile is 460px wide, so the
    // controls must be glyphs and the overflow ⋯ up, with no horizontal
    // overflow inside the tile (contract 4절 단계 B).
    const fitState = await page.evaluate(() => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((n) => n.dataset.session === "s1");
      const head = tile.querySelector(".canvas-tile-head");
      const bar = head && head.querySelector(".term-header");
      return {
        width: bar ? bar.clientWidth : 0,
        scroll: bar ? bar.scrollWidth : 0,
        glyphs: bar ? bar.querySelectorAll("[data-toolbar-glyph]").length : 0,
        menus: bar ? bar.querySelectorAll('[data-sh="term-more"]').length : 0,
      };
    });
    // The ⋯ is the bar's own (toolbar.js fits each mount); the controls a
    // tile does not carry are out of the row, so a 460px column may keep
    // its labels.
    assert.equal(fitState.menus, 1, "the tile's header has no ⋯ of its own");
    assert(fitState.scroll <= fitState.width + 2,
      `the tile's header overflows it: ${fitState.scroll} > ${fitState.width}`);

    // A live `state` frame moves the tile's badge without waiting for the
    // dashboard tick (contract 3절, the `state` row of the 12-frame table):
    // the session screen's badge reads the same frame, and a tile that only
    // followed the poll would say "running" for a session that just stopped.
    const live = await page.evaluate(() => {
      const before = (name) => {
        const n = [...document.querySelectorAll(".canvas-tile")]
          .find((t) => t.dataset.session === name);
        const badge = n.querySelector('.canvas-tile-head [data-sh="term-status"]');
        // The session's word rides on the window's title (paintState).
        const word = n.querySelector(".float-win-head .split-frame-title");
        return { badge: badge ? badge.textContent : null,
          state: badge ? badge.dataset.state : null,
          line: word ? word.dataset.live : null };
      };
      const was = before("s1");
      const link = window.__links["s1"];
      if (!link || !link.onmessage) return { posted: false, was };
      link.onmessage({ data: JSON.stringify({ type: "state", status: "waiting" }) });
      return { posted: true, was, now: before("s1") };
    });
    assert(live.posted, "the tile has no channel to carry a state frame on");
    assert.equal(live.was.state, "running",
      "the tile's badge did not start at the record's status: "
        + JSON.stringify(live.was));
    assert.equal(live.now.state, "waiting",
      "a live state frame did not move the tile's badge: "
        + JSON.stringify(live.now));
    assert.equal(live.now.badge, "waiting",
      "the badge kept a word the frame no longer says: " + JSON.stringify(live.now));
    assert.equal(live.now.line, "waiting",
      "the tile's title did not take the live word: "
        + JSON.stringify(live.now));

    // The budget's badge (contract 2.1): a canvas holding more tiles than its
    // budget draws the floating window's own 「paused — press to resume」 on the
    // ones that gave their slot up, and pressing one brings it back.
    const budgeted = await page.evaluate(() => {
      const view = document.getElementById("canvas-view");
      const box = view.querySelector(".canvas-budget");
      box.value = "2";
      box.dispatchEvent(new Event("change"));
      const tiles = [...document.querySelectorAll(".canvas-tile")];
      const badges = tiles.map((n) =>
        (n.querySelector(".win-pause") || { textContent: "" }).textContent);
      return {
        badges,
        suspended: tiles.filter((n) => n.classList.contains("win-suspended")).length,
      };
    });
    assert.equal(budgeted.suspended, 2,
      `a budget of 2 over 4 tiles suspended ${budgeted.suspended}`);
    assert.equal(budgeted.badges.filter((t) => /paused/.test(t)).length, 2,
      "the tiles over the budget do not wear the paused badge: "
        + JSON.stringify(budgeted.badges));

    /* ---- the grid behaves as the session screen's does (th-0cdcb8) ----

       Each check below is one defect of the review m-8374a6f6. They are
       reported one by one rather than stopping at the first: which of them
       a commit fixes is what the review asked to see. */
    const results = [];
    const check = (label, ok, detail) => {
      results.push({ label, ok: !!ok, detail });
    };
    const wait = (ms) => page.evaluate((n) => new Promise((r) => setTimeout(r, n)), ms);

    // How many grids each tile's terminal host holds: one, or the tile shows
    // an old frame over a new one (defect 2).
    const gridCounts = () => page.evaluate(() =>
      [...document.querySelectorAll(".canvas-tile")].map((n) => ({
        session: n.dataset.session,
        grids: n.querySelectorAll(".xterm").length,
      })));

    // A paused tile's head stays a head (claunch-canvas-implement-lntx1.3.1.1):
    // the badge covers the tile's body only, so the window head's ⧉·⤢·× and
    // the header bar's controls are still what a press at their centre hits.
    const pausedHead = await page.evaluate(() => {
      const out = [];
      for (const n of document.querySelectorAll(".canvas-tile.win-suspended")) {
        const badge = n.querySelector(".win-pause");
        const body = n.querySelector(".float-win-body");
        const controls = [...n.querySelectorAll(".float-win-head button, .canvas-tile-head button")]
          .filter((b) => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
        const covered = controls.filter((b) => {
          const r = b.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          // Tiles overlap on this board, so a press can land on a tile
          // stacked above: only something of this tile's own covers it.
          return !!hit && hit.closest(".canvas-tile") === n && !b.contains(hit);
        }).map((b) => `${b.className}|${b.textContent.trim()}`);
        out.push({
          session: n.dataset.session,
          controls: controls.length,
          covered,
          badgeInBody: !!(badge && body && body.contains(badge)),
        });
      }
      return out;
    });
    check("a paused tile's head controls are not under its badge",
      pausedHead.length === 2 && pausedHead.every((t) => t.controls > 0 && t.covered.length === 0),
      pausedHead);
    check("a paused tile's badge covers its body, not its head",
      pausedHead.length === 2 && pausedHead.every((t) => t.badgeInBody), pausedHead);

    // Budget back up: the tiles that gave their slot up attach again.
    await page.evaluate(() => {
      const box = document.querySelector("#canvas-view .canvas-budget");
      box.value = "5";
      box.dispatchEvent(new Event("change"));
    });
    await settle();
    const afterBudget = await gridCounts();
    check("budget return leaves one grid per tile",
      afterBudget.every((t) => t.grids <= 1), afterBudget);

    await page.evaluate(() => { CanvasPage.stop(); CanvasPage.open("claunch"); });
    await settle();
    await settle();
    const afterReopen = await gridCounts();
    check("stop() then open() leaves one grid per tile",
      afterReopen.every((t) => t.grids <= 1), afterReopen);

    // Keys (defect 1): the focused tile's grid sends what is typed on its own
    // channel; a tile the reader is not on sends nothing.
    await page.evaluate(() => CanvasPage.focusTile("s2"));
    await settle();
    // Where the keyboard focus actually is when the keys are typed: a
    // background tile's check means nothing unless its own grid had it.
    const typeInto = async (name) => {
      const holder = await page.evaluate((n) => {
        window.__bytes.length = 0;
        const tile = [...document.querySelectorAll(".canvas-tile")]
          .find((t) => t.dataset.session === n);
        const area = tile && tile.querySelector(".xterm-helper-textarea");
        if (area) area.focus();
        const at = document.activeElement && document.activeElement.closest(".canvas-tile");
        return at ? at.dataset.session : null;
      }, name);
      await page.keyboard.type("ab");
      await wait(50);
      const bytes = await page.evaluate(() => window.__bytes.slice());
      bytes.holder = holder;
      return bytes;
    };
    const typedFocused = await typeInto("s2");
    check("the focused tile sends its keys on its own channel",
      typedFocused.some((b) => b.name === "s2" && b.n > 0)
        && typedFocused.every((b) => b.name === "s2"), typedFocused);
    // s1 came back from stop()/open() without its slot (a restore wakes
    // nothing, contract 2.2), so its grid's box is hidden and cannot take the
    // keyboard. A press attaches it; the canvas focus then goes back to s2
    // while the keyboard is put in s1's grid — a background tile holding the
    // keyboard, which is the case this check is about.
    await page.evaluate(() => CanvasPage.focusTile("s1"));
    await settle();
    await page.evaluate(() => CanvasPage.focusTile("s2"));
    await settle();
    const typedBehind = await typeInto("s1");
    check("a tile that is not focused sends no keys",
      typedBehind.holder === "s1" && typedBehind.length === 0,
      { holder: typedBehind.holder, bytes: typedBehind.slice() });

    // The fit (defect 4): after the tile's box, the space above the grid, or
    // the window changes, the grid fills its host to within one cell and
    // draws nothing outside the tile.
    const measure = (name) => page.evaluate((n) => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === n);
      const xt = tile && tile.querySelector(".xterm");
      const screen = xt && xt.querySelector(".xterm-screen");
      const term = window.__terms[n];
      const grid = term && (term.grid || term.term);
      if (!xt || !screen || !grid) return { ok: false, why: "no grid" };
      const host = xt.parentElement;
      // The content box, which is what the fit addon measures: the host wears
      // `#terminal`'s padding (style.css), as the session screen's does.
      const hb = host.getBoundingClientRect();
      const hs = getComputedStyle(host);
      const padX = parseFloat(hs.paddingLeft) + parseFloat(hs.paddingRight);
      const padY = parseFloat(hs.paddingTop) + parseFloat(hs.paddingBottom);
      const h = { width: hb.width - padX, height: hb.height - padY };
      const s = screen.getBoundingClientRect();
      const t = tile.getBoundingClientRect();
      const b = document.querySelector("#canvas-view .canvas-board");
      const br = b ? b.getBoundingClientRect() : null;
      const cellW = s.width / grid.cols;
      const cellH = s.height / grid.rows;
      return {
        cols: grid.cols, rows: grid.rows, cellW, cellH,
        host: [Math.round(h.width), Math.round(h.height)],
        screen: [Math.round(s.width), Math.round(s.height)],
        gapW: h.width - s.width, gapH: h.height - s.height,
        inside: s.right <= t.right + 1 && s.bottom <= t.bottom + 1,
        onBoard: !br || (t.right <= br.right + 1 && t.bottom <= br.bottom + 1
          && t.left >= br.left - 1 && t.top >= br.top - 1),
        scroll: host.scrollWidth > host.clientWidth + 1
          || host.scrollHeight > host.clientHeight + 1,
      };
    }, name);
    // Within one cell of the host on each axis; across, FitAddon also keeps
    // the scrollbar's 14px free whenever the grid has a scrollback, which the
    // session screen's grid has too (scrollback 5000, term-fit.js).
    const SCROLLBAR = 14;
    const fits = (m) => m && m.cols > 0 && m.inside && !m.scroll
      && m.gapW >= -1 && m.gapW < m.cellW + SCROLLBAR + 1
      && m.gapH >= -1 && m.gapH < m.cellH + 1;

    await page.evaluate(() => CanvasPage.focusTile("s1"));
    await settle();
    await page.evaluate(() => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s1");
      tile.style.width = `${tile.offsetWidth + 180}px`;
      tile.style.height = `${tile.offsetHeight + 120}px`;
    });
    await wait(400);
    const grown = await measure("s1");
    check("the grid refits after the tile's box grows", fits(grown), grown);

    await page.evaluate(() => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s1");
      const xt = tile.querySelector(".xterm");
      const filler = document.createElement("div");
      filler.className = "harness-filler";
      filler.style.cssText = "height:48px;flex:none";
      xt.parentElement.parentElement.insertBefore(filler, xt.parentElement);
    });
    await wait(400);
    const squeezed = await measure("s1");
    check("the grid refits after the space above it changes", fits(squeezed), squeezed);

    await page.setViewportSize({ width: 1000, height: 640 });
    await wait(500);
    const narrowed = await measure("s1");
    check("after the window shrinks the tile stays on the board and the grid fits",
      fits(narrowed) && narrowed.onBoard, narrowed);
    await page.setViewportSize({ width: 1600, height: 1000 });
    await wait(300);

    // A tile that does not hold the size (defect 3): it mirrors the owner's
    // grid, whatever its shape, and shrinks the glyphs until the whole of it
    // is inside the tile — the session screen's fitView. No scrollbar, and
    // no resize sent for a size another viewer holds.
    const mirrored = await page.evaluate(() => {
      window.__sent.length = 0;
      const link = window.__links["s2"];
      if (!link || !link.onmessage) return { posted: false };
      link.onmessage({ data: JSON.stringify({ type: "size_owner", owner: false, held: true }) });
      link.onmessage({ data: JSON.stringify({ type: "resize", cols: 100, rows: 30 }) });
      return { posted: true };
    });
    await wait(400);
    const foreign = mirrored.posted ? await measure("s2") : { ok: false, why: "no link" };
    const claims = await page.evaluate(() =>
      window.__sent.filter((m) => m.name === "s2" && m.type === "resize"));
    check("a tile without the size mirrors the owner's grid and fits it in the tile",
      foreign.cols === 100 && foreign.rows === 30 && foreign.inside && !foreign.scroll,
      foreign);
    check("a tile without the size does not send a resize", claims.length === 0, claims);

    /* ---- contention: another viewer holds the size (th-0cdcb8 m-9bbe2df7)

       The tile's own take-size button is up while it mirrors, and pressing it
       takes the size for THIS tile — it is not forwarded to the session
       screen, whose button would size the session to that screen. */
    const chipOf = (n) => page.evaluate((name) => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === name);
      const chip = tile && tile.querySelector('.canvas-tile-head [data-sh="term-size"]');
      const t = window.__terms[name];
      return {
        exists: !!chip,
        shown: !!chip && !chip.classList.contains("hidden"),
        owner: t ? t.owner.get() : null,
      };
    }, n);
    const contested = await chipOf("s2");
    check("a tile mirroring another viewer's size shows its take-size button",
      contested.exists && contested.shown && contested.owner === false, contested);
    const stolen = await page.evaluate(() => {
      window.__sent.length = 0;
      window.__forwarded.length = 0;
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s2");
      tile.querySelector('.canvas-tile-head [data-sh="term-size"]').click();
      return {
        sent: window.__sent.filter((m) => m.name === "s2").map((m) => m.type),
        forwarded: window.__forwarded.slice(),
      };
    });
    const afterSteal = await chipOf("s2");
    check("the tile's take-size button takes the size for the tile itself",
      stolen.sent[0] === "steal" && stolen.sent.includes("resize")
        && stolen.forwarded.length === 0
        && afterSteal.owner === true && !afterSteal.shown,
      { stolen, afterSteal });

    /* ---- the tile's header (review m-8374a6f6, 지시 4; th-0cdcb8 m-8872ca3c) ----

       A tile's bar is the session screen's bar, painted by the session
       screen's painter about the tile's session, and carrying every control
       the session screen's bar carries. */
    const headerOf = (name) => page.evaluate((n) => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === n);
      const bar = tile && tile.querySelector(".canvas-tile-head .term-header");
      if (!bar) return null;
      const shown = (el) => el.getClientRects().length > 0
        && getComputedStyle(el).visibility !== "hidden";
      const visible = [...bar.querySelectorAll("[data-sh]")].filter(shown)
        .map((el) => el.dataset.sh);
      const ctl = (k) => bar.querySelector(`[data-sh="${k}"]`);
      const more = ctl("term-more");
      return {
        width: Math.round(bar.getBoundingClientRect().width),
        visible,
        glyphs: bar.querySelectorAll("[data-toolbar-glyph]").length,
        overflowed: bar.querySelectorAll(".toolbar-overflow").length,
        moreShown: !!(more && shown(more)),
        resume: ctl("term-resume") && ctl("term-resume").disabled,
        pause: ctl("term-pause") && ctl("term-pause").disabled,
        badge: ctl("term-status") && ctl("term-status").textContent,
      };
    }, name);
    const narrow = await headerOf("s2");
    check("a tile's header carries the session screen's controls, folding into ⋯",
      narrow && ["term-title", "term-status", "term-goto", "term-brief",
        "term-details", "term-more"].every((k) => narrow.visible.includes(k))
        && narrow.moreShown,
      narrow);

    // The painter is the session screen's: an ended session's bar offers
    // resume and no pause, as the session screen's does for it.
    const ended = await headerOf("s3");
    check("an ended tile's lifecycle group is painted by the session header's painter",
      ended && ended.resume === false && ended.pause === true && ended.badge === "exited",
      ended);

    // Wide: nothing folds into ⋯, and every control the session screen's
    // bar draws is on the row — the pane buttons, the view switch, the brief,
    // the details. The bar now carries all of them, so at this width some
    // trade their labels for glyphs, as the session screen's bar does.
    await page.evaluate(() => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s2");
      tile.style.width = "1200px";
    });
    await wait(400);
    const wide = await headerOf("s2");
    check("a wide tile's header keeps every control on its row",
      wide && wide.width > 1000 && wide.overflowed === 0 && !wide.moreShown, wide);
    check("a wide tile's header shows the controls a trimmed bar hid",
      wide && ["term-goto", "term-brief", "term-view", "term-details", "term-conn",
        "term-panesbtn", "term-pin", "term-kill"]
        .every((k) => wide.visible.includes(k)),
      wide && wide.visible);
    // The panes are one button with a list (claunch-u7mcb.6), on a tile as on
    // the session screen: a pane's own button is a source of that list and
    // never on the bar, however wide the tile.
    check("a wide tile's header shows no pane button but the panes button",
      wide && !wide.visible.some((k) => ["term-splitbtn", "term-threadsbtn", "term-qabtn",
        "term-planbtn", "term-rebrief"].includes(k)),
      wide && wide.visible);

    // The two lines of a tile (th-0cdcb8 m-7519da7b 「두 줄 중 위쪽으로」): the
    // window's head, which drags the tile, on top; the session's bar under it.
    const order = await page.evaluate(() => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s2");
      const head = tile.querySelector(".float-win-head");
      const bar = tile.querySelector(".canvas-tile-head");
      const kids = [...tile.children];
      return {
        headIndex: kids.indexOf(head), barIndex: kids.indexOf(bar),
        headTop: Math.round(head.getBoundingClientRect().top),
        barTop: Math.round(bar.getBoundingClientRect().top),
        tileTop: Math.round(tile.getBoundingClientRect().top),
      };
    });
    check("a tile's drag head is its top line, the session bar under it",
      order.headIndex === 0 && order.barIndex === 1
        && order.headTop <= order.tileTop + 2 && order.barTop > order.headTop,
      order);

    // A press on the bar: a lifecycle control acts on the tile's session in
    // place. Nothing is carried to the session screen any more
    // (claunch-1ltfz.4 removed hooks.forward): a control the tile's tables do
    // not name keeps its own default action, and the page stays on the canvas.
    const presses = await page.evaluate(() => {
      window.__actions.length = 0;
      window.__forwarded.length = 0;
      const before = location.hash;
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s2");
      const bar = tile.querySelector(".canvas-tile-head .term-header");
      const ctl = (k) => bar.querySelector(`[data-sh="${k}"]`);
      ctl("term-kill").click();
      ctl("term-brief").click();
      ctl("term-title").click();
      // The verbs that used to be carried to the session screen
      // (claunch-1ltfz.1): each runs on the tile's session, on the canvas.
      for (const k of ["term-goto", "term-details", "term-fork", "term-merge",
                       "term-reviewreq", "term-retro", "term-observer", "term-webdebug"]) {
        const c = ctl(k);
        if (c) c.click();
      }
      const html = ctl("term-view").querySelector('input[value="html"]');
      if (html) html.click();
      return {
        before, after: location.hash,
        actions: window.__actions.slice(), forwarded: window.__forwarded.slice(),
        htmlChecked: html ? html.checked : null,
      };
    });
    check("a tile's lifecycle press and its title act on its session in place",
      presses.actions.length >= 2
        && /kill$/.test(presses.actions[0].verb)
        && /(term-title|copy-name)$/.test(presses.actions[1].verb)
        && presses.actions.every((a) => a.name === "s2"), presses);
    check("a tile's goto and the other session verbs run on its session, on the canvas",
      ["term-goto", "term-details", "term-fork", "term-merge", "term-reviewreq",
       "term-retro", "term-observer", "term-webdebug"]
        .every((k) => presses.actions.some((a) => a.verb === k && a.name === "s2"))
        && !presses.forwarded.some((f) => f.id === "term-goto"), presses);
    check("a tile's other presses are carried nowhere and the page stays put",
      presses.forwarded.length === 0 && presses.before === presses.after, presses);

    /* ---- the grid's colour (th-0cdcb8 m-8872ca3c 「하단 흰색 바」) ----

       Under the light theme the session window's `#terminal` keeps the
       terminal's own page colour; a tile's grid box is that box. */
    const colours = await page.evaluate(() => {
      document.documentElement.dataset.theme = "light";
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s2");
      const host = tile.querySelector(".canvas-tile-term");
      const cs = getComputedStyle(host);
      const out = { bg: cs.backgroundColor, padding: cs.paddingTop };
      delete document.documentElement.dataset.theme;
      return out;
    });
    check("a tile's grid box wears the terminal's colour under the light theme",
      colours.bg === "rgb(20, 22, 26)" && colours.padding === "6px", colours);

    /* ---- the first size (th-0cdcb8 m-ed983191) ----

       A tile opened by a press starts at its session's current grid, so the
       claim it sends asks for the size the session already has: no resize
       the daemon would act on, no repaint. */
    await page.evaluate(() => { window.__sent.length = 0; CanvasPage.openTile("s5"); });
    await settle();
    await wait(400);
    const opened = await measure("s5");
    const s5sent = await page.evaluate(() =>
      window.__sent.filter((m) => m.name === "s5" && m.type === "resize"));
    check("a tile opened by a press starts at its session's grid",
      opened.cols === 100 && opened.rows === 30 && opened.inside && !opened.scroll
        && s5sent.every((m) => m.cols === 100 && m.rows === 30),
      { opened, s5sent });

    /* ---- the opening size and the size ownership (th-0cdcb8 m-9bbe2df7)

       「세션 pty를 original DPI로 redraw 필요 없는 사이즈로」: the tile opens at
       the reader's text size (13px here) with the grid the PTY has, and says
       no resize at all while opening. 「tile window에서 ownership을」: the tile
       holds the size, and its grip resizes the PTY. s6's size is held by this
       page's own session screen, which is what a canvas opened from a session
       meets: the attach takes it (`steal`), since both viewers are the reader. */
    const openStats = (n) => page.evaluate((name) => {
      const t = window.__terms[name];
      const ask = window.__asked.filter((a) => a.name === name).pop();
      return {
        font: t ? t.grid.options.fontSize : null,
        owner: t ? t.owner.get() : null,
        steal: ask ? ask.opts.steal : null,
        resizes: window.__sent.filter((m) => m.name === name && m.type === "resize"),
      };
    }, n);
    const s5stats = await openStats("s5");
    check("a tile opens at the reader's text size, owns the size, and sends no resize",
      s5stats.font === 13 && s5stats.owner === true && s5stats.resizes.length === 0,
      s5stats);

    await page.evaluate(() => { window.__sent.length = 0; CanvasPage.openTile("s6"); });
    await settle();
    await wait(400);
    const s6grid = await measure("s6");
    const s6stats = await openStats("s6");
    check("a tile on a session this page's screen sizes takes the size at attach",
      s6stats.steal === true && s6stats.owner === true, s6stats);
    check("that tile opens at the session's grid and the reader's text size, with no resize",
      s6grid.cols === 90 && s6grid.rows === 28 && s6grid.inside && !s6grid.scroll
        && s6stats.font === 13 && s6stats.resizes.length === 0,
      { s6grid, s6stats });
    const s5ask = await openStats("s5");
    check("a tile on a session nobody else on this page sizes does not steal",
      s5ask.steal === false, s5ask);

    // The tile's window owns the size: growing it resizes the PTY.
    await page.evaluate(() => {
      window.__sent.length = 0;
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s6");
      tile.style.width = `${tile.getBoundingClientRect().width + 160}px`;
    });
    await wait(500);
    const s6grown = await measure("s6");
    const grownSent = await page.evaluate(() =>
      window.__sent.filter((m) => m.name === "s6" && m.type === "resize"));
    check("growing an owning tile resizes the session to the tile's grid",
      s6grown.cols > 90 && grownSent.length > 0
        && grownSent[grownSent.length - 1].cols === s6grown.cols,
      { s6grown, grownSent });


    /* ---- the opening size is the PTY's, and the grip says it once
       (th-0cdcb8 m-115e1410, m-a8ff5da9, m-9caafde1) ----

       The page's records carry no size, so the `init` frame is where a tile
       opened now learns the grid it is sized to. A session screen at 150×45
       opens as a 150×45 tile at the reader's text size with no resize at
       all; a grip drag tells the PTY once, at the release; and a tile closed
       and opened again comes back at the size the drag left. */
    await page.evaluate(() => { window.__sent.length = 0; CanvasPage.openTile("s7"); });
    await settle();
    await wait(400);
    const s7grid = await measure("s7");
    const s7stats = await openStats("s7");
    check("a tile opens at the PTY's grid when the page's records carry no size",
      s7grid.cols === 150 && s7grid.rows === 45 && s7grid.inside && !s7grid.scroll
        && s7stats.font === 13,
      { s7grid, s7stats });
    check("that tile sends no resize while opening",
      s7stats.resizes.length === 0, s7stats);

    await page.evaluate(() => { CanvasPage.closeTile("s7"); window.__sent.length = 0; CanvasPage.openTile("s8"); });
    await settle();
    await wait(400);
    const s8open = await measure("s8");
    const grip = await page.evaluate(() => {
      window.__sent.length = 0;
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s8");
      const r = tile.querySelector(".split-frame-grip").getBoundingClientRect();
      return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
    });
    // Slower than the grid's refit debounce, so a refit per step would show.
    await page.mouse.move(grip.x, grip.y);
    await page.mouse.down();
    for (let i = 1; i <= 8; i++) {
      await page.mouse.move(grip.x - i * 20, grip.y - i * 12);
      await wait(120);
    }
    const midDrag = await page.evaluate(() =>
      window.__sent.filter((m) => m.name === "s8" && m.type === "resize").length);
    await page.mouse.up();
    await wait(400);
    const s8drag = await measure("s8");
    const dragSent = await page.evaluate(() =>
      window.__sent.filter((m) => m.name === "s8" && m.type === "resize"));
    check("a grip drag keeps the PTY out until the release, then says the size once",
      s8open.cols === 70 && s8drag.cols < 70 && midDrag === 0 && dragSent.length === 1
        && dragSent[0].cols === s8drag.cols && dragSent[0].rows === s8drag.rows,
      { s8open, s8drag, midDrag, dragSent });

    await page.evaluate(() => { CanvasPage.closeTile("s8"); window.__sent.length = 0; CanvasPage.openTile("s8"); });
    await settle();
    await wait(400);
    const s8again = await measure("s8");
    const againSent = await page.evaluate(() =>
      window.__sent.filter((m) => m.name === "s8" && m.type === "resize"));
    check("a tile closed and opened again comes back at the size its grip left",
      s8again.cols === s8drag.cols && s8again.rows === s8drag.rows && againSent.length === 0,
      { s8again, s8drag, againSent });

    /* ---- a restored tile keeps the preset's box and font; a press does not
       take them (decision Q2, issue evidence 3) ---- */
    check("a restored tile opens at its session's grid and the page font, not the preset's box, and sends no resize",
      restoredS2.font === 13 && restoredS2.w !== 540
        && restoredS2.cols === 80 && restoredS2.rows === 24
        && restoredS2.allSent.filter((m) => m.type === "resize").length === 0,
      restoredS2);
    await page.evaluate(() => { CanvasPage.closeTile("s2"); window.__sent.length = 0; CanvasPage.openTile("s2"); });
    await settle();
    await wait(400);
    const s2again = await measure("s2");
    const s2reopen = await page.evaluate(() => {
      const node = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === "s2");
      return {
        w: node ? Math.round(node.getBoundingClientRect().width) : null,
        font: window.__terms.s2 ? window.__terms.s2.grid.options.fontSize : null,
        pty: window.__pty.s2 || { cols: 80, rows: 24 },
        resizes: window.__sent.filter((m) => m.name === "s2" && m.type === "resize"),
      };
    });
    check("a tile closed and opened by a press takes the page font and the PTY's grid, not the preset's",
      s2reopen.font === 13 && s2reopen.w !== 540
        && s2again.cols === s2reopen.pty.cols && s2again.rows === s2reopen.pty.rows
        && s2reopen.resizes.length === 0,
      { s2again, s2reopen });

    for (const r of results) {
      console.log(`${r.ok ? "ok  " : "RED "} ${r.label}`
        + (r.ok ? "" : ` -- ${JSON.stringify(r.detail)}`));
    }
    const red = results.filter((r) => !r.ok);
    assert.equal(red.length, 0, `${red.length} of ${results.length} checks failed: `
      + red.map((r) => r.label).join(" | "));

    assert.deepEqual(errors, [], "page errors: " + errors.join(" | "));
    console.log(`tile terminal: ${state.tiles.length} tiles, `
      + `${s1.dataSh} header names each (0 ids), `
      + `${state.asks.length} attaches (visit:false), 1 focused, `
      + `${dimmed.length} dimmed; s2's kill acted on s2`);
  } finally {
    await browser.close();
  }
})().catch((err) => {
  console.error(err && err.message ? err.message : err);
  process.exit(1);
});
