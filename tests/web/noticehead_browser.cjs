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
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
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
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 },
      reducedMotion: "reduce" });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
    await page.goto(`http://127.0.0.1:${server.address().port}/#/`);
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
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

    // Collapse to one button (claunch-j1fht): the strip is undrawn, the header
    // shrinks to the button and the badge, the cards are kept, a new card
    // raises the count and does not reopen the strip, and the choice is kept.
    const wide = (await head()).at;
    await page.locator("#notice-head-collapse").click();
    await settle();
    const fold = () => page.evaluate(() => {
      const h = document.getElementById("notice-head");
      const strip = document.getElementById("notices");
      const shown = (id) => getComputedStyle(document.getElementById(id)).display !== "none";
      return {
        hidden: h.classList.contains("hidden") || getComputedStyle(h).display === "none",
        stripDrawn: getComputedStyle(strip).display !== "none",
        cards: strip.querySelectorAll(":scope > .notice").length,
        count: document.getElementById("notice-head-count").textContent,
        width: Math.round(h.getBoundingClientRect().width),
        title: shown("notice-head-title"), mute: shown("notice-head-mute"),
        pressed: document.getElementById("notice-head-collapse").getAttribute("aria-pressed"),
        stored: localStorage.getItem("claunch.noticeCollapse"),
      };
    });
    let c = await fold();
    assert.equal(c.hidden, false, `the collapsed header stays up: ${JSON.stringify(c)}`);
    assert.equal(c.stripDrawn, false, `collapsing undraws the strip: ${JSON.stringify(c)}`);
    assert.equal(c.cards, 4, `collapsing keeps the cards: ${JSON.stringify(c)}`);
    assert.equal(c.count, "4", `the button still counts them: ${JSON.stringify(c)}`);
    assert.ok(c.width < (wide.right - wide.left) / 2, `the header is one small cell: ${JSON.stringify(c)}`);
    assert.equal(c.title || c.mute, false, `the other controls are gone: ${JSON.stringify(c)}`);
    assert.equal(c.pressed, "true");
    assert.equal(c.stored, "1", "the collapsed choice is kept per browser");
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3", "ask-4", "ask-5"].map(ask));
    await settle();
    c = await fold();
    assert.equal(c.stripDrawn, false, `a new card does not reopen the strip: ${JSON.stringify(c)}`);
    assert.equal(c.count, "5", `the count goes up: ${JSON.stringify(c)}`);
    await page.locator("#notice-head-collapse").click();
    await settle();
    c = await fold();
    assert.equal(c.stripDrawn, true, `expanding draws the strip again: ${JSON.stringify(c)}`);
    assert.equal(c.cards, 5, `all cards are there: ${JSON.stringify(c)}`);
    assert.equal(c.count, "5");
    assert.equal(c.stored, "0");
    // A PHONE has neither the header nor the strip any more (claunch-u7mcb B):
    // its notification surface is the panel, and #mobile-notice-row stands in
    // for the cards. What used to be checked here — that a collapsed header at
    // 390px is still one cell and stays on screen after a drag — describes a
    // surface the phone no longer draws. The check that replaces it: at 820px
    // (MOBILE_MQ, claunch-u7mcb.4) and below the header is gone and the notice line is up.
    await page.setViewportSize({ width: 390, height: 800 });
    await settle();
    const phone = await page.evaluate(() => ({
      head: getComputedStyle(document.getElementById("notice-head")).display,
      strip: getComputedStyle(document.getElementById("notices")).display,
      row: getComputedStyle(document.getElementById("mobile-notice-row")).display,
      rowText: document.getElementById("mobile-notice-row").textContent,
    }));
    assert.equal(phone.head, "none", `a phone draws no corner header: ${JSON.stringify(phone)}`);
    assert.equal(phone.strip, "none", `nor a corner strip: ${JSON.stringify(phone)}`);
    assert.notEqual(phone.row, "none", `the notice line stands in their place: ${JSON.stringify(phone)}`);
    assert.ok(/5/.test(phone.rowText), `and counts what is waiting: ${JSON.stringify(phone)}`);
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3", "ask-4"].map(ask));
    await settle();
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3", "ask-4"].map(ask));
    await settle();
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
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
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
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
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


    // --- the stack stands above every floating surface (claunch-lseul.4)
    // The reader first reported the session float window painting over the
    // cards, and then that the run and thread panes do the same
    // (「notification+헤더는 항상 최상단에 배치하도록 하는게 깔끔하겠어」).
    // So the strip and its header now carry a rank above every floating
    // surface instead of a press that lifts them. The ranks they clear, read
    // off style.css: the float windows (10~26), the run/thread pane
    // `.cf2-pane` (40), the glossary composer (45), `#fab-dock` (50), the
    // chat toasts and the create overlay (60). The full-screen modals stay at
    // 1000, above the cards — a modal is a state the reader opened on
    // purpose. Every number below is measured, not assumed: the pane and the
    // window are built here, and `elementFromPoint` is the measurement a
    // reader's eyes make.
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
    const zorder = () => page.evaluate(() => {
      const strip = document.getElementById("notices");
      const head = document.getElementById("notice-head");
      const pane = document.getElementById("probe-pane");
      const win = document.getElementById("probe-win");
      const modal = document.getElementById("probe-modal")
        || document.getElementById("modal-overlay");
      const at = (a, b) => {
        if (!a || !b) return null;
        const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect();
        const x0 = Math.max(ar.left, br.left), x1 = Math.min(ar.right, br.right);
        const y0 = Math.max(ar.top, br.top), y1 = Math.min(ar.bottom, br.bottom);
        if (!(x1 - x0 > 2 && y1 - y0 > 2)) return null;
        const n = document.elementFromPoint(Math.round((x0 + x1) / 2), Math.round((y0 + y1) / 2));
        const inside = (sel) => !!(n && n.closest && n.closest(sel));
        return {
          inStrip: inside("#notices"), inHead: inside("#notice-head"),
          inPane: inside("#probe-pane"), inWin: inside("#probe-win"),
          inModal: inside("#probe-modal") || inside("#modal-overlay"),
          // what the press actually reached, so a failed assertion says where
          // it landed instead of only what it did not land on.
          hit: n ? `${n.tagName}#${n.id || ""}.${typeof n.className === "string" ? n.className : ""}` : null,
        };
      };
      const rank = (node) => (node ? getComputedStyle(node).zIndex : null);
      const toasts = document.querySelector(".chat-toasts");
      return {
        card: at(strip, pane), head: at(head, pane), winCard: at(strip, win),
        modalCard: at(strip, modal),
        stripZ: rank(strip), headZ: rank(head), paneZ: rank(pane), winZ: rank(win),
        modalZ: rank(modal),
        fabZ: rank(document.getElementById("fab-dock")),
        toastsZ: toasts ? getComputedStyle(toasts).zIndex : null,
      };
    });

    // (a) with a run pane standing and a float window raised, the strip and
    //     the header are the top element where they share a point — with no
    //     press, because there is no press to make any more.
    await paneIn();
    await page.evaluate(() => {
      document.body.classList.add("split-float");
      const wf = document.getElementById("term-wf");
      wf.classList.remove("hidden");
      const win = document.createElement("div");
      win.className = "float-win";
      win.id = "probe-win";
      win.style.cssText = "top:0; right:0; width:360px; height:220px;";
      wf.appendChild(win);
      // forty presses: the counter that used to run unbounded
      for (let i = 0; i < 40; i += 1) raiseFloatWin(win);
    });
    await settle();
    let z = await zorder();
    assert.ok(z.card && z.card.inStrip && !z.card.inPane,
      `a card is the top element where the run pane covers it: ${JSON.stringify(z)}`);
    assert.ok(z.head && z.head.inHead && !z.head.inPane,
      `so is the header: ${JSON.stringify(z)}`);
    assert.ok(z.winCard && z.winCard.inStrip && !z.winCard.inWin,
      `a card is the top element where a raised float window covers it: ${JSON.stringify(z)}`);

    // (b) the ranks themselves: the strip and header clear every floating
    //     surface, and the floating windows clear nothing of theirs.
    assert.equal(z.stripZ, "80", `the strip's rank: ${JSON.stringify(z)}`);
    assert.equal(z.headZ, "81", `the header's rank, above its own strip: ${JSON.stringify(z)}`);
    assert.equal(z.paneZ, "40", `the pane's rank is the one measured on the page: ${JSON.stringify(z)}`);
    assert.ok(Number(z.winZ) < Number(z.stripZ),
      `forty raises still leave the window under the strip: ${JSON.stringify(z)}`);
    assert.ok(z.fabZ !== null && parseInt(z.fabZ, 10) < parseInt(z.stripZ, 10),
      `the operator's dock is under the stack: ${JSON.stringify(z)}`);
    assert.ok(z.toastsZ !== null && parseInt(z.toastsZ, 10) < parseInt(z.stripZ, 10),
      `the chat toasts are under the stack: ${JSON.stringify(z)}`);

    // (c) the dialog the reader opened and then has to press stays above
    //     the cards (claunch-lseul.4). This is the page's own overlay, not a
    //     probe: a card ranked over it swallowed a real button —
    //     megathread_browser.cjs timed out clicking `.mt-create-close`
    //     because "a notice card intercepts pointer events", and the
    //     megathread create overlay is the same kind of scrim. Rank 90 is
    //     that answer, so it is measured here rather than assumed.
    await page.evaluate(() => {
      document.getElementById("modal-overlay").classList.remove("hidden");
    });
    await settle();
    z = await zorder();
    assert.equal(z.modalZ, "90", `the dialog ranks above the stack: ${JSON.stringify(z)}`);
    assert.ok(z.modalCard && z.modalCard.inModal && !z.modalCard.inStrip,
      `the dialog's buttons are the ones a press reaches: ${JSON.stringify(z)}`);
    await page.evaluate(() => {
      document.getElementById("modal-overlay").classList.add("hidden");
    });
    await settle();

    // (d) a press on the header no longer changes any rank: the order is the
    //     stylesheet's, not a stored choice.
    const still = await head();
    await page.mouse.move(still.at.left + 60, still.at.top + 8);
    await page.mouse.down();
    await page.mouse.up();
    await settle();
    const pressed = await head();
    z = await zorder();
    assert.equal(z.stripZ, "80", `a press leaves the strip's rank alone: ${JSON.stringify(z)}`);
    assert.equal(z.headZ, "81", `and the header's: ${JSON.stringify(z)}`);
    assert.ok(Math.abs(pressed.at.left - still.at.left) <= 2
      && Math.abs(pressed.at.top - still.at.top) <= 2,
      `a press with no drag does not move the strip: ${JSON.stringify({ still, pressed })}`);
    assert.equal(await page.evaluate(() => localStorage.getItem("claunch.noticeFront")), null,
      "the retired front choice is no longer written");

    // (e) the float windows still keep their own order across a renumber: a
    //     second window pressed once lands above the forty-times-pressed one.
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
      return { before, after };
    });
    assert.ok(order.before.second > order.before.first,
      `a press puts the newest window in front: ${JSON.stringify(order)}`);
    assert.ok(order.after.first > order.after.second,
      `pressing the other window brings it back in front across a renumber: ${JSON.stringify(order)}`);
    await page.evaluate(() => {
      document.body.classList.remove("split-float");
      for (const id of ["probe-win", "probe-win2"]) {
        const n = document.getElementById(id);
        if (n) n.remove();
      }
    });
    await paneOut();
    await settle();

    // (f) the next visit: the ranks come from the stylesheet, so a reload
    //     puts the stack above the pane without anything being restored.
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await paneIn();
    await settle();
    z = await zorder();
    assert.equal(z.stripZ, "80", `the strip's rank comes back from the stylesheet: ${JSON.stringify(z)}`);
    assert.ok(z.card && z.card.inStrip,
      `and a card is in front of the pane again: ${JSON.stringify(z)}`);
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
    // A strip card has no toggle of its own any more (claunch-u7mcb A): the
    // header switch is the one press, and it moved the standing cards rather
    // than only the ones to come.
    assert.ok(f.cards.every((c) => !c.folded && c.toggle === null),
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
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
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
    assert.ok(f.cards.every((c) => c.folded && c.toggle === null),
      `the cards standing fold with the press: ${JSON.stringify(f)}`);
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await settle();
    f = await folds();
    assert.equal(f.cards[0].folded, true,
      `a card arriving after the second press opens folded: ${JSON.stringify(f)}`);


    // A tall card must grow down from the header without moving it
    // (claunch-i1er8), including when a saved drag is already applied.
    await page.evaluate(() => {
      localStorage.removeItem("claunch.noticeDrag");
      localStorage.setItem("claunch.noticeFoldDefault", "folded");
    });
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    const tallAsk = { ...ask("ask-90"), prompt: Array.from({ length: 150 },
      (_, i) => `긴 알림 본문 ${i + 1}`).join("\n\n") };
    await page.evaluate((rec) => applyRunGate([rec], []), tallAsk);
    await settle();
    await page.evaluate(() => { noticeDragApply({ x: -100, y: 60 }); placeNoticeStrip(); });
    const foldedHead = await head();
    // The header switch, not a card toggle (claunch-u7mcb A): one press for
    // the whole strip.
    await page.locator("#notice-head-fold").click();
    // Re-placement also happens on the next poll or a page bar resize.
    await page.evaluate(() => placeNoticeStrip());
    await settle();
    let tallHead = await head();
    assert.ok(tallHead.strip.bottom > 900, `the card extends below the viewport: ${JSON.stringify(tallHead)}`);
    assert.deepEqual(tallHead.at, foldedHead.at,
      `expanding long content keeps the header fixed: ${JSON.stringify({ foldedHead, tallHead })}`);

    // Moving the header past each vertical edge clamps its own box,
    // independently of the expanded body below it.
    await page.mouse.move(tallHead.at.left + 60, tallHead.at.top + 8);
    await page.mouse.down();
    await page.mouse.move(tallHead.at.left + 60, -500, { steps: 4 });
    await page.mouse.up();
    await settle();
    tallHead = await head();
    assert.ok(tallHead.at.top >= 8 && tallHead.at.top <= 9,
      `the header clamps to the top edge: ${JSON.stringify(tallHead)}`);
    await page.mouse.move(tallHead.at.left + 60, tallHead.at.top + 8);
    await page.mouse.down();
    await page.mouse.move(tallHead.at.left + 60, 1400, { steps: 4 });
    await page.mouse.up();
    await settle();
    tallHead = await head();
    assert.ok(tallHead.at.bottom <= 892 && tallHead.at.bottom >= 891,
      `the header clamps to the bottom edge: ${JSON.stringify(tallHead)}`);
    // 821px is the narrowest width that still draws the corner strip
    // (claunch-u7mcb B hides it at 820 and below, MOBILE_MQ's step since
    // claunch-u7mcb.4), so this is where the clamping on a narrow viewport
    // can be measured at all.
    await page.setViewportSize({ width: 821, height: 350 });
    await settle();
    tallHead = await head();
    assert.ok(tallHead.at.top >= 8 && tallHead.at.bottom <= 342
      && tallHead.at.left >= 8 && tallHead.at.right <= 813,
    `shrinking the viewport keeps the header inside: ${JSON.stringify(tallHead)}`);

    // The persisted offset was saved at the larger viewport's bottom.
    await page.reload();
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { window.runGateFeed = () => {}; });
    await page.evaluate((rec) => applyRunGate([rec], []), tallAsk);
    await settle();
    tallHead = await head();
    assert.ok(tallHead.at.top >= 8 && tallHead.at.bottom <= 342,
      `a restored position is clamped to the smaller viewport: ${JSON.stringify(tallHead)}`);

    // Even the unshifted corner needs clamping when page bars consume the
    // viewport, and a muted empty strip still has an operable header. It runs
    // at the narrow viewport the block above left, which is what makes the
    // 500px bar consume it.
    await page.evaluate(() => {
      noticeDragApply({ x: 0, y: 0 });
      const bar = document.createElement("div");
      bar.className = "page-head";
      bar.style.cssText = "position:fixed;top:0;left:0;width:100%;height:500px;pointer-events:none";
      document.body.appendChild(bar);
      placeNoticeStrip();
    });
    await settle();
    tallHead = await head();
    assert.ok(tallHead.at.top >= 8 && tallHead.at.bottom <= 342,
      `a zero offset also clamps the measured corner: ${JSON.stringify(tallHead)}`);
    await page.evaluate(() => { applyRunGate([], []); noticeSetMuted(true); });
    await settle();
    tallHead = await head();
    assert.equal(tallHead.cards, 0);
    assert.equal(tallHead.hidden, false);
    assert.ok(tallHead.at.top >= 8 && tallHead.at.bottom <= 342,
      `the muted empty header stays reachable: ${JSON.stringify(tallHead)}`);

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticehead_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
