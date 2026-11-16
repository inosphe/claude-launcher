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

/* xterm renders into canvas/GPU surfaces; a headless page without a GPU still
   gets the DOM it builds, which is what "a real grid is mounted" means here.
   Kept as plain lines rather than one template literal: the code below is JS
   too, and its own backticks and ${} would be read as this string's. */
const HARNESS = [
  "window.__tiles = [];",
  "window.__asked = [];",
  // The seam app.js fills: a stub transport that answers an attach with an
  // init frame, so a tile reaches its attached state without a daemon.
  "window.__makeTerminal = (spec) => {",
  "  const grid = new Terminal({ scrollback: 100, disableStdin: true });",
  "  const fit = new FitAddon.FitAddon();",
  "  grid.loadAddon(fit);",
  "  grid.open(spec.host);",
  "  const writes = [];",
  "  return {",
  "    grid, writes,",
  "    setLink() {}, setOwns() {},",
  "    guard(fn) { return fn(); },",
  "    fit() {}, ownSize() {}, refitSoon() {},",
  "    writeGrid(bytes) { writes.push(bytes.length); },",
  "    dispose() { try { grid.dispose(); } catch (e) {} },",
  "  };",
  "};",
].join("\n");

(async () => {
  const browser = await chromium.launch({ headless: true });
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
      ];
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
          return t;
        },
        openChannel: (name, opts) => {
          window.__asked.push({ name, opts });
          const link = {
            readyState: 1, name,
            send(frame) {
              let msg = null;
              try { msg = JSON.parse(frame); } catch {}
              if (msg && msg.type === "focus") window.__focusFrames.push({ name, on: msg.focused });
            },
            close() { this.readyState = 3; },
          };
          window.__links[name] = link;
          // An attach that succeeds: the daemon's `attached`, then its `init`,
          // both on the next turn so the tile's own handlers are in place.
          setTimeout(() => {
            if (link.onopen) link.onopen({});
            const init = JSON.stringify({
              type: "init", cols: 80, rows: 24, status: "running",
              pid: 11, owner: true, exited: false, alt: false, mouse: false,
            });
            if (link.onmessage) link.onmessage({ data: init });
          }, 0);
          return link;
        },
        setLinkFocus: (link, on) => {
          if (link) window.__focusFrames.push({ name: link.name, on });
        },
        action: (verb, name) => { window.__actions.push({ verb, name }); },
        maxChannels: () => 16,
      });
      window.__focusFrames = [];
      window.__actions = [];
      window.__links = {};
      // The preset is SEEDED, so the tiles are built by the restore path
      // (`placePreset` → `restoreAttach`), which is the one that must not
      // wake anything: contract 2.2 「복원·프리셋 전환」. A tile opened by a
      // press is measured afterwards, on its own.
      const members = ["s1", "s2", "s3", "s4"].map((session, i) => ({
        session, w: 460, h: 300, right: 24 + i * 26, bottom: 24 + i * 26,
        scale: 1, use: 10 - i, z: 0,
      }));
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
          stateWord: (node.querySelector(".canvas-tile-state") || {}).textContent,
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
    assert(acted.actions.some((a) => a.verb === "kill" && a.name === "s2"),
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
    assert(fitState.glyphs > 0,
      "the tile's header kept every label in a 460px column: "
        + JSON.stringify(fitState));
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
        const word = n.querySelector(".canvas-tile-state");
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
      "the tile's state line did not take the live word: "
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
        (n.querySelector(".canvas-tile-pause") || { textContent: "" }).textContent);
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
