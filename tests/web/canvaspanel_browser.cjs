/* A canvas tile's pane buttons open that session's pane as a canvas window
   (claunch-canvas-implement-lntx1.5, contract `claunch-canvas-view-mode-e6w1s`
   4절 2단계). Before this, every one of them went through forwardHeaderPress
   and the page left the canvas for `#/s/<name>`.

   tests/web/canvaspanel_check.js holds the same rules over a stub DOM and a
   stub `pane` hook. This harness is the shipped page: index.html, the real
   app.js (only its trailing `boot();` is the page's own), the real
   SplitFrame, and the real pane modules app.js's mountPaneInstance draws
   with. What it measures, in Chromium:

     address -- pressing a tile's [data-sh="term-threadsbtn"] leaves
                location.hash where it was (the canvas is still the page);
     window  -- the press puts a `.canvas-panel` window for that tile's
                session on the board, and that window holds a live
                `.th-pane` drawn by its own TalkPane instance;
     two     -- the same press on a second tile opens a second window, and
                both windows keep their `.th-pane` (one instance does not
                unmount the other, which the singleton modules did);
     second  -- a second pane of the first session (plan) opens beside its
                threads window, and the threads window is still drawn;
     toggle  -- the threads button reads aria-pressed=true while its window
                is up, and pressing it again closes that window only.

   The daemon is a fixture server: the session list names two sessions and
   every other /api/ answer is an empty list, so each pane draws its empty
   state. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const sessions = ["s1", "s2"].map((name) => ({
  name, status: "running", cwd: "/repo/claunch", project: "claunch",
  harness: "claude", profile: "work", role: "worker",
  created_at: "2026-11-18T08:00:00Z", task: "fixture task",
}));

/* Every answer a pane may read, empty: a threads list, a QA list, a plan
   with no steps. Pane modules read the field they need off it. */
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
    await page.goto(origin + "/#/canvas?project=claunch");
    await page.waitForFunction(() => document.body.dataset.page === "canvas"
      && globalThis.CanvasPage && typeof sessionsCache !== "undefined"
      && sessionsCache && sessionsCache.length === 2, null, { timeout: HARNESS_TIMEOUT });

    await page.evaluate(() => { CanvasPage.openTile("s1"); CanvasPage.openTile("s2"); });
    await page.waitForFunction(() => document.querySelectorAll(".canvas-tile").length === 2
      && [...document.querySelectorAll(".canvas-tile")].every(
        (t) => t.querySelector('[data-sh="term-threadsbtn"]')), null, { timeout: HARNESS_TIMEOUT });
    const hash = await page.evaluate(() => location.hash);

    const press = (name, id) => page.evaluate(([n, b]) => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === n);
      const btn = tile && tile.querySelector(`[data-sh="${b}"]`);
      if (!btn) return false;
      btn.click();
      return true;
    }, [name, id]);
    const windows = () => page.evaluate(() => [...document.querySelectorAll(".canvas-panel")]
      .map((n) => ({
        session: n.dataset.session, slot: n.dataset.slot,
        th: n.querySelectorAll(".th-pane").length,
        text: (n.querySelector(".split-body, .sf-body") || n).textContent.trim().length,
      })));
    const pressed = (name, id) => page.evaluate(([n, b]) => {
      const tile = [...document.querySelectorAll(".canvas-tile")]
        .find((t) => t.dataset.session === n);
      return tile.querySelector(`[data-sh="${b}"]`).getAttribute("aria-pressed");
    }, [name, id]);
    const talk = (w, session) => w.find((x) => x.session === session && x.slot === "talk");

    // address + window
    assert.equal(await press("s1", "term-threadsbtn"), true, "s1 tile has a threads button");
    await page.waitForFunction(() => document.querySelector(".canvas-panel .th-pane"), null, { timeout: HARNESS_TIMEOUT });
    let w = await windows();
    assert.equal(await page.evaluate(() => location.hash), hash, "the threads press keeps the address");
    assert.equal(await page.evaluate(() => document.body.dataset.page), "canvas", "the canvas is still the page");
    assert.equal(w.length, 1, `one panel window: ${JSON.stringify(w)}`);
    assert.equal(w[0].session, "s1");
    assert.equal(w[0].th, 1, "the window holds a live threads pane");
    assert.equal(await pressed("s1", "term-threadsbtn"), "true", "the button reads pressed while its window is up");

    // two sessions' windows
    assert.equal(await press("s2", "term-threadsbtn"), true);
    await page.waitForFunction(() => document.querySelectorAll(".canvas-panel .th-pane").length === 2,
      null, { timeout: HARNESS_TIMEOUT });
    w = await windows();
    assert.equal(w.length, 2, `two panel windows: ${JSON.stringify(w)}`);
    assert.equal(talk(w, "s1").th, 1, "s1's threads pane is still mounted after s2's opened");
    assert.equal(talk(w, "s2").th, 1, "s2's window holds its own threads pane");

    // a second pane of the same session
    assert.equal(await press("s1", "term-planbtn"), true, "s1 tile has a plan button");
    await page.waitForFunction(() => [...document.querySelectorAll(".canvas-panel")]
      .some((n) => n.dataset.session === "s1" && n.dataset.slot === "plan"), null, { timeout: HARNESS_TIMEOUT });
    await page.waitForTimeout(300);
    w = await windows();
    assert.equal(w.length, 3, `three panel windows: ${JSON.stringify(w)}`);
    const plan = w.find((x) => x.session === "s1" && x.slot === "plan");
    assert.ok(plan.text > 0, "the plan window is drawn by the plan pane");
    assert.equal(talk(w, "s1").th, 1, "s1's threads window is still drawn beside its plan window");
    assert.equal(await page.evaluate(() => location.hash), hash, "the plan press keeps the address");

    // toggle
    assert.equal(await press("s1", "term-threadsbtn"), true);
    await page.waitForTimeout(200);
    w = await windows();
    assert.equal(talk(w, "s1"), undefined, `a second press closes s1's threads window: ${JSON.stringify(w)}`);
    assert.equal(talk(w, "s2").th, 1, "s2's threads window stays up");
    assert.ok(w.find((x) => x.session === "s1" && x.slot === "plan"), "s1's plan window stays up");
    assert.equal(await pressed("s1", "term-threadsbtn"), "false");

    assert.deepEqual(errors, [], "no page errors");
    console.log("canvaspanel_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
