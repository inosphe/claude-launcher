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


    // --- the front press, and the rank the windows may not pass (claunch-lseul.2)
    // Two surfaces out-rank the strip on the shipped page, and both were
    // measured before either was changed:
    //   · a run's node pane (.cf2-pane) is z-index 40 and is the top element
    //     at every point it and the strip share;
    //   · a floating pane window (#term-wf .float-win) takes its rank from a
    //     counter that started at 10 and rose once per press, so after
    //     enough presses it crossed the strip's 30 and stayed there. That is
    //     the reader's report (「floating notification 이 항상 floating 세션
    //     패널 뒤로 그려지는데」), and the header press is the way back.
    const paneIn = () => page.evaluate(() => {
      if (document.getElementById("probe-pane")) return;
      const box = document.createElement("div");
      box.id = "probe-pane-box";
      document.getElementById("main").appendChild(box);
      const cf2 = document.createElement("div");
      cf2.className = "cf2 cf2-host-page";
      box.appendChild(cf2);
      const pane = document.createElement("aside");
      pane.className = "cf2-pane";
      pane.id = "probe-pane";
      cf2.appendChild(pane);
    });
    const paneOut = () => page.evaluate(() => {
      const box = document.getElementById("probe-pane-box");
      if (box) box.remove();
    });
    // What is drawn at a point two boxes share, and with which rank.
    // `elementFromPoint` is the measurement the reader's eyes make.
    const zorder = () => page.evaluate(() => {
      const strip = document.getElementById("notices");
      const head = document.getElementById("notice-head");
      const pane = document.getElementById("probe-pane");
      const win = document.getElementById("probe-win");
      const at = (a, b) => {
        if (!a || !b) return null;
        const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect();
        const x0 = Math.max(ar.left, br.left), x1 = Math.min(ar.right, br.right);
        const y0 = Math.max(ar.top, br.top), y1 = Math.min(ar.bottom, br.bottom);
        if (!(x1 - x0 > 2 && y1 - y0 > 2)) return null;
        const n = document.elementFromPoint(Math.round((x0 + x1) / 2), Math.round((y0 + y1) / 2));
        return {
          inStrip: !!(n && n.closest && n.closest("#notices")),
          inHead: !!(n && n.closest && n.closest("#notice-head")),
          inPane: !!(n && n.closest && n.closest("#probe-pane")),
          inWin: !!(n && n.closest && n.closest("#probe-win")),
        };
      };
      const rank = (node) => (node ? getComputedStyle(node).zIndex : null);
      return {
        card: at(strip, pane), head: at(head, pane), winCard: at(strip, win),
        stripZ: rank(strip), headZ: rank(head), paneZ: rank(pane), winZ: rank(win),
        stripFront: strip.classList.contains("in-front"),
        headFront: head.classList.contains("in-front"),
        // the surfaces that must stay above the raised stack, by rank
        fabZ: rank(document.getElementById("fab-dock")),
      };
    });
    const press = async (where) => {
      await page.mouse.move(where.at.left + 60, where.at.top + 8);
      await page.mouse.down();
      await page.mouse.up();
      await settle();
    };

    // (a) the pane covers the strip and the header on the shipped page.
    await paneIn();
    await settle();
    let z = await zorder();
    assert.ok(z.card && z.card.inPane && !z.card.inStrip,
      `before the press the pane is on top of the cards: ${JSON.stringify(z)}`);
    assert.ok(z.head && z.head.inPane,
      `and on top of the header: ${JSON.stringify(z)}`);
    assert.equal(z.stripZ, "30", `the strip's rank is the shipped one: ${JSON.stringify(z)}`);
    assert.equal(z.paneZ, "40", `the pane's rank is the one measured on the page: ${JSON.stringify(z)}`);
    await paneOut();
    await settle();

    // (b) a press with no drag brings the stack in front, and does not move it.
    const still = await head();
    await press(still);
    z = await zorder();
    const raised = await head();
    assert.ok(z.stripFront && z.headFront,
      `the press marks the stack as in front: ${JSON.stringify(z)}`);
    assert.equal(z.stripZ, "41", `the strip out-ranks the pane: ${JSON.stringify(z)}`);
    assert.equal(z.headZ, "42", `the header stays above the strip: ${JSON.stringify(z)}`);
    assert.ok(Math.abs(raised.at.left - still.at.left) <= 2
      && Math.abs(raised.at.top - still.at.top) <= 2,
      `the front press does not move the strip: ${JSON.stringify({ still, raised })}`);
    assert.equal(await page.evaluate(() => localStorage.getItem("claunch.noticeFront")), "1",
      "the raise is kept per browser");

    // (c) with the stack in front, the pane is under it at the shared point.
    await paneIn();
    await settle();
    z = await zorder();
    assert.ok(z.card && z.card.inStrip && !z.card.inPane,
      `after the press a card is the top element where the two share a point: ${JSON.stringify(z)}`);
    assert.ok(z.head && z.head.inHead,
      `and so is the header: ${JSON.stringify(z)}`);
    await paneOut();
    await settle();

    // (d) the floating windows may not pass the strip's rank however often
    //     one is pressed: the counter walks its band and renumbers instead.
    await page.evaluate(() => {
      document.body.classList.add("split-float");
      const wf = document.getElementById("term-wf");
      wf.classList.remove("hidden");
      const win = document.createElement("div");
      win.className = "float-win";
      win.id = "probe-win";
      win.style.cssText = "top:0; right:0; width:360px; height:220px;";
      wf.appendChild(win);
      // the same call a press on a window makes, forty times over
      for (let i = 0; i < 40; i += 1) raiseFloatWin(win);
    });
    await settle();
    z = await zorder();
    assert.ok(Number(z.winZ) < Number(z.stripZ),
      `forty raises leave the window under the strip: ${JSON.stringify(z)}`);
    assert.ok(z.winCard && z.winCard.inStrip && !z.winCard.inWin,
      `a card is the top element where the window and the strip share a point: ${JSON.stringify(z)}`);
    // Renumbering keeps the order the reader left the windows in: a second
    // window pressed once still lands above the forty-times-pressed one.
    const order = await page.evaluate(() => {
      const host = document.getElementById("term-wf");
      const other = document.createElement("div");
      other.className = "float-win";
      other.id = "probe-win2";
      other.style.cssText = "top:0; right:0; width:360px; height:220px;";
      host.appendChild(other);
      raiseFloatWin(other);
      const rank = (id) => Number(getComputedStyle(document.getElementById(id)).zIndex);
      const before = { first: rank("probe-win"), second: rank("probe-win2") };
      for (let i = 0; i < 30; i += 1) raiseFloatWin(document.getElementById("probe-win"));
      const after = { first: rank("probe-win"), second: rank("probe-win2") };
      return { before, after, ceiling: 30 };
    });
    assert.ok(order.before.second > order.before.first,
      `a press puts the newest window in front: ${JSON.stringify(order)}`);
    assert.ok(order.after.first > order.after.second,
      `pressing the other window brings it back in front across a renumber: ${JSON.stringify(order)}`);
    assert.ok(order.after.first < order.ceiling,
      `and the band still ends under the strip: ${JSON.stringify(order)}`);
    await page.evaluate(() => {
      document.body.classList.remove("split-float");
      for (const id of ["probe-win", "probe-win2"]) {
        const n = document.getElementById(id);
        if (n) n.remove();
      }
    });
    await settle();

    // (e) the raise is a place between the pane and the surfaces that must
    //     stay on top of everything: the operator's dock was above the strip
    //     before this change and is above it still.
    z = await zorder();
    assert.ok(z.fabZ !== null && parseInt(z.fabZ, 10) > parseInt(z.stripZ, 10),
      `the operator's dock still ranks above the raised stack: ${JSON.stringify(z)}`);
    const toastsZ = await page.evaluate(() => {
      const t = document.querySelector(".chat-toasts");
      return t ? getComputedStyle(t).zIndex : null;
    });
    assert.ok(toastsZ !== null && parseInt(toastsZ, 10) > parseInt(z.stripZ, 10),
      `the chat toasts still rank above the raised stack: ${toastsZ}`);

    // (f) the next visit: the raise comes back with the page, for the same
    //     reason the drag does — the pane it cleared is opened again.
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: 15000 });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await paneIn();
    await settle();
    z = await zorder();
    assert.ok(z.stripFront && z.headFront,
      `the raise comes back with the page: ${JSON.stringify(z)}`);
    assert.ok(z.card && z.card.inStrip,
      `and the cards come back in front of the pane: ${JSON.stringify(z)}`);

    // (g) a second press puts it back — the reader is not left stuck in front.
    await paneOut();
    await settle();
    await press(await head());
    z = await zorder();
    assert.ok(!z.stripFront && !z.headFront,
      `a second press sends the stack back: ${JSON.stringify(z)}`);
    assert.equal(z.stripZ, "30", `the strip is on its shipped rank again: ${JSON.stringify(z)}`);
    assert.equal(await page.evaluate(() => localStorage.getItem("claunch.noticeFront")), "0",
      "the choice to sit behind is kept too");
    await paneIn();
    await settle();
    z = await zorder();
    assert.ok(z.card && z.card.inPane,
      `and the pane is on top again: ${JSON.stringify(z)}`);
    await paneOut();
    await settle();


    // --- the folded/expanded default (claunch-lseul.3) ---------------------
    // The reader asked for a switch on the header that decides whether a
    // card arrives collapsed or whole (「notification header 에도 foldable
    // 구조를 기본 folded/expanded 중 어떤 상태로 둘지 토글할 수 있도록 버튼을
    // 추가해줘」). Folded stays the default — it is what the corner has always
    // done — and the choice is kept per browser like the drag, the mute
    // switch and the front press.
    const folds = () => page.evaluate(() => {
      const btn = document.getElementById("notice-head-fold");
      return {
        pressed: btn ? btn.getAttribute("aria-pressed") : null,
        glyph: btn ? btn.textContent.trim() : null,
        stored: localStorage.getItem("claunch.noticeFoldDefault"),
        cards: [...document.querySelectorAll("#notices > .notice")].map((n) => ({
          foldable: n.classList.contains("foldable"),
          folded: n.classList.contains("folded"),
          toggle: (n.querySelector(".notice-fold-toggle") || {}).textContent || null,
        })),
      };
    });

    let f = await folds();
    assert.equal(f.pressed, "false", `the button starts on the folded default: ${JSON.stringify(f)}`);
    assert.equal(f.glyph, "▾", `and says so in its glyph: ${JSON.stringify(f)}`);
    assert.equal(f.stored, null, `nothing stored until the reader chooses: ${JSON.stringify(f)}`);
    assert.ok(f.cards.length > 0 && f.cards.every((c) => c.foldable && c.folded),
      `the cards standing start folded: ${JSON.stringify(f)}`);

    // A press on the switch: the cards standing open, and the choice is kept.
    await page.locator("#notice-head-fold").click();
    await settle();
    f = await folds();
    assert.equal(f.pressed, "true", `the press reports the expanded default: ${JSON.stringify(f)}`);
    assert.equal(f.glyph, "▸", `the glyph flips to what the next press does: ${JSON.stringify(f)}`);
    assert.equal(f.stored, "expanded", `the choice is kept per browser: ${JSON.stringify(f)}`);
    assert.ok(f.cards.every((c) => !c.folded && c.toggle === "▾ less"),
      `the cards standing open with the press: ${JSON.stringify(f)}`);

    // A card raised after the choice arrives whole.
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3", "ask-4"].map(ask));
    await settle();
    f = await folds();
    assert.equal(f.cards.length, 4, `the new card is drawn: ${JSON.stringify(f)}`);
    assert.equal(f.cards[0].folded, false,
      `a card arriving now opens expanded: ${JSON.stringify(f)}`);

    // The next visit: the choice comes back, and so does what it decides.
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: 15000 });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    f = await folds();
    assert.equal(f.pressed, "true",
      `the expanded default comes back with the page: ${JSON.stringify(f)}`);
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2"].map(ask));
    await settle();
    f = await folds();
    assert.ok(f.cards.length > 0 && f.cards.every((c) => !c.folded),
      `on the visit cards still open expanded: ${JSON.stringify(f)}`);

    // A second press puts the default back to folded, cards and all.
    await page.locator("#notice-head-fold").click();
    await settle();
    f = await folds();
    assert.equal(f.pressed, "false", `the second press is back to folded: ${JSON.stringify(f)}`);
    assert.equal(f.stored, "folded", `and the choice is kept: ${JSON.stringify(f)}`);
    assert.ok(f.cards.every((c) => c.folded && c.toggle === "▸ more"),
      `the cards standing fold with the press: ${JSON.stringify(f)}`);
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await settle();
    f = await folds();
    assert.equal(f.cards[0].folded, true,
      `a card arriving after the second press opens folded: ${JSON.stringify(f)}`);


    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticehead_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
