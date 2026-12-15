/* The notification strip folds into a stack, on a phone from its second card
   and — since 2026-11-12 — on a desktop from its second card too
   (claunch-0a5nk.1.1, claunch-y0qry, user).

   The phone's rule came first: the reader's screenshot was a 390px screen
   covered from top to bottom by four waiting-request cards. At 600px and
   below:

   - the newest card is drawn whole, and a long body is folded to a short
     preview, so the card leaves most of the screen to the page;
   - the next two cards show as edges under it, the rest are not drawn, and
     the edges take no taps;
   - putting the top card away brings the next one up whole.

   A desktop strip took the same shape from its THIRD card (claunch-y0qry,
   because three whole cards in the corner covered the rail). The reader
   asked for it from the second — 「그냥 두개 이상이면 stack 되게 해줘」 — so
   one card is whole and two or more stack.

   Also pinned here, all from the same request:
   - the send-to-back press (「맨뒤로 넘기기 버튼」): the card stays, still
     counted, and only its place in the strip changes;
   - the drag that puts a card away (「드래그로 card dismiss(hide) 추가」),
     through the same dismissal the × takes;
   - every card opens collapsed on both widths (「collapsed(expandable)」). */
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
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
      // No slide while cards reorder (noticeFlipMove): positions are read at once.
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
    // The kind's first answer had nothing in it: these requests arrive after.
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3", "ask-4"].map(ask));
    await settle();

    const metrics = page => page.evaluate(() => [...document.querySelectorAll("#notices > .notice")].map((n) => {
      const r = n.getBoundingClientRect(); const cs = getComputedStyle(n);
      return { id: (n.textContent.match(/ask-\d/) || [""])[0], h: Math.round(r.height), top: Math.round(r.top),
               w: Math.round(r.width), shown: cs.display !== "none", taps: cs.pointerEvents };
    }));
    const strip = () => metrics(page);
    // A fresh page for a scenario that deals its own cards: hidden and
    // dismissed requests are remembered in this page's storage and on the
    // daemon, so one scenario's presses would decide the next one's strip.
    const load = async () => {
      await page.context().clearCookies();
      await page.evaluate(() => localStorage.clear());
      await page.reload();
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      await page.evaluate(() => { window.runGateFeed = () => {}; });
      await settle();
    };
    // ---- a phone draws no strip at all (claunch-u7mcb B) ----------------
    // The phone's one-card-plus-edges stack that used to be checked here is
    // gone: the reader asked for the cards to be replaced by one notice line
    // and the panel (th-45d639). The stack rules below still describe the
    // DESKTOP strip, so the page is moved to 1280 before they run.
    const phoneView = await page.evaluate(() => ({
      strip: getComputedStyle(document.getElementById("notices")).display,
      head: getComputedStyle(document.getElementById("notice-head")).display,
      row: getComputedStyle(document.getElementById("mobile-notice-row")).display,
      rowText: document.getElementById("mobile-notice-row").textContent,
      cards: document.querySelectorAll("#notices > .notice").length,
    }));
    assert.equal(phoneView.strip, "none", `a phone draws no strip: ${JSON.stringify(phoneView)}`);
    assert.equal(phoneView.head, "none", `nor a header: ${JSON.stringify(phoneView)}`);
    assert.notEqual(phoneView.row, "none", `the notice line is up: ${JSON.stringify(phoneView)}`);
    assert.ok(/4/.test(phoneView.rowText), `and counts the four requests: ${JSON.stringify(phoneView)}`);
    assert.equal(phoneView.cards, 4, `the cards still exist for the panel: ${JSON.stringify(phoneView)}`);

    // ---- the desktop strip: one whole, the rest edges (claunch-y0qry) ---
    await page.setViewportSize({ width: 1280, height: 900 });
    await settle();
    let s = await strip();
    assert.equal(s.length, 4, `four cards at 1280: ${JSON.stringify(s)}`);
    const [top, e1, e2, e3] = s;
    assert.equal(top.id, "ask-4", "the newest card is on top");
    assert.ok(top.h > 40, `the top card is whole: ${JSON.stringify(top)}`);
    for (const e of [e1, e2]) {
      assert.ok(e.shown && e.h > 0 && e.h <= 10, `an edge under the top card: ${JSON.stringify(e)}`);
      assert.equal(e.taps, "none", "an edge takes no taps");
    }
    assert.ok(e1.w < top.w && e2.w < e1.w, `the edges narrow down the stack: ${JSON.stringify(s)}`);
    assert.ok(e1.top >= top.top + top.h - 2, `the first edge sits under the top card: ${JSON.stringify(s)}`);
    assert.equal(e3.shown, false, "a fourth card is not drawn");
    // A folded card has no toggle of its own now (claunch-u7mcb A): the
    // header's switch is the one press, so what is pinned is the fold state.
    const folded = await page.evaluate(() => {
      const n = document.querySelector("#notices > .notice");
      return { folded: n.classList.contains("folded"), toggle: !!n.querySelector(".notice-fold-toggle") };
    });
    assert.deepEqual(folded, { folded: true, toggle: false },
      "the long top card is folded, with no card-level toggle");

    // Put the top card away: the next one comes up whole.
    const first = page.locator("#notices > .notice").first();
    await first.locator(".gate-hide").click();   // Hide puts it away
    await settle();
    s = await strip();
    assert.equal(s[0].id, "ask-3", "the next card is on top");
    assert.ok(s[0].h > 40, `and drawn whole: ${JSON.stringify(s[0])}`);
    assert.ok(s[1].h <= 10, "the one after it is an edge");

    // ---- the cursor: order fixed, position moves (claunch-u7mcb A) -----
    // The send-to-back press that stood here is gone. The reader asked for the
    // opposite (th-45d639): ◀ ▶ move WHICH card is current and the order never
    // changes, so the card just found does not move under the reader. The
    // checks below are that press's replacement, measured.
    await load();
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await settle();
    const order = () => page.evaluate(() => [...document.querySelectorAll("#notices > .notice")]
      .map((n) => (n.textContent.match(/ask-\d/) || [""])[0]));
    const cursor = () => page.evaluate(() => ({
      pos: document.getElementById("notice-head-pos").textContent,
      title: document.getElementById("notice-head-pos").title,
      prev: document.getElementById("notice-head-prev").disabled,
      next: document.getElementById("notice-head-next").disabled,
      first: document.getElementById("notice-head-first").disabled,
      last: document.getElementById("notice-head-last").disabled,
      onCard: [...document.querySelectorAll("#notices > .notice")]
        .findIndex((n) => n.classList.contains("cursor")),
    }));
    const arrival = await order();
    assert.deepEqual(arrival, ["ask-3", "ask-2", "ask-1"],
      `the arrival order before any press: ${JSON.stringify(arrival)}`);
    let c = await cursor();
    assert.equal(c.pos, "1/3 · 3 unread",
      `the position is drawn as 1/3 · N unread: ${JSON.stringify(c)}`);
    assert.equal(c.onCard, 0, `the first card is marked current: ${JSON.stringify(c)}`);
    assert.equal(c.prev, false, `both arrows are live with three cards: ${JSON.stringify(c)}`);
    // The arrows are styled by their ids, like every other press in this
    // header. A class selector here matched nothing once and left them at the
    // browser's default button look, with no hover and no disabled colour --
    // the press still worked, which is why only a computed style shows it
    // (s7528-b, th-c1306e). Compare the two states rather than the colour
    // value: a theme may change the grey.
    const arrowStyles = await page.evaluate(() => {
      const b = document.getElementById("notice-head-next");
      const g = (el) => getComputedStyle(el);
      const enabled = { color: g(b).color, cursor: g(b).cursor };
      b.disabled = true;
      const disabled = { color: g(b).color, cursor: g(b).cursor };
      b.disabled = false;
      return { enabled, disabled };
    });
    assert.notEqual(arrowStyles.disabled.color, arrowStyles.enabled.color,
      `the arrows grey out when there is nowhere to go: ${JSON.stringify(arrowStyles)}`);
    assert.equal(arrowStyles.enabled.cursor, "pointer",
      `and show they are a press: ${JSON.stringify(arrowStyles)}`);
    assert.equal(arrowStyles.disabled.cursor, "default",
      `while a disabled one does not: ${JSON.stringify(arrowStyles)}`);
    await page.locator("#notice-head-next").click();
    await settle();
    c = await cursor();
    assert.equal(c.pos, "2/3 · 3 unread", `the press moves the position: ${JSON.stringify(c)}`);
    assert.equal(c.onCard, 1, `and the mark moves with it: ${JSON.stringify(c)}`);
    assert.deepEqual(await order(), arrival, "the order did not move");
    // ---- and the LAYOUT follows the cursor (claunch-u7mcb.1.1) ----------
    // The press above moved the mark; until now it did not move the card.
    // The stack drew by DOM position, so `2/3` still showed the first card
    // and the reader saw the number change and nothing else (user th-45d639:
    // 「7일때와 8일때가 똑같은 메시지야」). app.js marks the cursor card
    // `promoted`, the next two `edge`, the rest `off`, and style.css draws
    // that. This reads what is drawn, not what is marked: the one card with
    // its text showing is the one at the cursor's position.
    // The card's × must stay the compact button it was. A promoted card is a
    // flex container, and `float: right` does nothing on a flex item, so the
    // press stretched across the card's whole width — measured 314 of 340px,
    // over the title, and its handler is gateDelete (permanent), not the
    // body's dismiss (s7528-c, th-7efe6e). What matters is that a press in
    // the card's top band does not land on it.
    const closeButton = (id) => page.evaluate((want) => {
      const n = [...document.querySelectorAll("#notices > .notice")]
        .find((c) => (c.textContent.match(/ask-\d/) || [""])[0] === want);
      if (!n) return null;
      const b = n.querySelector(".notice-close");
      if (!b) return { missing: true };
      const br = b.getBoundingClientRect(); const cr = n.getBoundingClientRect();
      // A point in the card's top band, horizontally centred — where a reader
      // would press the card's body, not the ×.
      const x = Math.round(cr.left + cr.width / 2);
      const y = Math.round(br.top + br.height / 2);
      const at = document.elementFromPoint(x, y);
      return {
        btnW: Math.round(br.width), cardW: Math.round(cr.width),
        share: Math.round((br.width / cr.width) * 100),
        hit: at ? (at.className || at.tagName).toString() : null,
        hitsClose: !!(at && at.closest && at.closest(".notice-close")),
      };
    }, id);
    const drawn = () => page.evaluate(() => {
      const rows = [...document.querySelectorAll("#notices > .notice")].map((n) => {
        const r = n.getBoundingClientRect(); const cs = getComputedStyle(n);
        const title = n.querySelector(".notice-title");
        const tr = title ? title.getBoundingClientRect() : null;
        return {
          id: (n.textContent.match(/ask-\d/) || [""])[0],
          h: Math.round(r.height), top: Math.round(r.top),
          order: cs.order, shown: cs.display !== "none",
          text: title ? getComputedStyle(title).visibility : "?",
          // A card can be `display: flex` with its text `visible` and still be
          // clipped to a 7px edge: the stack rule above sets `height: 7px` on
          // `nth-child(n+2)` and a promoted card that sits at DOM position 2
          // or later keeps that height unless its own rule sets one
          // (s7528-c, th-7efe6e). So measure what a reader sees: the card's
          // own height, and whether the title fits inside it.
          clipped: !!tr && tr.bottom > r.bottom + 1,
        };
      }).filter((r) => r.shown);
      rows.sort((a, b) => a.top - b.top);
      return { open: rows.filter((r) => r.text === "visible").map((r) => r.id),
               edges: rows.filter((r) => r.text !== "visible").length,
               rows };
    });
    // The card the cursor names must be a whole card wherever it sits in the
    // strip, not just in the first DOM slot.
    const assertOpenWhole = (d, id, where) => {
      const row = d.rows.find((r) => r.id === id);
      assert.ok(row, `${where}: the ${id} card is drawn: ${JSON.stringify(d)}`);
      assert.ok(row.h > 40, `${where}: ${id} is a whole card, not an edge: ${JSON.stringify(row)}`);
      assert.equal(row.clipped, false,
        `${where}: ${id}'s title fits inside the card: ${JSON.stringify(row)}`);
    };
    // The scenario above ended mid-list, so put the cursor on the first card
    // before measuring the layout — these checks start from 1/3. Done
    // unconditionally: an earlier version skipped it when the strip already
    // looked right, and a mutation then failed on the position instead of on
    // the layout it was meant to catch.
    await page.evaluate(() => noticeCursorSet(noticeKeyOf(noticeStripCards()[0])));
    await settle();
    c = await cursor();
    assert.equal(c.pos, "1/3 · 3 unread", `cursor reset to the first card: ${JSON.stringify(c)}`);
    let d = await drawn();
    assert.deepEqual(d.open, ["ask-3"],
      `cursor 1/3 opens the first card: ${JSON.stringify(d)}`);
    assert.equal(d.edges, 2, `with two edges under it: ${JSON.stringify(d)}`);
    assertOpenWhole(d, "ask-3", "cursor 1/3 (DOM slot 1)");
    await page.locator("#notice-head-next").click();
    await settle();
    c = await cursor(); d = await drawn();
    assert.equal(c.pos, "2/3 · 3 unread", `the press moves the position: ${JSON.stringify(c)}`);
    assert.equal(c.onCard, 1, `and the mark moves with it: ${JSON.stringify(c)}`);
    assert.deepEqual(d.open, ["ask-2"],
      `and the LAYOUT opens the card at 2/3, not the newest: ${JSON.stringify(d)}`);
    assertOpenWhole(d, "ask-2", "cursor 2/3 (DOM slot 2)");
    // The × on the promoted card must stay compact and must not catch a press
    // meant for the card (its handler deletes the notification for good).
    const cb = await closeButton("ask-2");
    assert.ok(cb && !cb.missing, `the promoted card carries its × press: ${JSON.stringify(cb)}`);
    assert.ok(cb.btnW < 40,
      `the × stays a compact button, not a full-width band: ${JSON.stringify(cb)}`);
    assert.equal(cb.hitsClose, false,
      `a press on the card's top band does not land on ×: ${JSON.stringify(cb)}`);
    await page.locator("#notice-head-next").click();
    await settle();
    c = await cursor(); d = await drawn();
    assert.equal(c.pos, "3/3 · 3 unread", `and on to the last: ${JSON.stringify(c)}`);
    assert.deepEqual(d.open, ["ask-1"],
      `the oldest card is opened when the cursor reaches it: ${JSON.stringify(d)}`);
    assertOpenWhole(d, "ask-1", "cursor 3/3 (DOM slot 3)");
    await page.locator("#notice-head-prev").click();
    await settle();
    c = await cursor();
    assert.equal(c.pos, "2/3 · 3 unread", `and back again: ${JSON.stringify(c)}`);
    await page.locator("#notice-head-prev").click();
    await settle();
    c = await cursor();
    assert.equal(c.pos, "1/3 · 3 unread", `and once more to the first: ${JSON.stringify(c)}`);
    // Wrapping: back from the first goes to the last, so a press always answers.
    await page.locator("#notice-head-prev").click();
    await settle();
    c = await cursor();
    assert.equal(c.pos, "3/3 · 3 unread", `back from the first wraps to the last: ${JSON.stringify(c)}`);
    assert.deepEqual(await order(), arrival, "and the wrap did not reorder the strip either");
    // « » jump to the ends (claunch-azo1l). They do not wrap, so each is
    // disabled at its own end and live at the other.
    assert.equal(c.last, true, `» is disabled on the last card: ${JSON.stringify(c)}`);
    assert.equal(c.first, false, `« is live on the last card: ${JSON.stringify(c)}`);
    await page.locator("#notice-head-first").click();
    await settle();
    c = await cursor();
    assert.equal(c.pos, "1/3 · 3 unread", `« goes to the first card: ${JSON.stringify(c)}`);
    assert.equal(c.onCard, 0, `and marks it: ${JSON.stringify(c)}`);
    assert.equal(c.first, true, `« is disabled on the first card: ${JSON.stringify(c)}`);
    assert.equal(c.last, false, `» is live on the first card: ${JSON.stringify(c)}`);
    await page.locator("#notice-head-last").click();
    await settle();
    c = await cursor();
    assert.equal(c.pos, "3/3 · 3 unread", `» goes to the last card: ${JSON.stringify(c)}`);
    assert.equal(c.onCard, 2, `and marks it: ${JSON.stringify(c)}`);
    assert.deepEqual(await order(), arrival, "and neither jump reordered the strip");
    // A new arrival keeps the reader's place: the card is added above, the
    // cursor stays on the card it was on (by key, not by index).
    await page.evaluate((recs) => applyRunGate(recs, []),
      ["ask-1", "ask-2", "ask-3", "ask-9"].map(ask));
    await settle();
    c = await cursor();
    assert.equal(c.pos, "4/4 · 4 unread",
      `a new card above moves the index but not the card: ${JSON.stringify(c)}`);
    assert.equal((await order())[0], "ask-9", "the arrival is on top");
    assert.equal(c.onCard, 3, `and the cursor is still on ask-1: ${JSON.stringify(c)}`);
    // The layout followed it too: the new arrival is at the top of the list
    // but NOT drawn, and ask-1 is still the card on screen (claunch-u7mcb.1.1).
    d = await drawn();
    assert.deepEqual(d.open, ["ask-1"],
      `a new arrival above does not take the screen from ask-1: ${JSON.stringify(d)}`);
    assert.ok(!d.rows.some((r) => r.id === "ask-9"),
      `ask-9 is below the fold (off): ${JSON.stringify(d)}`);
    // Neither the strip nor the press writes storage: the cursor is where the
    // reader is looking, not a preference (and the old order key is gone).
    assert.equal(await page.evaluate(() => localStorage.getItem("claunch.noticeDeferred")), null,
      "no storage key is written for the cursor");
    // The card's own send-to-back press and its stamp map are gone.
    assert.equal(await page.locator("#notices > .notice .notice-back").count(), 0,
      "no card carries a send-to-back press any more");
    assert.equal(await page.evaluate(() => typeof noticeDeferredAt), "undefined",
      "and the stamp map it wrote is gone");
    // Reading a waiting request drops it from the unread half of the position.
    // The card's own read mark is the path: opening the panel would put the
    // strip away (claunch-k2khb), and closing it keeps the cards away
    // (claunch-paqfs), so there would be no strip left to read the position
    // from. Clicking the card itself marks it read and leaves it standing.
    const ask9 = page.locator("#notices > .notice.cursor");
    assert.equal(await ask9.count(), 1, "the ask-9 card is the current one");
    // The card's fold hides its body; the read press rides the card head
    // (`notice-controls` holds Hide, not Mark read), so the panel row is the
    // one press that reads a CARD without taking it down — reach it through
    // the page's own mark-read helper, the same function the row calls.
    const rid = await page.evaluate(() => {
      const n = document.querySelector("#notices > .notice.cursor");
      const k = [...notices.entries()].find(([, v]) => v.node === n);
      return String(n.__noticeGate.rid);
    });
    await page.evaluate((r) => gateMarkRead("ask", r, true), rid);
    await settle();
    c = await cursor();
    assert.ok(/ · 3 unread$/.test(c.pos), `a read request leaves the unread count: ${JSON.stringify(c)}`);

    // ---- dragging a card down puts it away (user, 2026-11-12) ---------
    // The drag is the × press, not a fourth state: the card goes, the
    // history row stays, the request stays open and the daemon is told it was
    // dismissed. A wobble shorter than the threshold puts the card back.
    await load();
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2"].map(ask));
    await settle();
    const dragCard = async (id, dy) => {
      // The title is the grab handle: `touch-action: none` there is what
      // makes a vertical swipe ours instead of the browser's scroll. The
      // gesture is a real touch sequence — a synthetic mouse drag past the
      // threshold is cancelled by the browser's own scroll gesture, which is
      // exactly what the CSS rule is for.
      const box = await page.locator("#notices > .notice", { hasText: id })
        .locator(".notice-title").boundingBox();
      const x = box.x + box.width / 2;
      const y = box.y + box.height / 2;
      const cdp = await page.context().newCDPSession(page);
      try {
        await cdp.send("Input.dispatchTouchEvent",
          { type: "touchStart", touchPoints: [{ x, y }] });
        for (let i = 1; i <= 6; i += 1) {
          await cdp.send("Input.dispatchTouchEvent",
            { type: "touchMove", touchPoints: [{ x, y: y + (i * dy) / 6 }] });
        }
        await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
      } finally {
        await cdp.detach();
      }
      await settle();
    };
    // A wobble: the card stays and its place is unchanged.
    await dragCard("ask-2", 20);
    assert.deepEqual(await order(), ["ask-2", "ask-1"], "a short drag puts the card back");
    assert.equal(await page.evaluate(() => [...gateHiddenIds].length), 0,
      "and hides nothing");
    // A real drag: the card goes, through the same Hide a press would take.
    await dragCard("ask-2", 120);
    assert.deepEqual(await order(), ["ask-1"], "a drag past the threshold takes the card down");
    state = await page.evaluate((rid) => ({
      hidden: [...gateHiddenIds],
      cards: [...notices.keys()],
      pending: (gatePending.ask || []).some((r) => String(r.id) === rid),
      row: noticeHistory.some((e) => e.gate && e.gate.rid === rid && e.gate.type === "ask"),
    }), "ask-2");
    assert.deepEqual(state.hidden, ["ask:ask-2"],
      "the drag is the card's own Hide, so the request is put away, not answered");
    assert.equal(state.cards.some((k) => k.endsWith("ask-2")), false, "the card is off the strip");
    assert.equal(state.pending, true, "the request still waits on the daemon");
    assert.equal(state.row, true, "the history keeps its row");
    // The click the drag ends with is swallowed: it did not follow the card
    // to its session (a card's own click means "go where this points"), and
    // a drag that navigated would be a surprise the reader cannot undo.
    assert.equal(await page.evaluate(() => location.hash), "#/", "the drag did not navigate");

    // ---- the fold is the header's, on the desktop strip ----------------
    // (user, 2026-11-12: 「floating card 도 notification window 처럼
    // collapsed(expandable) 모드로」, and claunch-u7mcb A moving the press.)
    // The card opens folded and the figure keeps Hide on its fixed row; the
    // press that opens it is the HEADER's switch now, not a card toggle —
    // whether the cards show their body is one answer for the whole strip.
    // A phone draws no card at all any more, so this runs at 1280 only.
    await load();
    await page.setViewportSize({ width: 1280, height: 900 });
    await settle();
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate((recs) => applyRunGate(recs, []), [ask("ask-col")]);
    await settle();
    const one = page.locator("#notices > .notice").first();
    const shape = await one.evaluate((n) => {
      const shown = (el) => !!el && el.getClientRects().length > 0
        && getComputedStyle(el).visibility !== "hidden";
      const actions = n.querySelector(":scope > .gate-actions");
      return {
        classes: n.className,
        folded: n.classList.contains("folded"),
        title: shown(n.querySelector(":scope > .notice-title")),
        actions: shown(actions),
        presses: actions ? [...actions.querySelectorAll("button")]
          .filter((b) => shown(b) && !b.closest(".gate-remind"))
          .map((b) => b.textContent.trim()) : [],
        hide: shown(n.querySelector(".gate-hide")),
        back: shown(n.querySelector(".notice-back")),
        toggle: !!n.querySelector(".notice-fold-toggle"),
        controls: (() => {
          const dock = n.querySelector(":scope > .notice-controls");
          return dock ? [...dock.querySelectorAll("button")].filter(shown).map(b => b.textContent.trim()) : null;
        })(),
      };
    });
    assert.match(shape.classes, /fold-two-row/, "the strip's collapsed mode");
    assert.equal(shape.folded, true, "the card opens collapsed");
    assert.equal(shape.title, true, "the title is up");
    assert.equal(shape.hide, true, "Hide is on the fixed controls row");
    assert.equal(shape.back, false, "the send-to-back press is gone (claunch-u7mcb A)");
    // The fixed row is Hide alone now: the toggle moved to the header and the
    // back press is gone. The answers row under the body carries the answers
    // and nothing else (spawngate_browser pins that list).
    assert.deepEqual(shape.controls, ["Hide"],
      `the fixed controls row carries Hide and nothing else (${shape.controls})`);
    assert.deepEqual(shape.presses, ["end", "hold", "new-task"],
      `the answers row carries the answers (${shape.presses})`);
    // Opening it is the header's press, and it brings the rest back.
    await page.locator("#notice-head-fold").click();
    await settle();
    const opened = await one.evaluate((n) => {
      const fold = n.querySelector(".notice-fold");
      return {
        folded: n.classList.contains("folded"),
        hide: !!n.querySelector(".gate-hide")?.getClientRects().length,
        // The switch promises "the cards are open". A body clamp that does not
        // read the fold state would leave the promoted card cut to two lines
        // while every other card opened (s7528-c, th-7efe6e).
        foldH: fold ? Math.round(fold.getBoundingClientRect().height) : 0,
        foldScrollH: fold ? Math.round(fold.scrollHeight) : 0,
      };
    });
    assert.deepEqual({ folded: opened.folded, hide: opened.hide }, { folded: false, hide: true },
      "the header's switch opens the card and everything is back");
    assert.ok(opened.foldH > 100 || opened.foldH >= opened.foldScrollH - 2,
      `an open card's body is not clamped: ${JSON.stringify(opened)}`);
    // And closing it again from the same press.
    await page.locator("#notice-head-fold").click();
    await settle();
    assert.equal(await one.evaluate((n) => n.classList.contains("folded")), true,
      "the second press folds the card again");

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticestack_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
