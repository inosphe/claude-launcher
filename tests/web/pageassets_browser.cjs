/* An open dashboard learns that its own scripts are old (claunch-ijzb9).

   HTTP caching was never where a page went stale -- revalidate_middleware
   makes every load revalidate. A tab left open across a daemon restart was:
   pollOnce() saw the new boot_id and re-read everything through boot(), but
   kept drawing it with the scripts it had loaded from the old daemon. After
   claunch-85vet shipped, the old fleet-page.js drew a proposal's inputs empty
   and the person saw "inputs.spec ... is required" in front of the start
   button until they reloaded by chance.

   /api/health now carries `assets`, a digest of the dashboard files the
   daemon serves. Pinned here, in a real browser against the shipped app.js
   and a fixture daemon whose health answer the test changes:
     1. the first answer is the page's own: no card;
     2. a restart that serves the same files is only a restart: no card;
     3. a restart that serves different files puts up one sticky card that
        says a reload is needed, and a second poll does not put up another;
     4. pressing the card reloads the page, and the reloaded page takes the
        new digest as its own: no card. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

let health = { boot_id: "b1", assets: "aaaa" };
let pageLoads = 0;

const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html" };
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/health") {
      return res.end(JSON.stringify({ status: "ok", version: "fixture",
        started_at: "2026-11-15T06:00:00+00:00", ...health }));
    }
    if (url.pathname === "/api/daemon") {
      return res.end(JSON.stringify({ version: "fixture", boot_id: health.boot_id, uptime: 60 }));
    }
    if (url.pathname === "/api/sessions") {
      return res.end(JSON.stringify({ sessions: [], llm_configured: false }));
    }
    res.statusCode = 404;
    return res.end("{}");
  }
  if (url.pathname === "/") pageLoads += 1;
  const file = path.join(root, url.pathname === "/" ? "index.html"
    : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", TYPES[path.extname(file)] || "application/octet-stream");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

(async () => {
  await safeListen(server);
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
    await page.goto(base);
    await page.waitForFunction(() => typeof booted === "boolean" && booted === true,
                               null, { timeout: HARNESS_TIMEOUT });
    const state = () => page.evaluate(() => ({
      own: pageAssets,
      card: notices.has(NOTICE_ASSETS),
      cards: [...document.querySelectorAll("#notices .notice-title")]
        .filter((n) => n.textContent.startsWith("dashboard code changed")).length,
    }));
    const poll = () => page.evaluate(() => pollOnce());

    // 1. The first answer the page reads is the one its scripts came with.
    await poll();
    let s = await state();
    assert.equal(s.own, "aaaa", "the page keeps the digest it loaded under");
    assert.equal(s.card, false, "the page's own digest raises nothing");

    // 2. A restart serving the same files.
    health = { boot_id: "b2", assets: "aaaa" };
    await poll();
    s = await state();
    assert.equal(s.card, false, "a restart with the same files asks for no reload");

    // 3. A restart serving different files: one card, and only one.
    health = { boot_id: "b3", assets: "bbbb" };
    await poll();
    await poll();
    s = await state();
    assert.equal(s.card, true, "different files put up the reload card");
    assert.equal(s.cards, 1, "a later poll does not put up a second card");
    assert.equal(s.own, "aaaa", "the page still knows which files it runs");

    // 4. Pressing it reloads; the reloaded page runs the new files.
    const before = pageLoads;
    // The card's own click handler is what is pinned; the strip it is dealt
    // into is still animating in, so the press is dispatched on the card.
    await Promise.all([
      page.waitForEvent("load", { timeout: HARNESS_TIMEOUT }),
      page.evaluate(() => [...document.querySelectorAll("#notices .notice-title")]
        .find((n) => n.textContent.startsWith("dashboard code changed"))
        .closest(".notice").click()),
    ]);
    await page.waitForFunction(() => typeof booted === "boolean" && booted === true,
                               null, { timeout: HARNESS_TIMEOUT });
    assert.equal(pageLoads, before + 1, "the press reloaded the page");
    await poll();
    s = await state();
    assert.equal(s.own, "bbbb", "the reloaded page takes the new digest as its own");
    assert.equal(s.card, false, "and asks for nothing");
    assert.deepEqual(errors, [], "no page errors");
    console.log("pageassets ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
