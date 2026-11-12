/* The notification strip's anchor header (claunch-lseul).

   The corner strip had no handle and no state: a card was dealt with one at
   a time, and the reader could not move the strip or stop it. The header
   this harness pins is the strip's grip plus two pieces of state the reader
   asked for:

   - it stands just above the newest card and moves the whole stack when
     dragged, like a floating window moves by its head; the position is
     written to localStorage once, at release, and read back on the next
     visit;
   - the mute switch suppresses the cards raised after it is pressed (the
     cards already standing stay, so nothing vanishes mid-read), and unmuting
     brings the suppressed ones back;
   - the count badge says how many cards the strip is holding.

   The cards themselves are dealt by hand through applyRunGate, exactly as
   noticestack_browser does, so the harness measures the header and not the
   poll. */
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
const ask = (id) => ({
  id, session: "s" + id.replace(/\D/g, ""), label: "settle/closure-choice/ask-pose",
  node: "settle/closure-choice/ask-pose", workflow: "improv-worker-v2",
  prompt: `문제: ${id} — 이 세션을 어떻게 할지 고른다.`,
  presses: ["end", "hold", "new-task"].map(press),
});

(async () => {
  await safeListen(server);
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 },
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

    const head = () => page.evaluate(() => {
      const h = document.getElementById("notice-head");
      const strip = document.getElementById("notices");
      const count = document.getElementById("notice-head-count");
      const mute = document.getElementById("notice-head-mute");
      const box = h.getBoundingClientRect();
      const sbox = strip.getBoundingClientRect();
      return {
        hidden: h.classList.contains("hidden") || getComputedStyle(h).display === "none",
        muted: h.classList.contains("muted"),
        pressed: mute.getAttribute("aria-pressed"),
        count: count.textContent,
        at: { top: Math.round(box.top), left: Math.round(box.left),
              bottom: Math.round(box.bottom), right: Math.round(box.right) },
        strip: { top: Math.round(sbox.top), left: Math.round(sbox.left),
                 right: Math.round(sbox.right), bottom: Math.round(sbox.bottom) },
        cards: document.querySelectorAll("#notices > .notice").length,
        waiting: document.getElementById("notice-muted")
          ? document.getElementById("notice-muted").children.length : 0,
      };
    });

    // Nothing to count and nothing muted: no header.
    await page.evaluate(() => applyRunGate([], []));
    await settle();
    let h = await head();
    assert.equal(h.hidden, true, `the header is down with an empty strip: ${JSON.stringify(h)}`);

    // Three waiting requests: the header comes up, sits just above the
    // strip, and counts them.
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await settle();
    h = await head();
    assert.equal(h.hidden, false, `the header is up with cards: ${JSON.stringify(h)}`);
    assert.equal(h.count, "3", `the badge counts the cards: ${JSON.stringify(h)}`);
    assert.equal(h.pressed, "false", "mute starts off");
    assert.ok(h.at.bottom <= h.strip.top + 1,
      `the header stands above the strip: ${JSON.stringify(h)}`);
    assert.ok(Math.abs(h.at.right - h.strip.right) <= 1,
      `the header is aligned with the strip's right edge: ${JSON.stringify(h)}`);

    // Mute: the cards already standing stay; a card raised after the press
    // waits outside the strip. The header stays, so mute can be undone from
    // this corner even when the strip empties.
    await page.locator("#notice-head-mute").click();
    await settle();
    h = await head();
    assert.equal(h.pressed, "true", `the switch reports the muted state: ${JSON.stringify(h)}`);
    assert.equal(h.muted, true, "the header takes the muted class");
    assert.equal(h.cards, 3, `muting keeps the standing cards: ${JSON.stringify(h)}`);
    const stored = await page.evaluate(() => localStorage.getItem("claunch.noticeMute"));
    assert.equal(stored, "1", "the muted choice is kept per browser");
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3", "ask-4"].map(ask));
    await settle();
    h = await head();
    assert.equal(h.cards, 3, `a muted card does not enter the strip: ${JSON.stringify(h)}`);
    assert.equal(h.waiting, 1, `it waits where unmute can bring it back: ${JSON.stringify(h)}`);
    assert.equal(h.count, "3", `the badge counts what is shown: ${JSON.stringify(h)}`);

    // Unmute: the waiting card comes back, in its own place.
    await page.locator("#notice-head-mute").click();
    await settle();
    h = await head();
    assert.equal(h.pressed, "false", "the switch is back off");
    assert.equal(h.cards, 4, `unmuting brings the card back: ${JSON.stringify(h)}`);
    assert.equal(h.waiting, 0, "the waiting box is empty again");
    assert.equal(h.count, "4", `the badge follows it: ${JSON.stringify(h)}`);
    const ages = await page.evaluate(() => [...document.querySelectorAll("#notices > .notice")]
      .map((n) => n.querySelectorAll(".notice-when").length));
    assert.deepEqual(ages, [1, 1, 1, 1], `re-placing a card does not age it twice: ${JSON.stringify(ages)}`);

    // Drag the header: the whole strip moves with it, and the position is
    // written once at release.
    const before = await head();
    await page.mouse.move(before.at.left + 60, before.at.top + 8);
    await page.mouse.down();
    await page.mouse.move(before.at.left + 60 - 140, before.at.top + 8 + 60, { steps: 8 });
    await page.mouse.up();
    await settle();
    const after = await head();
    assert.ok(Math.abs((after.at.left - before.at.left) + 140) <= 2,
      `the header followed the hand: ${JSON.stringify({ before, after })}`);
    assert.ok(Math.abs((after.strip.left - before.strip.left) + 140) <= 2,
      `the strip moved with its header: ${JSON.stringify({ before, after })}`);
    assert.ok(Math.abs((after.strip.top - before.strip.top) - 60) <= 2,
      `and down the same distance: ${JSON.stringify({ before, after })}`);
    const drag = await page.evaluate(() => JSON.parse(localStorage.getItem("claunch.noticeDrag") || "null"));
    assert.ok(drag && Math.abs(drag.x + 140) <= 2 && Math.abs(drag.y - 60) <= 2,
      `the drag offset is written at release: ${JSON.stringify(drag)}`);

    // A card put away takes the count down with it. A strip holding more
    // than one card collapses each of them to two rows and puts the
    // secondary presses away (master's fold-two-row rule), so the card is
    // opened first — the same two presses a reader makes, in that order.
    const firstCard = page.locator("#notices > .notice").first();
    const foldToggle = firstCard.locator(".notice-fold-toggle");
    if (await foldToggle.count()) await foldToggle.click();
    await settle();
    await firstCard.locator(".gate-hide").click();
    await settle();
    h = await head();
    assert.equal(h.count, "3", `the badge follows a dismiss: ${JSON.stringify(h)}`);

    // --- the next visit: the drag comes back with the page ----------------
    // Writing the offset down is only worth doing if a reload reads it back.
    // Without this case the `noticeDragLoad()` call could be replaced by a
    // constant and every assertion above still passed (s6535-rev's review
    // measured exactly that), so the restore is asserted against the corner
    // measured before the drag, not against the stored value it wrote.
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: 15000 });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await settle();
    let visit = await head();
    assert.equal(visit.hidden, false, `the header is back with the page: ${JSON.stringify(visit)}`);
    assert.ok(Math.abs((visit.at.left - before.at.left) + 140) <= 2,
      `the saved drag is restored on the next visit: ${JSON.stringify({ before, visit })}`);
    assert.ok(Math.abs((visit.at.top - before.at.top) - 60) <= 2,
      `and down the same distance: ${JSON.stringify({ before, visit })}`);
    assert.ok(Math.abs((visit.strip.left - before.strip.left) + 140) <= 2,
      `the strip comes back where the header left it: ${JSON.stringify({ before, visit })}`);

    // --- the next visit: mute comes back too ------------------------------
    await page.locator("#notice-head-mute").click();
    await settle();
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: 15000 });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await settle();
    visit = await head();
    assert.equal(visit.pressed, "true",
      `the mute choice comes back with the page: ${JSON.stringify(visit)}`);
    assert.equal(visit.muted, true, "the header takes the muted class after a reload");
    assert.equal(visit.cards, 0,
      `a card raised on a muted visit stays out of the strip: ${JSON.stringify(visit)}`);
    assert.equal(visit.waiting, 3,
      `it waits where unmute can bring it back: ${JSON.stringify(visit)}`);
    assert.equal(visit.count, "0", "the badge counts the empty strip");
    assert.equal(visit.hidden, false,
      "the header stays so mute can be undone from this corner");
    await page.locator("#notice-head-mute").click();
    await settle();
    visit = await head();
    assert.equal(visit.cards, 3,
      `unmuting on the visit brings the cards back: ${JSON.stringify(visit)}`);
    assert.equal(visit.waiting, 0, "the waiting box is empty again");

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticehead_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
