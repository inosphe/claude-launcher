/* The dashboard's attention events reach the daemon (claunch-5cijd.11).

   The shipped index.html and app.js against a fixture server that records
   every `POST /api/attention/events`. Measured:
     1. opening a session page (#/s/<name>) posts `session.open`;
     2. opening a panel posts `panel.open` (pane = its kind), and a focus
        inside it posts `panel.focus`;
     3. on the canvas, a press on a tile posts `tile.click`, keyboard focus
        into it posts `tile.focus`, ⤢ posts `tile.maximize` -- and a tile that
        is only on the board posts nothing;
     4. a repeat on the same target inside the debounce window is one row;
     5. nothing is posted while `document.hidden` is true;
     6. a notice card's click posts `notice.click` and its × `notice.dismiss`;
     7. the page sends `ref` and never `refs`.
   ClaunchAttention.flush() sends the batch at once instead of waiting out
   FLUSH_MS; the posts are the page's own (apiFetch through bindAttention). */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html; charset=utf-8" };
const NOW = Math.floor(Date.now() / 1000);
const NAMES = ["w01", "w02", "w03"];
const record = (name, i) => ({
  name, status: "busy", cwd: "/work/repo", command: "claude", created_at: NOW - 3600 + i,
  last_activity: NOW - i, project: "repo",
});

const posted = [];
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj, status = 200) => {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify(obj));
  };
  if (p.startsWith("/api/")) {
    let raw = "";
    req.on("data", (c) => { raw += c; });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : null;
      if (p === "/api/daemon") return json({ version: "fixture", boot_id: "test", uptime: 60 });
      if (p === "/api/sessions") return json({ sessions: NAMES.map(record), llm_configured: false });
      if (p === "/api/attention/events" && req.method === "POST") {
        for (const e of (body && body.events) || []) posted.push(e);
        return json({ added: (body.events || []).length, debounced: 0 });
      }
      return json({}, 404);
    });
    return;
  }
  const file = path.join(root, p === "/" ? "index.html" : p.replace(/^\/static\//, ""));
  try {
    res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
    res.end(fs.readFileSync(file));
  } catch { res.writeHead(404); res.end(); }
});

(async () => {
  await safeListen(server);
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  const errors = [];
  try {
    const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } });
    await ctx.addInitScript(() => { try { localStorage.setItem("claunch_token:/", "fixture-token"); } catch { /* */ } });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => errors.push(String(e)));
    const flush = async () => {
      const before = posted.length;
      await page.evaluate(() => ClaunchAttention.flush());
      await page.waitForTimeout(150);
      return posted.slice(before);
    };
    const kinds = (rows) => rows.map((e) => `${e.kind}|${e.session}|${e.pane}|${e.ref}`);

    await page.goto(`${base}#/s/w01`);
    await page.waitForFunction(() => booted === true
      && typeof currentName !== "undefined" && currentName === "w01", null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.evaluate(() => typeof ClaunchAttention.note), "function");

    // 1. the session page
    let got = await flush();
    assert.ok(kinds(got).includes("session.open|w01|terminal|s:w01"), `session.open: ${JSON.stringify(got)}`);

    // 2. a panel: opened, then focused
    await page.evaluate(() => showPaneChoice("w01", "run"));
    await page.waitForFunction(() => typeof paneFor === "function" && !!paneFor("run"));
    got = await flush();
    assert.ok(kinds(got).includes("panel.open|w01|run|run:w01"), `panel.open: ${JSON.stringify(got)}`);
    await page.evaluate(() => {
      const body = paneFor("run").body;
      const b = document.createElement("button");
      b.id = "attn-probe";
      body.appendChild(b);
      b.focus();
    });
    got = await flush();
    assert.deepEqual(kinds(got), ["panel.focus|w01|run|run:w01"], `panel.focus: ${JSON.stringify(got)}`);

    // 3. the canvas
    await page.evaluate(() => { location.hash = "#/canvas"; });
    await page.waitForFunction(() => globalThis.CanvasPage && CanvasPage.covers && CanvasPage.covers());
    await flush();
    await page.evaluate(() => CanvasPage.openTile("w02", {}));
    await page.waitForSelector('.canvas-tile[data-session="w02"]');
    await page.waitForTimeout(100);
    got = await flush();
    assert.ok(!got.some((e) => e.kind.startsWith("tile.")), `a tile on the board is not a press: ${JSON.stringify(got)}`);
    const tile = '.canvas-tile[data-session="w02"]';
    await page.$eval(tile, (n) => n.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
    // 4. a second press on the same tile inside the window is the same row
    await page.$eval(tile, (n) => n.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
    got = await flush();
    assert.deepEqual(kinds(got).filter((k) => k.startsWith("tile.click")), ["tile.click|w02|canvas|s:w02"],
      `one tile.click: ${JSON.stringify(got)}`);
    await page.$eval(`${tile} .split-frame-max`, (b) => b.focus());
    got = await flush();
    assert.ok(kinds(got).includes("tile.focus|w02|canvas|s:w02"), `tile.focus: ${JSON.stringify(got)}`);
    await page.$eval(`${tile} .split-frame-max`, (b) => b.click());
    got = await flush();
    assert.ok(kinds(got).includes("tile.maximize|w02|canvas|s:w02"), `tile.maximize: ${JSON.stringify(got)}`);

    // 5. a hidden page notes nothing
    await page.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
    });
    await page.$eval(tile, (n) => n.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
    await page.waitForTimeout(2100);           // past the debounce window
    await page.$eval(tile, (n) => n.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
    got = await flush();
    assert.deepEqual(got, [], `hidden: ${JSON.stringify(got)}`);
    await page.evaluate(() => { delete document.hidden; });
    assert.equal(await page.evaluate(() => document.hidden), false);

    // 6. notice cards: a click and a ×
    await page.evaluate(() => {
      notify("probe one", "", { key: "attn-a", session: "w03", sticky: true });
      notify("probe two", "", { key: "attn-b", session: "w03", sticky: true });
    });
    await page.waitForFunction(() => document.querySelectorAll("#notices .notice").length >= 2);
    got = await flush();
    assert.ok(!got.some((e) => e.kind.startsWith("notice.")), `a shown card is not a click: ${JSON.stringify(got)}`);
    await page.evaluate(() => {
      const cards = [...document.querySelectorAll("#notices .notice")];
      const a = cards.find((c) => c.textContent.includes("probe one"));
      const b = cards.find((c) => c.textContent.includes("probe two"));
      b.querySelector(".notice-close").click();
      a.click();
    });
    got = await flush();
    const notes = kinds(got).filter((k) => k.startsWith("notice."));
    assert.deepEqual(notes.sort(), ["notice.click|w03|page|attn-a", "notice.dismiss|w03|page|attn-b"],
      `notice events: ${JSON.stringify(got)}`);

    // 7. ref only
    assert.ok(posted.length > 0 && posted.every((e) => !("refs" in e) && "ref" in e && typeof e.at === "number"),
      `the page sends ref and never refs: ${JSON.stringify(posted)}`);
    assert.deepEqual(errors, []);
    console.log(`attention: ok (${posted.length} events)`);
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
