/* The canvas's stacking order is one list, and every way of pressing a window
   moves it by the rule the user stated (claunch-gjy42, th-0cdcb8):

     a session -- a press on its tile, opening its tile, its tab while the
                  canvas is up (m-96dc0a43, m-fbfb1700, m-2a179001): that
                  session's pane windows come forward in the order they had,
                  and the tile paints one above them;
     a pane    -- a press on the window, or its header button opening it
                  (m-576b67d9, m-390fcc00): the session's other panes, then
                  the tile, then that pane on top;
     closing   -- a closed window leaves the order; closing a tile closes its
                  panes;
     reload    -- the canvas comes back in the order it was left.

   This harness does not list cases. It keeps its own model of that list,
   drives the shipped page (index.html, the real app.js and canvas-page.js)
   through a fixed-seed random sequence of those operations, and after every
   step asserts:

     1. every tile and pane window on the board paints at a distinct
        computed z-index, and the windows sorted by it are the model's list
        (suspended windows included: over the budget a window stops drawing,
        it keeps its place);
     2. the step's own expectation: the window the rule puts in front is in
        front (for a pane press, the last two are [tile, pane]);
     3. the address did not change -- a tab or a tile press keeps the canvas.

   And once, outside the sequence:

     4. a preset saved by an older page, with two windows on one z value,
        restores to distinct z-indexes in the saved order (ties keep the
        `members` order);
     5. canvas-page.js writes `style.zIndex` in exactly one place;
     6. a press on a tile makes its session the most recent tab, as opening
        the session's page does (m-e3be14c1).

   A failure prints the seed and the step, which is the case to keep. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const NAMES = ["s1", "s2", "s3", "s4"];
const sessions = NAMES.map((name) => ({
  name, status: "running", cwd: "/repo/claunch", project: "claunch",
  harness: "claude", profile: "work", role: "worker",
  created_at: "2026-11-18T08:00:00Z", task: "fixture task",
}));
const EMPTY = {
  threads: [], questions: [], answers: {}, items: [], steps: [], closure: [],
  plan: null, value: null, sessions: [],
};
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = EMPTY;
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test", max_channels: 16 };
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

/* mulberry32: a seeded generator, so a red run names a sequence that replays. */
function rng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const SEED = Number(process.env.CANVAS_STACK_SEED || 20261119);
const STEPS = Number(process.env.CANVAS_STACK_STEPS || 120);
const PANES = { talk: "term-threadsbtn", plan: "term-planbtn" };

/* ---- the model: the rule, written once, independent of the page ---- */
const tid = (s) => `t:${s}`;
const pid = (s, slot) => `p:${s}:${slot}`;
let model = [];
const panesOf = (s, except) => model.filter((id) => id.startsWith(`p:${s}:`) && id !== except);
function front(ids) { model = model.filter((id) => !ids.includes(id)).concat(ids); }
function frontSession(s) { front([...panesOf(s), tid(s)]); }
function frontPane(s, slot) { front([...panesOf(s, pid(s, slot)), tid(s), pid(s, slot)]); }
const openTiles = () => NAMES.filter((s) => model.includes(tid(s)));
const openPanes = () => model.filter((id) => id.startsWith("p:"));
// Pane-button presses made while another session's pane was up: the case
// where the press's two steps (frontSession, then frontPanel) could leave the
// other session's windows out of place.
let crossPress = 0;

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
    });
    const origin = `http://127.0.0.1:${server.address().port}`;
    const ready = () => page.waitForFunction(() => document.body.dataset.page === "canvas"
      && globalThis.CanvasPage && typeof sessionsCache !== "undefined"
      && sessionsCache && sessionsCache.length === 4, null, { timeout: HARNESS_TIMEOUT });
    await page.goto(origin + "/#/canvas?project=claunch");
    await ready();
    const hash = await page.evaluate(() => location.hash);

    /* The board as it paints: every window, sorted back to front by its
       computed z-index. */
    const board = () => page.evaluate(() => [...document.querySelectorAll(".canvas-tile, .canvas-panel")]
      .map((n) => ({
        id: n.classList.contains("canvas-tile") ? `t:${n.dataset.session}`
          : `p:${n.dataset.session}:${n.dataset.slot}`,
        z: Number(getComputedStyle(n).zIndex),
      })));
    let where = "";
    async function check(what) {
      const got = await board();
      const zs = got.map((w) => w.z);
      assert.equal(new Set(zs).size, zs.length,
        `${where} ${what}: two windows on one z-index ${JSON.stringify(got)}`);
      assert.ok(zs.every(Number.isFinite), `${where} ${what}: a window paints at z auto ${JSON.stringify(got)}`);
      const order = got.slice().sort((a, b) => a.z - b.z).map((w) => w.id);
      assert.deepEqual(order, model, `${where} ${what}: painted order differs from the rule`);
      // The page's own list holds exactly the windows on the board: a closed
      // window that stayed in it would hold an index nobody paints.
      assert.deepEqual(await page.evaluate(() => CanvasPage.stackOrder().map((id) => id.split("\u0001").join(":"))), model,
        `${where} ${what}: CanvasPage's stack differs from the board`);
    }
    const waitPane = (s, slot, up) => page.waitForFunction(([n, sl, u]) =>
      [...document.querySelectorAll(".canvas-panel")]
        .some((w) => w.dataset.session === n && w.dataset.slot === sl) === u,
    [s, slot, up], { timeout: HARNESS_TIMEOUT });
    const waitTiles = (n) => page.waitForFunction((k) => document.querySelectorAll(".canvas-tile").length === k
      && [...document.querySelectorAll(".canvas-tile")].every(
        (t) => t.querySelector('[data-sh="term-threadsbtn"]')), n, { timeout: HARNESS_TIMEOUT });

    /* ---- the operations, each as the reader makes it ---- */
    const ops = {
      async openTile(r) {
        const s = NAMES[Math.floor(r() * NAMES.length)];
        // openSession is what every link and card calls on the canvas.
        await page.evaluate((n) => openSession(n, {}), s);
        frontSession(s);
        await waitTiles(openTiles().length);
        return `openTile ${s}`;
      },
      async tileClick(r) {
        const open = openTiles();
        if (!open.length) return null;
        const s = open[Math.floor(r() * open.length)];
        await page.evaluate((n) => {
          const t = [...document.querySelectorAll(".canvas-tile")].find((x) => x.dataset.session === n);
          const body = t.querySelector(".float-body, .split-body") || t;
          body.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, button: 0, pointerType: "mouse" }));
        }, s);
        frontSession(s);
        return `tileClick ${s}`;
      },
      async paneButton(r) {
        const open = openTiles();
        if (!open.length) return null;
        const s = open[Math.floor(r() * open.length)];
        const slot = r() < 0.6 ? "talk" : "plan";
        const was = model.includes(pid(s, slot));
        // A real press: pointerdown on the button (the tile's own capture
        // listener sees it first), then its click.
        await page.evaluate(([n, b]) => {
          const t = [...document.querySelectorAll(".canvas-tile")].find((x) => x.dataset.session === n);
          const btn = t.querySelector(`[data-sh="${b}"]`);
          btn.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, button: 0, pointerType: "mouse" }));
          btn.click();
        }, [s, PANES[slot]]);
        if (model.some((id) => id.startsWith("p:") && !id.startsWith(`p:${s}:`))) crossPress += 1;
        if (was) { frontSession(s); model = model.filter((id) => id !== pid(s, slot)); }
        else frontPane(s, slot);
        await waitPane(s, slot, !was);
        return `paneButton ${s} ${slot} (${was ? "close" : "open"})`;
      },
      async paneClick(r) {
        const open = openPanes();
        if (!open.length) return null;
        const id = open[Math.floor(r() * open.length)];
        const [, s, slot] = id.split(":");
        await page.evaluate(([n, sl]) => {
          const w = [...document.querySelectorAll(".canvas-panel")]
            .find((x) => x.dataset.session === n && x.dataset.slot === sl);
          const body = w.querySelector(".sf-body, .split-body") || w;
          body.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, button: 0, pointerType: "mouse" }));
        }, [s, slot]);
        frontPane(s, slot);
        // The rule's own shape for a pane press: [tile, pane] at the end.
        assert.deepEqual(model.slice(-2), [tid(s), id]);
        return `paneClick ${s} ${slot}`;
      },
      async tabClick(r) {
        const open = openTiles();
        const s = (open.length && r() < 0.7) ? open[Math.floor(r() * open.length)]
          : NAMES[Math.floor(r() * NAMES.length)];
        const present = await page.evaluate((n) => {
          const a = document.querySelector(`#session-tabs .session-tab-open[data-name="${n}"]`);
          if (!a) return false;
          a.click();
          return true;
        }, s);
        if (!present) return null;
        frontSession(s);
        await waitTiles(openTiles().length);
        return `tabClick ${s}`;
      },
      async closeTile(r) {
        const open = openTiles();
        if (open.length < 2) return null;
        const s = open[Math.floor(r() * open.length)];
        await page.evaluate((n) => CanvasPage.closeTile(n), s);
        model = model.filter((id) => id !== tid(s) && !id.startsWith(`p:${s}:`));
        await waitTiles(openTiles().length);
        return `closeTile ${s}`;
      },
      async reload() {
        await page.reload();
        await ready();
        await waitTiles(openTiles().length);
        await page.waitForFunction((k) => document.querySelectorAll(".canvas-panel").length === k,
          openPanes().length, { timeout: HARNESS_TIMEOUT });
        await page.waitForTimeout(200);
        return "reload";
      },
    };
    const WEIGHTS = [["openTile", 3], ["tileClick", 5], ["paneButton", 5], ["paneClick", 5],
      ["tabClick", 3], ["closeTile", 1], ["reload", 1]];
    const total = WEIGHTS.reduce((a, [, w]) => a + w, 0);
    const pick = (r) => {
      let x = r() * total;
      for (const [k, w] of WEIGHTS) { if ((x -= w) < 0) return k; }
      return WEIGHTS[0][0];
    };

    // Start with two tiles, so the first presses have something to order.
    for (const s of ["s1", "s2"]) {
      await page.evaluate((n) => openSession(n, {}), s);
      frontSession(s);
    }
    await waitTiles(2);
    where = `seed=${SEED} step=0`;
    await check("start");

    const r = rng(SEED);
    for (let step = 1; step <= STEPS; step += 1) {
      let did = null;
      for (let tries = 0; !did && tries < 10; tries += 1) did = await ops[pick(r)](r);
      if (!did) continue;
      where = `seed=${SEED} step=${step} (${did})`;
      await check("after");
      assert.equal(await page.evaluate(() => location.hash), hash, `${where}: the address moved`);
      assert.equal(await page.evaluate(() => document.body.dataset.page), "canvas", `${where}: left the canvas`);
    }

    // A pane press is the last thing before a reload: the order it made is
    // the one that comes back (the press is saved like a tile press is).
    if (!openPanes().length) { await ops.paneButton(() => 0); }
    {
      const back = model.find((id) => id.startsWith("p:"));
      const [, s, slot] = back.split(":");
      await page.evaluate(([n, sl]) => {
        const w = [...document.querySelectorAll(".canvas-panel")]
          .find((x) => x.dataset.session === n && x.dataset.slot === sl);
        w.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, button: 0, pointerType: "mouse" }));
      }, [s, slot]);
      frontPane(s, slot);
      await ops.reload();
      where = `pane press ${back} then reload`;
      await check("restored");
    }

    // 6. a tile press makes its session the most recent tab.
    for (const s of openTiles()) {
      await page.evaluate((n) => {
        const t = [...document.querySelectorAll(".canvas-tile")].find((x) => x.dataset.session === n);
        t.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, button: 0, pointerType: "mouse" }));
      }, s);
      assert.equal(await page.evaluate(() => sessionTabHistory.latest()), s,
        `a press on ${s}'s tile makes it the most recent tab`);
    }

    // 4. an older preset with two windows on one z value.
    await page.evaluate(() => {
      const key = Object.keys(localStorage).find((k) => k.startsWith("claunch_canvaslayout:"));
      const blob = JSON.parse(localStorage.getItem(key));
      const mine = Object.values(blob.projects).find((x) => x && Array.isArray(x.presets) && x.presets.length);
      const p = mine.presets.find((x) => x.id === mine.last) || mine.presets[0];
      const box = { w: 420, h: 260, right: 40, bottom: 40, font: null, use: 0 };
      p.members = [
        { session: "s1", ...box, z: 12 },
        { session: "s2", ...box, z: 12 },
        { session: "s3", ...box, z: 40 },
      ];
      p.panels = [{ session: "s1", kind: "plan", w: 300, h: 200, right: 60, bottom: 60, scale: 1, z: 12 }];
      localStorage.setItem(key, JSON.stringify(blob));
    });
    await page.reload();
    await ready();
    await waitTiles(3);
    await page.waitForFunction(() => document.querySelectorAll(".canvas-panel").length === 1, null, { timeout: HARNESS_TIMEOUT });
    // Ties keep the saved order: members as listed, then panels.
    model = ["t:s1", "t:s2", "p:s1:plan", "t:s3"];
    where = "older preset";
    await check("restored");

    // The board is its own stacking context, so no count of windows reaches
    // the notice strip (#notices 30).
    assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector(".canvas-board")).isolation),
      "isolate", "the canvas board isolates its windows' z-indexes");

    // 5. one writer of style.zIndex in canvas-page.js.
    const src = fs.readFileSync(path.join(root, "canvas-page.js"), "utf8");
    const writes = src.split("\n").filter((l) => /\.style\.zIndex\s*=(?!=)/.test(l) && !/^\s*(\/\/|\*)/.test(l));
    assert.equal(writes.length, 1, `canvas-page.js writes style.zIndex in one place: ${JSON.stringify(writes)}`);

    assert.deepEqual(errors, [], "no page errors");
    assert.ok(crossPress > 0, "the sequence pressed a pane button while another session's pane was up");
    console.log(`canvasstack_browser: ok (seed ${SEED}, ${STEPS} steps, ${crossPress} cross-session pane presses)`);
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
