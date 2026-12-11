/* Entering the page puts up no card for what was already there
   (claunch-0a5nk.1.1). It replaces the hold of claunch-zrf3n, which kept
   the cards off the loading page and put them all up once the first frame
   stood: the reader's report was that burst, a phone screen covered by
   four cards at once.

   Pinned here, in a real browser against the shipped app.js:
   1. a request the kind's first answer lists, while the page is loading,
      puts up no card then or after the first frame; it is in the history,
      in the panel's Waiting on you with Show card, and in the bell's count;
   2. a request that arrives after that answer puts up its card;
   3. a notice raised while the page is loading goes to the history only;
      one raised after the first frame puts up its card;
   4. a kind whose first answer comes after the first frame is kept quiet
      the same way: first answer, not loading window;
   5. Show card on a quiet request puts its card up.

   The fixture holds /api/daemon, which is the answer boot() waits on: while
   it is held the page is in its loading window. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

let daemonHeld = true;
const daemonWaiters = [];
function holdDaemon() {
  daemonHeld = true;
  daemonWaiters.length = 0;
}
function releaseDaemon() {
  daemonHeld = false;
  while (daemonWaiters.length) daemonWaiters.pop()();
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    const answer = () => {
      res.setHeader("Content-Type", "application/json");
      if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
      let data = {};
      if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
      else if (url.pathname === "/api/sessions") data = { sessions: [], llm_configured: false };
      else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
      res.end(JSON.stringify(data));
    };
    if (url.pathname === "/api/daemon" && daemonHeld) { daemonWaiters.push(answer); return; }
    return answer();
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

const press = (label) => ({ label, path: `/api/cflow2/answer/${label}`, body: { option: label } });
const ANSWERS = ["end", "hold", "new-task"];
// `closure-choice` is the fixture's step: a round-end plan gate that still
// raises a card. The two closing questions (end-decision, release-decision)
// went quiet on 2026-11-12 and no longer draw one.
const ask = (id) => ({
  id, session: "s6261", label: "settle/closure-choice/ask-pose",
  node: "settle/closure-choice/ask-pose", workflow: "improv-worker-v2",
  prompt: `문제: ${id} — 이 세션을 끝낼지 정한다.`,
  presses: ANSWERS.map(press),
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    let page;
    const load = async () => {
      holdDaemon();
      if (page) await page.context().close();
      const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      page = await ctx.newPage();
      page.on("pageerror", e => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      // The script is evaluated even though boot() is waiting on the held
      // answer, so the strip and the gate feeds it is about are all there.
      await page.waitForFunction(() => typeof applyRunGate === "function" && !!document.getElementById("notices"));
      await page.evaluate(() => { window.runGateFeed = () => {}; });
    };
    const settle = () => page.evaluate(() => new Promise(done => {
      let n = 3; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    const strip = () => page.evaluate(() => ({
      cards: [...document.querySelectorAll("#notices .run-gate")].map(n => n.textContent.trim().slice(0, 40)),
      booted: typeof booted === "boolean" ? booted : null,
      held: typeof noticeCardsHeld === "boolean" ? noticeCardsHeld : null,
    }));
    const release = async () => {
      releaseDaemon();
      // `booted` is a top-level `let`, so it is reachable by name but not on
      // window; the wait reads the binding the page itself checks.
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      await settle();
    };

    const bell = () => page.evaluate(() => {
      const b = document.querySelector(".notice-bell-count");
      return b ? b.textContent : null;
    });
    const known = (id) => page.evaluate((rid) => !!notices.get(RUN_GATE_PREFIX + rid), id);

    // 1. listed by the first answer while loading: no card, then or later.
    await load();
    let s = await strip();
    assert.equal(s.booted, false, "the fixture keeps the page in its boot window");
    await page.evaluate(rec => applyRunGate([rec], []), ask("ask-load-1"));
    await settle();
    s = await strip();
    assert.deepEqual(s.cards, [], `no card on the loading page (${JSON.stringify(s.cards)})`);
    await release();
    s = await strip();
    assert.deepEqual(s.cards, [], `no card after the first frame either (${JSON.stringify(s.cards)})`);
    assert.equal(await known("ask-load-1"), false, "no card was built for it");
    const kept = await page.evaluate(id => ({
      history: noticeHistory.some(e => e.gate && e.gate.rid === id && e.status === "pending"),
      pending: (gatePending.ask || []).some(r => String(r.id) === id),
      hidden: gateIsHidden("ask", id),
    }), "ask-load-1");
    assert.deepEqual(kept, { history: true, pending: true, hidden: false },
      "the request is in the history and waiting, and it is not Hide");
    assert.equal(await bell(), "1", "the bell counts it");

    // 2. arrives after the first answer: its card goes up.
    await page.evaluate(recs => applyRunGate(recs, []), [ask("ask-load-1"), ask("ask-load-2")]);
    await settle();
    s = await strip();
    assert.equal(s.cards.length, 1, `one card, for the new request (${JSON.stringify(s.cards)})`);
    assert.equal(await known("ask-load-2"), true, "the new request has its card");
    assert.equal(await known("ask-load-1"), false, "the one from before stays quiet");
    assert.equal(await bell(), "2", "the bell counts both");

    // 5. Show card in the panel puts the quiet one up. The panel opens on
    // In-order (claunch-u7mcb B); the Show card row is the Waiting list's.
    await page.evaluate(() => noticePanelToggle());
    await page.evaluate(() => noticePanelTabSet("waiting"));
    await settle();
    const shown = await page.evaluate(() => {
      const row = [...document.querySelectorAll("#notice-panel .notice-row.pending")]
        .find(r => r.textContent.includes("ask-load-1"));
      const btn = row && [...row.querySelectorAll("button")].find(b => b.textContent.trim() === "Show card");
      if (btn) btn.click();
      return !!btn;
    });
    assert.equal(shown, true, "the quiet request's row carries Show card");
    await page.evaluate(() => noticePanelToggle());
    await settle();
    assert.equal(await known("ask-load-1"), true, "Show card put its card up");

    // 3. a notice: during loading to the history only, after it a card.
    await load();
    await page.evaluate(() => notify("while loading", "raised before the first frame", { key: "n-load" }));
    await release();
    const n1 = await page.evaluate(() => ({
      card: !!document.querySelector("#notices .notice") && [...document.querySelectorAll("#notices .notice")]
        .some(n => n.textContent.includes("while loading")),
      history: noticeHistory.some(e => e.title === "while loading"),
    }));
    assert.deepEqual(n1, { card: false, history: true }, "a loading-window notice is history only");
    await page.evaluate(() => notify("after loading", "raised once the page stands", { key: "n-after", sticky: true }));
    await settle();
    const n2 = await page.evaluate(() => [...document.querySelectorAll("#notices .notice")]
      .some(n => n.textContent.includes("after loading")));
    assert.equal(n2, true, "a notice after the first frame puts up its card");

    // 4. first answer after the first frame: kept quiet just the same.
    await page.evaluate(rec => applyRunGate([rec], []), ask("ask-late-1"));
    await settle();
    assert.equal(await known("ask-late-1"), false, "a first answer after loading is quiet too");
    await page.evaluate(recs => applyRunGate(recs, []), [ask("ask-late-1"), ask("ask-late-2")]);
    await settle();
    assert.equal(await known("ask-late-2"), true, "and what comes after it has its card");

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticeload_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
