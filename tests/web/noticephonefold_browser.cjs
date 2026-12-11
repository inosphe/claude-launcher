/* A phone draws no corner cards at all (claunch-u7mcb B; user th-45d639:
   「모바일에서는 floating notification 없이 notification panel로 통합하자」).

   This file used to pin the phone's two-row fold (claunch-8czp7.4): a card's
   title on one line, its answers and the fold toggle on the next, the body
   behind the toggle. That card does not exist any more — at 820px and below
   #notices and #notice-head are hidden and #mobile-notice-row stands in
   their place — so the checks are about the replacement, which is what a
   phone's notification surface is now. The two-row fold itself still applies
   to a card that IS drawn: at 821px and up, which noticestack_browser and
   noticefold_browser measure. The step is MOBILE_MQ's 820px, where the
   phone top bar takes over (claunch-u7mcb.4; it was 600px, and a 601-820px
   screen drew the phone bar with the desktop's cards).

   Pinned here, in a real browser against the shipped stylesheet and app.js,
   at 390×844:
   1. the corner strip and its header are not drawn, and the notice line is;
   2. the line counts what is waiting and opens the panel on a press;
   3. the line's × puts it away, and the choice survives a reload;
   4. a request arriving after the reader hid it brings the line back;
   5. at 821px the strip is back and the line is gone. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

// The restart request is served only once the page stands: the first answer
// of the kind lists nothing, so the record is a new arrival and gets a card.
let restartOn = false;
const REASON = [
  "apply the new build of the daemon so that the fix for the notice strip",
  "reaches every browser attached to this machine; the PTY host keeps running",
  "its older code unless the restart replaces it, and the sessions that are",
  "attached now will be relaunched once the successor is up and listening.",
].join("\n");
const restartRecord = () => ({
  id: "r1", session: "s7149", reason: REASON, status: "pending",
  deadline: new Date(Date.now() + 10 * 60 * 1000).toISOString(),
  extensions: 0, requested_at: new Date(Date.now() - 30 * 1000).toISOString(),
});

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions: [], llm_configured: false };
    else if (url.pathname === "/api/daemon/restart-request") {
      data = restartOn ? { request: restartRecord() } : { request: null };
    } else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    res.end(JSON.stringify(data));
    return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

const press = (label) => ({ label, path: `/api/cflow2/answer/${label}`, body: { option: label } });
const MANY = ["end", "auto-release", "hold", "new-task", "self-improve", "continue", "split"];
const MANY_ASK = {
  id: "ask-phone-1", session: "s7153",
  label: "settle/closure-choice/ask-pose-with-a-label-longer-than-a-phone-card",
  node: "settle/closure-choice/ask-pose-with-a-label-longer-than-a-phone-card", workflow: "improv-worker-v2",
  prompt_md: ["## 문제", "", "회차 정리가 끝났다. " + "근거 문장. ".repeat(30)].join("\n"),
  presses: MANY.map(press),
};
const SHORT_ASK = {
  id: "ask-phone-2", session: "s7153", label: "next step",
  node: "next step", workflow: "improv-worker-v2",
  presses: ["end", "hold"].map(press),
};

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    let page;
    const load = async (width, height) => {
      if (page) await page.context().close();
      restartOn = false;
      const ctx = await browser.newContext({ viewport: { width, height }, hasTouch: width <= 600 });
      page = await ctx.newPage();
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(`http://127.0.0.1:${server.address().port}/#/`);
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      await page.evaluate(() => { window.runGateFeed = () => {}; });
    };
    const settle = () => page.evaluate(() => new Promise((done) => {
      let n = 4; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    const line = () => page.evaluate(() => {
      const row = document.getElementById("mobile-notice-row");
      const shown = (el) => !!el && getComputedStyle(el).display !== "none"
        && el.getClientRects().length > 0;
      return {
        strip: getComputedStyle(document.getElementById("notices")).display,
        head: getComputedStyle(document.getElementById("notice-head")).display,
        row: shown(row),
        count: row.querySelector(".mobile-notice-count")?.textContent || null,
        label: row.querySelector(".mobile-notice-label")?.textContent || null,
        hide: !!row.querySelector(".mobile-notice-hide"),
      };
    });

    // 1. the strip and its header are not drawn; the line is.
    await load(390, 844);
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate(() => refreshRestartGate());
    restartOn = true;
    await page.evaluate(() => refreshRestartGate());
    await settle();
    let m = await line();
    assert.equal(m.strip, "none", `a phone draws no strip (${JSON.stringify(m)})`);
    assert.equal(m.head, "none", `nor its header (${JSON.stringify(m)})`);
    assert.equal(m.row, true, `the notice line is up (${JSON.stringify(m)})`);
    assert.ok(/1/.test(m.count), `and counts the restart request (${JSON.stringify(m)})`);
    assert.ok(/waiting on you/.test(m.label), `and says what it is (${JSON.stringify(m)})`);
    assert.equal(m.hide, true, "the line can be put away");

    // 2. the line opens the panel, which lands on In-order.
    await page.evaluate(() => document.querySelector(".mobile-notice-open").click());
    await settle();
    const opened = await page.evaluate(() => ({
      open: !document.getElementById("notice-panel").classList.contains("hidden"),
      tab: [...document.querySelectorAll("#notice-panel-body .notice-tab.active")]
        .map((t) => t.textContent)[0] || null,
    }));
    assert.equal(opened.open, true, `the line opens the panel (${JSON.stringify(opened)})`);
    assert.equal(opened.tab, "In-order", `and lands on In-order (${JSON.stringify(opened)})`);

    // 3 + 4. the × puts the line away, the choice survives a reload, and a
    // request that arrives after that brings the line back.
    await page.evaluate(() => document.querySelector(".mobile-notice-hide").click());
    await settle();
    m = await line();
    assert.equal(m.row, false, `× puts the line away (${JSON.stringify(m)})`);
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate(() => refreshRestartGate());
    restartOn = true;
    await page.evaluate(() => refreshRestartGate());
    await settle();
    m = await line();
    assert.equal(m.row, false, `the reader's hide survives a reload (${JSON.stringify(m)})`);
    // A notice it has not seen brings the line back. A plain notice is used
    // here rather than the restart request: that gate keeps ONE id for its
    // card, so the same request coming back is not a new one — a notice is.
    await page.evaluate(() => notify("a new thing happened", "sub", { key: "fresh-1" }));
    await settle();
    m = await line();
    assert.equal(m.row, true, `a new notice brings the line back (${JSON.stringify(m)})`);
    assert.ok(/waiting on you|notice/.test(m.label), `and the line says what (${JSON.stringify(m)})`);
    // The arrival is seen the moment the line is back up: the next paint has
    // nothing new to show, so the reader's hide takes over again. Without the
    // write this stayed up for good and the reader could not put it away
    // (s7528-b, th-c1306e).
    await page.evaluate(() => refreshRestartGate());
    await settle();
    m = await line();
    assert.equal(m.row, false,
      `and it goes away again once that arrival has been on screen (${JSON.stringify(m)})`);

    // 5. at 821px the strip is back and the line is gone.
    await load(821, 844);
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate(() => refreshRestartGate());
    restartOn = true;
    await page.evaluate(() => refreshRestartGate());
    await settle();
    m = await line();
    assert.notEqual(m.strip, "none", `821px draws the strip (${JSON.stringify(m)})`);
    assert.equal(m.row, false, `and not the phone's line (${JSON.stringify(m)})`);

    assert.deepEqual(errors, [], "no page errors");
    console.log("noticephonefold_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
