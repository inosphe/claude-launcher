/* The phone's notification strip is one card high (claunch-0a5nk.1.1).
   The reader's screenshot was a 390px screen covered from top to bottom by
   four waiting-request cards. At 600px and below:

   - the newest card is drawn whole, and a long body is folded to a short
     preview (a lower fold height than the desktop's), so the card leaves
     most of the screen to the page;
   - the next two cards show as edges under it, the rest are not drawn, and
     the edges take no taps;
   - putting the top card away brings the next one up whole;
   - at 820px the strip is as before: every card drawn whole. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions: [], llm_configured: false };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

const press = (label) => ({ label, path: `/api/cflow2/answer/${label}`, body: { option: label } });
const LONG = Array.from({ length: 14 }, (_, i) => `- 선택지 ${i + 1}: 세션을 어떻게 할지 정하는 긴 설명 줄이다.`).join("\n");
// `closure-choice` is the fixture's step: a round-end plan gate that still
// raises a card. The two closing questions (end-decision, release-decision)
// went quiet on 2026-11-12 and no longer draw one.
const ask = (id) => ({
  id, session: "s" + id.replace(/\D/g, ""), label: "settle/closure-choice/ask-pose",
  node: "settle/closure-choice/ask-pose", workflow: "improv-worker-v2",
  prompt: `문제: ${id} — 이 세션을 어떻게 할지 고른다.\n\n${LONG}`,
  presses: ["end", "hold", "new-task"].map(press),
});

(async () => {
  await safeListen(server);
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
      // No slide while cards reorder (noticeFlipMove): positions are read at once.
      reducedMotion: "reduce" });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
    await page.goto(`http://127.0.0.1:${server.address().port}/#/`);
    await page.waitForFunction(() => booted === true, null, { timeout: 15000 });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    const settle = () => page.evaluate(() => new Promise((done) => {
      let n = 4; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    // The kind's first answer had nothing in it: these requests arrive after.
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3", "ask-4"].map(ask));
    await settle();

    const strip = () => page.evaluate(() => [...document.querySelectorAll("#notices > .notice")].map((n) => {
      const r = n.getBoundingClientRect(); const cs = getComputedStyle(n);
      return { id: (n.textContent.match(/ask-\d/) || [""])[0], h: Math.round(r.height), top: Math.round(r.top),
               w: Math.round(r.width), shown: cs.display !== "none", taps: cs.pointerEvents };
    }));
    let s = await strip();
    assert.equal(s.length, 4, `four cards in the strip: ${JSON.stringify(s)}`);
    const [top, e1, e2, e3] = s;
    assert.equal(top.id, "ask-4", "the newest card is on top");
    assert.ok(top.h > 60 && top.h <= 844 / 2, `the top card is whole and at most half the screen: ${JSON.stringify(top)}`);
    for (const e of [e1, e2]) {
      assert.ok(e.shown && e.h > 0 && e.h <= 10, `an edge under the top card: ${JSON.stringify(e)}`);
      assert.equal(e.taps, "none", "an edge takes no taps");
    }
    assert.ok(e1.w < top.w && e2.w < e1.w, `the edges narrow down the stack: ${JSON.stringify(s)}`);
    assert.ok(e1.top >= top.top + top.h - 2, `the first edge sits under the top card: ${JSON.stringify(s)}`);
    assert.equal(e3.shown, false, "a fourth card is not drawn");
    const folded = await page.evaluate(() => {
      const n = document.querySelector("#notices > .notice");
      return { folded: n.classList.contains("folded"), toggle: !!n.querySelector(".notice-fold-toggle") };
    });
    assert.deepEqual(folded, { folded: true, toggle: true }, "the long top card is folded, with more/less");

    // Put the top card away: the next one comes up whole.
    await page.locator("#notices > .notice").first().locator(".gate-hide").click();   // Hide puts it away
    await settle();
    s = await strip();
    assert.equal(s[0].id, "ask-3", "the next card is on top");
    assert.ok(s[0].h > 60, `and drawn whole: ${JSON.stringify(s[0])}`);
    assert.ok(s[1].h <= 10, "the one after it is an edge");

    // 820px: the strip as before, every card whole.
    await page.setViewportSize({ width: 820, height: 1000 });
    await settle();
    s = await strip();
    for (const c of s) assert.ok(c.shown && c.h > 60, `820px draws every card whole: ${JSON.stringify(c)}`);

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticestack_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
