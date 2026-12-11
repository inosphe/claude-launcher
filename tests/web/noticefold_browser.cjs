/* A corner notification card above a certain size is folded by default
   (claunch-qf41a): the reader's screenshot was an end-decision card whose
   decision brief filled the corner for as long as the run waited. What such
   a card still answers while folded — which request it is, and the presses
   that settle it — must stay up; the body comes back with a toggle.

   Since 2026-11-12 a STRIP card opens collapsed whatever its size (user:
   「floating card 도 notification window 처럼 collapsed(expandable) 모드로」),
   so the size rule in this file now decides the notification history
   window's rows and any other non-strip surface. A strip card's own
   collapsed mode — one row of title, up to two lines of body, one of
   answers, the rest behind the toggle, on a phone and on a desktop alike —
   is what tests/web/noticephonefold_browser.cjs measures. What is pinned
   here is what the two share: a folded card still names its request,
   previews its body and still draws every answer press, and its toggle
   expands it and folds it again.

   The fixture's step is `closure-choice`: it is the same shape of question
   (a plan gate at the round's end, ask-user with a long brief) and it still
   raises a card. The two closing questions this harness was reported about
   (`end-decision`, `release-decision`) stopped raising one on 2026-11-12,
   so a fixture on either of them would measure nothing here.

   Pinned here, measured in a real browser against the shipped stylesheet
   and app.js:
   1. a decision card with a report-length markdown body folds by default,
      its title and every answer press stay drawn, and its toggle offers
      more;
   2. the toggle expands the card (body back, label flipped) and folds it
      again on a second press;
   3. a one-question card folds the same way — the strip's collapsed mode is
      every card's, not a size (the pre-2026-11-12 rule left small cards
      unfolded, and that rule now belongs to the panel's rows);
   4. a card born while the history panel hid the strip (measured 0 there)
      is classified when the panel closes and the strip shows it;
   5. a long row of the notification history window is still folded by
      default BY SIZE: the head stays up, the body is a clamped five-line
      preview, and the row's toggle expands it. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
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
const ANSWERS = ["end", "hold", "new-task"];
/* The question of the reported screenshot: an end decision whose brief is a
   page of markdown — long enough that the unfolded card is taller than the
   NOTICE_FOLD_MAX_PX classification threshold. */
const LONG_ASK = {
  id: "ask-fold-1", session: "s6261", label: "settle/closure-choice/ask-pose",
  node: "settle/closure-choice/ask-pose", workflow: "improv-worker-v2",
  prompt_md: [
    "## 문제", "",
    "회차 정리가 끝났다. 이 세션을 끝낼지, 살려 둘지, 새 작업을 맡길지 정한다.",
    "이 문단은 카드가 접힐 만큼 긴 본문을 만들기 위해 쓴 줄이다. " .repeat(4),
    "", "## 선택지", "",
    ...ANSWERS.map((a) => `- ${a}`),
    "", "## 기대 효과와 리스크", "",
    ...Array.from({ length: 8 }, (_, i) => `- 항목 ${i + 1}: ` + "근거 문장. ".repeat(6)),
  ].join("\n"),
  presses: ANSWERS.map(press),
};
const SHORT_ASK = {
  id: "ask-fold-2", session: "s6261", label: "settle/closure-choice/ask-pose",
  node: "settle/closure-choice/ask-pose", workflow: "improv-worker-v2",
  prompt: "문제: 이 세션을 끝낼지 정한다.",
  presses: ANSWERS.map(press),
};

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    let page;
    const load = async () => {
      if (page) await page.context().close();
      const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      page = await ctx.newPage();
      page.on("pageerror", e => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.waitForFunction(() => typeof applyRunGate === "function" && !!document.getElementById("notices"));
      // Cards are held until the dashboard's first frame stands
      // (claunch-zrf3n), so a card dealt by hand waits for that frame first —
      // the same point the page's own polls run from.
      await page.waitForFunction(() => booted === true);
      await page.evaluate(() => { window.runGateFeed = () => {}; });
    };
    const settle = () => page.evaluate(() => new Promise(done => {
      let n = 3; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    const card = () => page.evaluate(() => {
      const node = document.querySelector("#notices .run-gate");
      if (!node) return null;
      const shown = (el) => !!el && el.getClientRects().length > 0;
      const fold = node.querySelector(":scope > .notice-fold");
      const actions = node.querySelector(":scope > .gate-actions");
      return {
        classes: node.className,
        height: node.getBoundingClientRect().height,
        titleShown: shown(node.querySelector(":scope > .notice-title")),
        foldPresent: !!fold,
        foldShown: shown(fold),
        foldClientH: fold ? fold.getBoundingClientRect().height : null,
        foldScrollH: fold ? fold.scrollHeight : null,
        actionsShown: shown(actions),
        presses: actions ? [...actions.querySelectorAll("button")]
          .filter(b => b.getClientRects().length > 0 && !b.closest(".gate-remind"))
          .map(b => b.textContent.trim()) : [],
        toggle: (() => {
          const t = node.querySelector(".notice-controls .notice-fold-toggle");
          return t && shown(t) ? t.textContent.trim() : null;
        })(),
        /** The card's own three presses and where they stand (claunch-0uwor). */
        controls: (() => {
          const dock = node.querySelector(":scope > .notice-controls");
          if (!dock) return null;
          const r = named => {
            const b = dock.querySelector(named);
            return b && shown(b) ? Math.round(b.getBoundingClientRect().top - node.getBoundingClientRect().top) : null;
          };
          return {
            top: Math.round(dock.getBoundingClientRect().top - node.getBoundingClientRect().top),
            presses: [...dock.querySelectorAll("button")].filter(shown).map(b => b.textContent.trim()),
            toggle: r(".notice-fold-toggle"),
            back: r(".notice-back"),
            hide: r(".gate-hide"),
          };
        })(),
      };
    });

    // 1 + 2. the long card folds by default; the presses stay; the toggle
    // flips the card open and shut.
    await load();
    await page.evaluate(rec => applyRunGate([rec], []), LONG_ASK);
    await settle();
    let c = await card();
    assert(c, "the long card is drawn");
    assert(/(?:^|\s)foldable(?:\s|$)/.test(c.classes), `foldable by default: ${c.classes}`);
    assert(/(?:^|\s)folded(?:\s|$)/.test(c.classes), `folded by default: ${c.classes}`);
    assert(/(?:^|\s)fold-two-row(?:\s|$)/.test(c.classes),
      `the strip's collapsed mode, not the size fold: ${c.classes}`);
    // The strip card's fold is the strip's own: the body is a `.notice-fold`
    // box that the two-row rule in style.css clamps to a two-line preview
    // while folded (the reader's request of 2026-11-13: 「이 상태(collapsed)
    // 에서도 본문 몇문장정도는 출력되도록 해줘」 — it used to be put away
    // whole). It is NOT the five-line preview the panel rows take: a strip
    // card sits in a stack, so every line it keeps hides the cards under it.
    assert(c.foldPresent, "folded: the body is in a fold box");
    assert(c.foldShown, "folded: the body is previewed, not put away");
    assert(c.foldClientH > 20 && c.foldClientH <= 50,
      `folded: the preview is at most two lines (${c.foldClientH})`);
    assert(c.foldScrollH > c.foldClientH, "folded: the preview is cut, the rest waits behind the toggle");
    assert(c.titleShown, "folded: the title stays up");
    assert(c.actionsShown, "folded: the actions row stays up");
    for (const want of ANSWERS) {
      assert(c.presses.includes(want), `folded: the answer ${want} is drawn`);
    }
    // The card has no toggle of its own any more (claunch-u7mcb A): the
    // header's switch is the one press, and whether a card shows its body is
    // one answer for the whole strip. The card keeps Hide on its fixed row.
    assert.equal(c.toggle, null, `folded: no card-level toggle (${c.toggle})`);
    assert(c.controls, "folded: the card carries a controls row");
    assert.deepEqual(c.controls.presses, ["Hide"],
      `folded: the controls row carries Hide alone (${c.controls.presses})`);
    assert.equal(c.controls.hide, c.controls.top,
      `folded: Hide stands on the controls row (${c.controls.hide} vs ${c.controls.top})`);
    assert.deepEqual(c.presses, ANSWERS,
      `folded: the answers row carries the answers and nothing else (${c.presses})`);
    // The title line, the two-line preview, the answers row, the card's own
    // padding and borders, and the actions row's top margin.
    assert(c.height <= 150, `folded: title and answers plus the two-line preview (${c.height})`);

    await page.click("#notice-head-fold");
    await settle();
    c = await card();
    assert(!/(?:^|\s)folded(?:\s|$)/.test(c.classes), "the header's press opens the card");
    assert(c.foldShown, "the press: the body is back");
    for (const want of ANSWERS) {
      assert(c.presses.includes(want), `open: the answer ${want} is still drawn`);
    }
    const openHeight = c.height;
    assert(openHeight > 260, `open: the unfolded card is taller than the collapsed one (${openHeight})`);

    await page.click("#notice-head-fold");
    await settle();
    c = await card();
    assert(/(?:^|\s)folded(?:\s|$)/.test(c.classes), "second press: the card folds again");

    // 3. a short strip card folds the same way: the collapsed mode is the
    //    strip's, not a size. The size rule this file was written for now
    //    decides the panel's rows (pinned below at 5).
    await load();
    await page.evaluate(rec => applyRunGate([rec], []), SHORT_ASK);
    await settle();
    c = await card();
    assert(c, "the short card is drawn");
    assert(/(?:^|\s)fold-two-row(?:\s|$)/.test(c.classes),
      `short card takes the strip's collapsed mode: ${c.classes}`);
    assert(/(?:^|\s)folded(?:\s|$)/.test(c.classes),
      `short card opens collapsed: ${c.classes}`);
    assert.equal(c.toggle, null, `short card folded: no card-level toggle (${c.toggle})`);
    assert(c.titleShown, "short card folded: the title is up");
    assert(await page.locator("#notices .run-gate > .notice-close").isVisible(),
      "Delete remains visible on the folded gate card");
    // One line of body: still a preview, and still clamped to at most two.
    assert(c.foldShown, "short card folded: its one-line body is previewed too");
    assert(c.foldClientH <= 50, `short card folded: at most two lines (${c.foldClientH})`);
    for (const want of ANSWERS) {
      assert(c.presses.includes(want), `short card folded: the answer ${want} is drawn`);
    }

    const beforeHash = await page.evaluate(() => location.hash);
    const answers = [];
    const answered = req => {
      if (req.method() === "POST" && /\/api\/(?:cflow2\/approve|sessions\/)/.test(req.url())) {
        answers.push(req.url());
      }
    };
    page.on("request", answered);
    await page.getByRole("button", { name: "Delete notification", exact: true }).focus();
    await page.keyboard.press("Enter");
    await settle();
    assert.equal(await card(), null, "Delete removes the folded card");
    await page.evaluate(rec => applyRunGate([rec], []), SHORT_ASK);
    assert.equal(await card(), null, "the feed does not restore a deleted card");
    assert.equal(await page.evaluate(() => location.hash), beforeHash,
      "Delete does not open the session");
    assert.deepEqual(answers, [], "Delete posts no gate answer or session action");
    assert.equal(await page.evaluate(() => gateWaitingCount()), 0,
      "Delete removes the waiting count");
    page.off("request", answered);

    // 4. born hidden: the panel was open when the request arrived, and its
    //    card was put back with "Show card" — folded when the strip shows it.
    await load();
    await page.evaluate(() => noticePanelToggle(true));
    await page.evaluate(rec => applyRunGate([rec], []), LONG_ASK);
    await settle();
    await page.evaluate(() => gateUnhide("ask", "ask-fold-1"));
    await settle();
    await page.evaluate(() => noticePanelToggle(false));
    await settle();
    c = await card();
    assert(c, "the born-hidden card is up after the panel closes");
    assert(/(?:^|\s)folded(?:\s|$)/.test(c.classes),
      `classified when the strip became visible: ${c.classes}`);
    for (const want of ANSWERS) {
      assert(c.presses.includes(want), `born-hidden: the answer ${want} is drawn`);
    }

    // 5. the notification history window folds the same way: a long history
    //    row is foldable and folded by default — head up, body a clamped
    //    preview — and the row's own toggle expands it.
    await load();
    await page.evaluate(() => {
      window.claunchNotices.record({
        id: "hist-fold-1", kind: "notice", title: "a notice with a page of detail",
        sub: Array.from(
          { length: 24 },
          (_, i) => `detail line ${i + 1}: ` + "content that runs on. ".repeat(6),
        ).join("\n"),
      });
      noticePanelToggle(true);
      // The panel opens on In-order (claunch-u7mcb B), which draws the same
      // history rows; the tab is pinned so the row looked up is the one this
      // check is about and not one that arrives with a later poll.
      noticePanelTabSet("inorder");
    });
    await settle();
    const hrow = () => page.evaluate(() => {
      const node = document.querySelector("#notice-panel-body .notice-row");
      if (!node) return null;
      const shown = (el) => !!el && el.getClientRects().length > 0;
      const fold = node.querySelector(":scope > .notice-fold");
      const toggle = node.querySelector(":scope > .notice-fold-toggle");
      return {
        classes: node.className,
        headShown: shown(node.querySelector(":scope > .notice-row-head")),
        foldPresent: !!fold,
        foldShown: shown(fold),
        foldClientH: fold ? fold.getBoundingClientRect().height : null,
        foldScrollH: fold ? fold.scrollHeight : null,
        toggle: toggle && shown(toggle) ? toggle.textContent.trim() : null,
      };
    });
    let h = await hrow();
    assert(h, "the history row is drawn");
    assert(/(?:^|\s)foldable(?:\s|$)/.test(h.classes), `history row foldable by default: ${h.classes}`);
    assert(/(?:^|\s)folded(?:\s|$)/.test(h.classes), `history row folded by default: ${h.classes}`);
    assert(h.headShown, "history row folded: the head stays up");
    assert(h.foldPresent && h.foldShown,
      "history row folded: a five-line preview of the body stays up");
    assert(h.foldScrollH > h.foldClientH + 1,
      `history row folded: the preview is clamped (shows ${h.foldClientH}px of ${h.foldScrollH}px)`);
    assert(h.toggle === "▸ more", `history row folded: the toggle offers more (${h.toggle})`);

    await page.click("#notice-panel-body .notice-row > .notice-fold-toggle");
    await settle();
    h = await hrow();
    assert(!/(?:^|\s)folded(?:\s|$)/.test(h.classes), "history row toggle: the row opens");
    assert(h.foldShown && !(h.foldScrollH > h.foldClientH + 1),
      "history row toggle: the body is back");
    assert(h.toggle === "▾ less", `history row toggle: the label flips (${h.toggle})`);

    // 6. the point of the round (user, 2026-11-19): the three card controls
    //    stand at the SAME height on a card whose body is a page and on one
    //    whose body is a sentence. Before claunch-0uwor all three rode the
    //    answers row under the body, so the long card put them hundreds of
    //    pixels below where the short card put them.
    //
    //    The two cards are measured one strip at a time: from its second card
    //    the strip shows edges, not whole cards (noticestack's rule), and an
    //    edge would give a body-length comparison nothing to compare.
    const controlOffsets = async (rec) => {
      await load();
      await page.evaluate((r) => applyRunGate([r], []), rec);
      await settle();
      return page.evaluate(() => {
        const node = document.querySelector("#notices > .run-gate");
        const base = node.getBoundingClientRect().top;
        const dock = node.querySelector(":scope > .notice-controls");
        const title = node.querySelector(":scope > .notice-title");
        const at = (b) => (b ? Math.round(b.getBoundingClientRect().top - base) : null);
        return {
          height: Math.round(node.getBoundingClientRect().height),
          dock: at(dock),
          inDock: dock ? [...dock.querySelectorAll("button")]
            .map(b => Math.round(b.getBoundingClientRect().top - base)) : null,
          // claunch-0uwor.1: the row is left-aligned (user, 2026-11-19
          // 「카드의 왼쪽 정렬로 변경해줘」), so the first press starts where
          // the title starts and the card's right edge stays free. Both
          // numbers are needed: the title's own left inset is the card's
          // padding (8px around + 3px left border = 14px), so comparing
          // against 0 would pin the padding, not the alignment.
          titleLeft: title ? Math.round(title.getBoundingClientRect().left
            - node.getBoundingClientRect().left) : null,
          firstLeft: dock ? Math.round(dock.querySelector("button").getBoundingClientRect().left
            - node.getBoundingClientRect().left) : null,
          lastRightGap: dock ? Math.round(node.getBoundingClientRect().right
            - [...dock.querySelectorAll("button")].pop().getBoundingClientRect().right) : null,
        };
      });
    };
    const longAt = await controlOffsets(LONG_ASK);
    const shortAt = await controlOffsets(SHORT_ASK);
    assert(shortAt.height !== longAt.height,
      `the two cards differ in body length, or this measures nothing (${longAt.height} vs ${shortAt.height})`);
    // The row carries Hide alone now (claunch-u7mcb A): the toggle is the
    // header's switch and the send-to-back press is gone. What the check
    // pins is that the one press that IS the card's own stands at the same
    // height whatever the body length.
    assert(longAt.inDock && longAt.inDock.length === 1,
      `the long card's control is in the row (${JSON.stringify(longAt.inDock)})`);
    assert(shortAt.inDock && shortAt.inDock.length === 1,
      `the short card's control is in the row (${JSON.stringify(shortAt.inDock)})`);
    assert.deepEqual(shortAt.inDock, longAt.inDock,
      `Hide stands at the same height on both cards (${JSON.stringify([longAt, shortAt])})`);

    // 7. claunch-0uwor.1: the row is left-aligned, so the three presses start
    //    where the title starts and the card's right side stays free. Measured
    //    for real: at 1440px the strip card is 340px wide, its padding puts
    //    the title at 14px, and the three presses end 167px short of the right
    //    edge when left-aligned — right-aligned they start at 148px instead
    //    and end 33px short. Reverting `justify-content` to flex-end moves the
    //    first press off the title's left edge and turns these red.
    for (const [name, at] of [["long", longAt], ["short", shortAt]]) {
      assert(at.firstLeft !== null && at.titleLeft !== null && at.lastRightGap !== null,
        `the ${name} card's dock is measurable (${JSON.stringify(at)})`);
      assert.equal(at.firstLeft, at.titleLeft,
        `the ${name} card's first control starts on the title's left edge (${at.firstLeft} vs ${at.titleLeft})`);
      assert(at.lastRightGap > at.firstLeft + 60,
        `the ${name} card's row leaves its right side free (left ${at.firstLeft}px, right ${at.lastRightGap}px)`);
    }

    assert.deepEqual(errors, [], "no page errors");
    console.log("noticefold_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
