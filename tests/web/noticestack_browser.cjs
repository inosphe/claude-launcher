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
    let s = await strip();
    assert.equal(s.length, 4, `four cards in the strip: ${JSON.stringify(s)}`);
    const [top, e1, e2, e3] = s;
    assert.equal(top.id, "ask-4", "the newest card is on top");
    // A phone card folds to two rows — its title, then its answers and the
    // fold toggle (claunch-8czp7.4) — so "whole" here is both rows drawn.
    assert.ok(top.h > 40 && top.h <= 844 / 2, `the top card is whole and at most half the screen: ${JSON.stringify(top)}`);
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

    // Put the top card away: the next one comes up whole. A folded phone card
    // keeps Hide behind its toggle (claunch-8czp7.4), so the card is opened first.
    const first = page.locator("#notices > .notice").first();
    await first.locator(".notice-fold-toggle").click();
    await first.locator(".gate-hide").click();   // Hide puts it away
    await settle();
    s = await strip();
    assert.equal(s[0].id, "ask-3", "the next card is on top");
    assert.ok(s[0].h > 40, `and drawn whole: ${JSON.stringify(s[0])}`);
    assert.ok(s[1].h <= 10, "the one after it is an edge");

    // A desktop strip stacks from its second card (user, 2026-11-12;
    // claunch-y0qry drew it from the third): one card is whole and every
    // card after it is an edge, so two waiting cards in the corner stop
    // covering the rail behind them. Three are up here (ask-3 whole, ask-2
    // and ask-1 edges).
    await page.setViewportSize({ width: 1280, height: 900 });
    await settle();
    s = await strip();
    assert.equal(s.length, 3, `three cards at 1280: ${JSON.stringify(s)}`);
    assert.equal(s[0].id, "ask-3", "the newest card is on top at 1280");
    assert.ok(s[0].shown && s[0].h > 40, `the top desktop card is whole: ${JSON.stringify(s[0])}`);
    for (const e of s.slice(1)) {
      assert.ok(e.shown && e.h > 0 && e.h <= 10, `a desktop edge under the top card: ${JSON.stringify(e)}`);
      assert.equal(e.taps, "none", "a desktop edge takes no taps");
    }
    assert.ok(s[1].w < s[0].w && s[2].w < s[1].w, `the desktop edges narrow down: ${JSON.stringify(s)}`);

    // Four cards at desktop: the fourth is not drawn, the same as on a phone.
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-5", "ask-6", "ask-7", "ask-8"].map(ask));
    await settle();
    s = await strip();
    assert.equal(s.length, 4, `four cards at 1280: ${JSON.stringify(s)}`);
    assert.ok(s[0].shown && s[0].h > 40, `a fourth card leaves the top one whole: ${JSON.stringify(s[0])}`);
    for (const e of s.slice(1, 3)) assert.ok(e.h <= 10, `edges under it: ${JSON.stringify(e)}`);
    assert.equal(s[3].shown, false, "a fourth desktop card is not drawn");

    // A folded card keeps a preview of its body (user, 2026-11-13: 「이
    // 상태(collapsed) 에서도 본문 몇문장정도는 출력되도록 해줘」 — the body
    // used to be put away whole, so a stack of folded cards said only what
    // each request was called). The title, up to two lines of the body, the
    // answer row and ▸ more stand in one card; ▾ less brings the rest back.
    const preview = () => page.evaluate(() => {
      const n = document.querySelector("#notices > .notice");
      const fold = n.querySelector(":scope > .notice-fold");
      const cs = getComputedStyle(fold);
      const line = parseFloat(cs.fontSize) * 1.55;
      return {
        folded: n.classList.contains("folded"),
        shown: !!fold && fold.getClientRects().length > 0,
        h: fold.getBoundingClientRect().height,
        scrollH: fold.scrollHeight,
        line,
        toggle: (n.querySelector(".notice-fold-toggle") || {}).textContent || "",
        when: getComputedStyle(n.querySelector(":scope > .notice-when")).display,
      };
    });
    let p = await preview();
    assert.equal(p.folded, true, "the top card is collapsed");
    assert.equal(p.shown, true, `a collapsed card still draws its body: ${JSON.stringify(p)}`);
    assert.ok(p.h > p.line && p.h <= p.line * 2 + 1,
      `a collapsed card previews two lines: ${JSON.stringify(p)}`);
    assert.ok(p.scrollH > p.h, `the rest waits behind the toggle: ${JSON.stringify(p)}`);
    assert.equal(p.toggle, "▸ more", "and it offers the rest");
    assert.equal(p.when, "none", "the age line still stays behind the fold");
    await page.locator("#notices > .notice").first().locator(".notice-fold-toggle").click();
    await settle();
    p = await preview();
    assert.equal(p.folded, false, "▾ less opens the card");
    assert.ok(p.h > p.line * 2 + 1, `the whole body is back: ${JSON.stringify(p)}`);
    assert.equal(p.toggle, "▾ less", "the toggle flips");
    assert.notEqual(p.when, "none", "the age line comes back with it");
    await page.locator("#notices > .notice").first().locator(".notice-fold-toggle").click();
    await settle();
    p = await preview();
    assert.equal(p.folded, true, "and folds again");
    assert.ok(p.h <= p.line * 2 + 1, `back to the two-line preview: ${JSON.stringify(p)}`);

    // Two cards at desktop STACK (user, 2026-11-12: 「그냥 두개 이상이면
    // stack 되게 해줘」): the rule used to leave two cards side by side down
    // the corner, and the reader asked for the stack from the second. The
    // rule reads the strip's own children, so putting cards away brings the
    // one-card shape back with no state to reset.
    for (let i = 0; i < 2; i += 1) {
      const topCard = page.locator("#notices > .notice").first();
      await topCard.locator(".notice-fold-toggle").click();   // Hide is behind the fold
      await topCard.locator(".gate-hide").click();
      await settle();
    }
    s = await strip();
    assert.equal(s.length, 2, `two cards left: ${JSON.stringify(s)}`);
    assert.ok(s[0].shown && s[0].h > 40, `two cards: the top one is whole (${JSON.stringify(s[0])})`);
    assert.equal(s[0].taps, "auto", "the whole card takes taps");
    assert.ok(s[1].shown && s[1].h <= 10,
      `two cards: the second is an edge, not a second whole card (${JSON.stringify(s[1])})`);
    assert.equal(s[1].taps, "none", "the edge takes no taps");

    // One card is whole — a lone notice has nothing to be stacked against.
    await page.locator("#notices > .notice").first().locator(".notice-fold-toggle").click();
    await page.locator("#notices > .notice").first().locator(".gate-hide").click();
    await settle();
    s = await strip();
    assert.equal(s.length, 1, `one card left: ${JSON.stringify(s)}`);
    assert.ok(s[0].shown && s[0].h > 40, `the last card is whole: ${JSON.stringify(s[0])}`);
    assert.equal(s[0].taps, "auto", "and takes taps");

    // ---- the send-to-back press (user, 2026-11-12) --------------------
    // A card sent to the back keeps its place in the strip, its count in the
    // bell and its request open — only the ORDER changes. Hide and Mark read
    // would each say something else about it, so none of their stores move.
    await load();
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate((recs) => applyRunGate(recs, []), ["ask-1", "ask-2", "ask-3"].map(ask));
    await settle();
    let before = await strip();
    assert.deepEqual(before.map((c) => c.id), ["ask-3", "ask-2", "ask-1"],
      `the arrival order before the press: ${JSON.stringify(before)}`);
    const bellBefore = await page.evaluate(() => document.querySelector(".notice-bell-count")?.textContent || "");
    const order = () => page.evaluate(() => [...document.querySelectorAll("#notices > .notice")]
      .map((n) => (n.textContent.match(/ask-\d/) || [""])[0]));
    const openCard = async (id) => {
      const card = page.locator("#notices > .notice", { hasText: id });
      await card.locator(".notice-fold-toggle").click();
      await settle();
      return card;
    };
    let card3 = await openCard("ask-3");
    assert.equal(await card3.locator(".notice-back").count(), 1,
      "every card carries the send-to-back press");
    await card3.locator(".notice-back").click();
    await settle();
    assert.deepEqual(await order(), ["ask-2", "ask-1", "ask-3"],
      "the pressed card goes to the back of the strip");
    let state = await page.evaluate(() => ({
      hidden: [...gateHiddenIds], read: [...gateReadIds],
      cards: [...notices.keys()], pending: (gatePending.ask || []).length,
      bell: document.querySelector(".notice-bell-count")?.textContent || "",
    }));
    assert.deepEqual(state.hidden, [], "sending back hides nothing");
    assert.deepEqual(state.read, [], "sending back reads nothing");
    assert.equal(state.cards.length, 3, "the card is still up");
    assert.equal(state.pending, 3, "and the request still waits on the daemon");
    assert.equal(state.bell, bellBefore, "the bell's count is unchanged");
    // A second press on another card puts THAT one behind this one, so the
    // presses stack in the order they were made.
    const card2 = await openCard("ask-2");
    await card2.locator(".notice-back").click();
    await settle();
    assert.deepEqual(await order(), ["ask-1", "ask-3", "ask-2"],
      "a second press stacks behind the first");
    // A card that arrives after both is drawn above them, from its own stamp.
    await page.evaluate((recs) => applyRunGate(recs, []),
      ["ask-1", "ask-2", "ask-3", "ask-9"].map(ask));
    await settle();
    assert.equal((await order())[0], "ask-9", "a new arrival still goes on top");
    // The strip never took storage for it: the order is this page's own
    // (the reader's answer on the plan's defer-scope decision).
    assert.equal(await page.evaluate(() => localStorage.getItem("claunch.noticeDeferred")), null,
      "no storage key is written for the order");
    // A card that goes away takes its order with it: a request that comes
    // back (Show card, a fired Remind) must not land below every card
    // because of a press made on the card that used to be here.
    const askKey = await page.evaluate(() => [...notices.keys()]
      .find((k) => k.endsWith("ask-3")));
    assert.equal(askKey !== undefined, true, "the sent-back card is still on the strip");
    await page.evaluate((k) => dismissNotice(k), askKey);
    assert.equal(await page.evaluate((k) => noticeDeferredAt.has(k), askKey), false,
      "dismissing a card drops its send-to-back stamp");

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

    // ---- every card opens collapsed, on both widths -------------------
    // (user, 2026-11-12: 「floating card 도 notification window 처럼
    // collapsed(expandable) 모드로」.) The answers stay up; the body, Hide,
    // Remind and the back press are behind the toggle.
    await load();
    for (const [w, h] of [[1280, 900], [390, 844]]) {
      await page.setViewportSize({ width: w, height: h });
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
          controls: (() => {
            const dock = n.querySelector(":scope > .notice-controls");
            return dock ? [...dock.querySelectorAll("button")].filter(shown).map(b => b.textContent.trim()) : null;
          })(),
        };
      });
      assert.match(shape.classes, /fold-two-row/, `${w}px: the strip's collapsed mode`);
      assert.equal(shape.folded, true, `${w}px: the card opens collapsed`);
      assert.equal(shape.title, true, `${w}px: the title is up`);
      assert.equal(shape.hide, true, `${w}px: Hide is on the fixed controls row`);
      assert.equal(shape.back, true, `${w}px: the back press is on the fixed controls row`);
      // claunch-0uwor: the card's own three presses stand in one row at the
      // top and stay drawn while the card is folded; the answers row under
      // the body carries the answers and nothing else.
      assert.deepEqual(shape.controls, ["▸ more", "▾ back", "Hide"],
        `${w}px: the fixed controls row is the toggle, back and Hide (${shape.controls})`);
      assert.deepEqual(shape.presses, ["end", "hold", "new-task"],
        `${w}px: the answers row carries the answers (${shape.presses})`);
      // Opening it brings the rest back, and the toggle says so.
      await one.locator(".notice-fold-toggle").click();
      await settle();
      const opened = await one.evaluate((n) => ({
        folded: n.classList.contains("folded"),
        hide: !!n.querySelector(".gate-hide")?.getClientRects().length,
        back: !!n.querySelector(".notice-back")?.getClientRects().length,
        toggle: n.querySelector(".notice-fold-toggle").textContent.trim(),
      }));
      assert.deepEqual(opened, { folded: false, hide: true, back: true, toggle: "▾ less" },
        `${w}px: the toggle opens the card and everything is back`);
    }

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticestack_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
