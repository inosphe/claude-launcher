/* On a phone a folded corner card is two rows (claunch-8czp7.4): row one is
   the title on one line (cut with an ellipsis), row two the answer presses
   and the fold toggle. The body, +5 min, Hide, Remind and the age line are
   put away with the fold and the toggle brings every one of them back. The
   reader's screenshot was a daemon restart card that took about half of a
   390px screen: title, session line, a four-line reason, two PTY host lines,
   the buttons, the Remind row and the age line.

   Pinned here, in a real browser against the shipped stylesheet and app.js,
   at 390×844 unless said otherwise:
   1. the restart card (long reason, +5 min, Hide, Remind) opens folded to two
      rows: only the title and the actions row are drawn, the title is one
      line, the actions row shows Approve, "+ profiling" and Reject and the
      toggle on one line, and the card is no taller than two rows. The
      profiled approval draws the short "+ profiling" only here — folded on
      the phone — and keeps "Approve, with profiling" as its name
      (claunch-8czp7.11); at 390, 375 and 360 the row does not overflow and
      the toggle covers no answer;
   2. the toggle opens it: the reason, +5 min, Hide, the three waits, the
      whole "Approve, with profiling" label and the age line are all drawn; a second press folds it back to two rows;
   3. a card with many answers and a long title stays two rows: the answers
      do not wrap (they scroll sideways), the title is cut with an ellipsis,
      and the toggle stays inside the card;
   4. a short card (no body) still folds its aside presses away;
   5. a plain notice (title and sub, no actions row) folds to its title and
      the toggle;
   6. at 1440px nothing of this applies: the long card keeps the five-line
      preview fold of claunch-qf41a.1, the short card is not folded, and a
      title-only notice with a long title is not folded; the collapsed
      restart card keeps the whole profiled-approval label;
   7. a title-only notice (no sub, no actions row) whose title does not fit
      one line folds to the title on one line and the toggle — two rows; the
      toggle shows the whole title and the age line (claunch-8czp7.8: it was
      three rows, the title wrapped and the age line under it);
   8. a title-only notice whose title fits one line is not folded and stays
      within two rows (the title and the age line).
   Cards are dealt after `booted` (CLAUDE.md, browser harness section): a
   card raised while the page loads goes to the history only. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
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
      page.on("pageerror", e => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.waitForFunction(() => typeof applyRunGate === "function" && !!document.getElementById("notices"));
      await page.waitForFunction(() => booted === true);
      await page.evaluate(() => { window.runGateFeed = () => {}; });
    };
    const settle = () => page.evaluate(() => new Promise(done => {
      let n = 3; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    // What a card draws, read off its layout: which top-level children are on
    // screen, how many lines the title and the actions row take, and which
    // presses can be seen.
    const measure = (sel) => page.evaluate((sel) => {
      const node = document.querySelector(sel);
      if (!node) return null;
      const shown = (el) => !!el && el.getClientRects().length > 0
        && getComputedStyle(el).visibility !== "hidden";
      const box = node.getBoundingClientRect();
      const title = node.querySelector(":scope > .notice-title");
      const actions = node.querySelector(":scope > .gate-actions");
      const toggle = node.querySelector(".notice-fold-toggle");
      const lineH = title ? parseFloat(getComputedStyle(title).lineHeight)
        || parseFloat(getComputedStyle(title).fontSize) * 1.3 : 0;
      const visibleButtons = actions ? [...actions.querySelectorAll("button")].filter(shown) : [];
      // The label a press draws: a press whose face is the stylesheet's
      // shorter one (the profiled approval on a folded phone card,
      // claunch-8czp7.11) draws its ::after text, and every other press
      // draws its own text.
      const drawn = (b) => {
        const after = getComputedStyle(b, "::after").content;
        return /^".*"$/.test(after) ? after.slice(1, -1) : b.textContent.trim();
      };
      const presses = visibleButtons.filter(b => !b.classList.contains("notice-fold-toggle"));
      const aRect = actions && shown(actions) ? actions.getBoundingClientRect() : null;
      const pRects = presses.map(b => b.getBoundingClientRect());
      const tops = new Set(visibleButtons.map(b => Math.round(b.getBoundingClientRect().top)));
      const tRect = toggle && shown(toggle) ? toggle.getBoundingClientRect() : null;
      const close = node.querySelector(":scope > .notice-close");
      const controls = node.querySelector(":scope > .notice-controls");
      const controlsShown = shown(controls);
      const closeRect = close && shown(close) ? close.getBoundingClientRect() : null;
      // The strip's own clamp (style.css, the fold-two-row block): a folded
      // card keeps up to two lines of its body, measured in the box's own
      // em so the number is lines whatever the browser's default leading is.
      const fold = node.querySelector(":scope > .notice-fold");
      const foldShown = shown(fold);
      const foldLineH = fold ? parseFloat(getComputedStyle(fold).fontSize) * 1.55 : 0;
      return {
        classes: node.className,
        height: box.height,
        shownChildren: [...node.children].filter(shown).map(c => c.className.split(" ")[0]),
        titleH: title ? title.getBoundingClientRect().height : 0,
        titleLineH: lineH,
        titleCut: title ? title.scrollWidth > title.clientWidth : false,
        actionsH: actions && shown(actions) ? actions.getBoundingClientRect().height : 0,
        buttonH: visibleButtons.length ? Math.max(...visibleButtons.map(b => b.getBoundingClientRect().height)) : 0,
        buttonRows: tops.size,
        presses: presses.map(drawn),
        pressNames: presses.map(b => b.getAttribute("aria-label") || b.textContent.trim()),
        // Whether the row fits: what it would scroll sideways by, any press
        // cut by the row's right edge, and any press the sticky toggle sits
        // on (claunch-8czp7.11: at 375 and 360 it covered Reject).
        rowOverflow: aRect ? actions.scrollWidth - actions.clientWidth : 0,
        pressesInside: aRect ? pRects.every(r => r.right <= aRect.right + 0.5) : false,
        // Whether any answer press is actually under the toggle. Both axes
        // count since claunch-0uwor: the toggle moved to the card's fixed
        // controls row, so a horizontal overlap alone is two presses on two
        // different rows, not one covering the other.
        toggleCovers: tRect ? pRects.filter(r => r.right > tRect.left + 0.5
          && r.left < tRect.right - 0.5 && r.bottom > tRect.top + 0.5
          && r.top < tRect.bottom - 0.5).length : 0,
        toggle: tRect ? toggle.textContent.trim() : null,
        toggleInside: tRect ? tRect.left >= box.left - 1 && tRect.right <= box.right + 1 : false,
        closeInside: closeRect ? closeRect.left >= box.left - 1
          && closeRect.right <= box.right + 1 && closeRect.top >= box.top - 1 : false,
        text: node.innerText,
        controlsShown,
        controlsPresses: controls ? [...controls.querySelectorAll("button")].filter(shown)
          .map(b => b.textContent.trim()) : null,
        controlsTop: controlsShown
          ? Math.round(controls.getBoundingClientRect().top - node.getBoundingClientRect().top) : null,
        controlsH: controlsShown ? controls.getBoundingClientRect().height : 0,
        // The three card presses read from wherever they now stand, so the
        // assertions below name a press rather than a container
        // (claunch-0uwor moved them to the card's fixed controls row).
        hideTop: (() => {
          const b = node.querySelector(".gate-hide");
          return b && shown(b) ? Math.round(b.getBoundingClientRect().top - node.getBoundingClientRect().top) : null;
        })(),
        backTop: (() => {
          const b = node.querySelector(".notice-back");
          return b && shown(b) ? Math.round(b.getBoundingClientRect().top - node.getBoundingClientRect().top) : null;
        })(),
        toggleTop: tRect ? Math.round(tRect.top - node.getBoundingClientRect().top) : null,
        titleTop: title && shown(title)
          ? Math.round(title.getBoundingClientRect().top - node.getBoundingClientRect().top) : null,
        whenShown: shown(node.querySelector(":scope > .notice-when")),
        foldShown,
        foldLineH,
        foldH: foldShown ? fold.getBoundingClientRect().height : 0,
        foldLines: foldShown && foldLineH ? fold.getBoundingClientRect().height / foldLineH : 0,
        foldScrollH: fold ? fold.scrollHeight : 0,
      };
    }, sel);
    // Two rows: the title line and one row of buttons, plus the card's own
    // padding and borders and the actions row's top margin.
    const twoRowsMax = (m) => m.titleLineH * 1.5 + m.buttonH + 6 + 2 * 8 + 2 + 4;
    // The collapsed card is those two rows plus what the card now also
    // carries: the fixed controls row at its top (claunch-0uwor — the reader
    // asked for the toggle, back and Hide to stop moving, and accepted the
    // extra line that costs on a phone), and the body preview it keeps (none
    // when the card has no body to preview).
    const collapsedMax = (m) => twoRowsMax(m) + (m.controlsH || 0) + 4
      + (m.foldShown ? m.foldLineH * 2 + 1 : 0);
    const clickToggle = async (sel) => {
      await page.evaluate((sel) => document.querySelector(`${sel} .notice-fold-toggle`).click(), sel);
      await settle();
    };

    // 1. the restart card, folded to two rows.
    await load(390, 844);
    // The kind's first answer lists nothing, so the request that follows is
    // a new arrival (claunch-0a5nk.1.1: the first answer is kept quiet).
    await page.evaluate(() => refreshRestartGate());
    restartOn = true;
    await page.evaluate(() => refreshRestartGate());
    await page.waitForSelector("#notices > .notice.gate");
    await settle();
    const R = "#notices > .notice.gate";
    let m = await measure(R);
    assert.match(m.classes, /\bfold-two-row\b/, `restart: marked two-row (${m.classes})`);
    assert.match(m.classes, /\bfolded\b/, "restart: folded by default");
    assert.deepEqual(m.shownChildren, ["notice-close", "notice-controls", "notice-title", "notice-fold", "gate-actions"],
      "restart folded: Delete, the controls row, the title, the body preview and the actions row are drawn");
    // claunch-0uwor: the three card presses stand on the controls row at the
    // card's top, drawn while the card is folded, and they all sit at the
    // same offset — the point of the request.
    assert.equal(m.controlsPresses && m.controlsPresses.join(","), "▸ more,▾ back,Hide",
      `restart folded: the controls row is ▸ more, ▾ back, Hide (${m.controlsPresses})`);
    assert.equal(m.toggleTop, m.controlsTop, `restart folded: the toggle is on the controls row (${m.toggleTop} vs ${m.controlsTop})`);
    assert.equal(m.backTop, m.controlsTop, `restart folded: back is on the controls row (${m.backTop})`);
    assert.equal(m.hideTop, m.controlsTop, `restart folded: Hide is on the controls row (${m.hideTop})`);
    assert.ok(m.controlsTop < m.titleTop,
      `restart folded: the controls row is above the title (${m.controlsTop} vs ${m.titleTop})`);
    assert.ok(m.closeInside, "restart folded: Delete is reachable inside the card");
    assert.ok(m.titleH <= m.titleLineH * 1.5, `restart folded: the title is one line (${m.titleH} vs ${m.titleLineH})`);
    assert.equal(m.buttonRows, 1, "restart folded: the presses are one row");
    // The answers only: the profiling approval is an answer too (claunch-1owdq
    // added it to this card after this harness was written, and the ordinary
    // and profiled approvals both draw). Hide, the waits and Remind do not.
    // On the phone the folded profiled approval draws "+ profiling"
    // (claunch-8czp7.11, th-b54b81) so the three answers and the toggle fit
    // one row; its name stays the whole sentence.
    assert.deepEqual(m.presses, ["Approve", "+ profiling", "Reject"],
      `restart folded: the answers only (${m.presses})`);
    assert.deepEqual(m.pressNames, ["Approve", "Approve, with profiling", "Reject"],
      `restart folded: the presses keep their names (${m.pressNames})`);
    assert.equal(m.toggle, "▸ more", "restart folded: the toggle is on the row");
    assert.ok(m.toggleInside, "restart folded: the toggle is inside the card");
    assert.ok(m.foldShown, "restart folded: the reason is previewed, not put away");
    assert.ok(m.foldLines > 1.5 && m.foldLines <= 2.05,
      `restart folded: the preview is two lines (${m.foldLines})`);
    assert.ok(m.foldScrollH > m.foldH,
      `restart folded: the rest of the reason waits behind the toggle (${m.foldH} of ${m.foldScrollH})`);
    assert.ok(m.height <= collapsedMax(m), `restart folded: two rows and the preview (${m.height} <= ${collapsedMax(m)})`);
    assert.ok(!m.whenShown, "restart folded: the age line is put away");

    // 1a. the folded row fits the phone widths (claunch-8czp7.11): the three
    //     answers and the toggle on one row, nothing scrolled out of the row,
    //     and the toggle on none of the answers.
    for (const width of [390, 375, 360]) {
      await page.setViewportSize({ width, height: 844 });
      await settle();
      const f = await measure(R);
      assert.match(f.classes, /\bfolded\b/, `restart at ${width}: folded`);
      assert.deepEqual(f.presses, ["Approve", "+ profiling", "Reject"],
        `restart at ${width}: the three answers are drawn (${f.presses})`);
      assert.equal(f.buttonRows, 1, `restart at ${width}: the presses are one row`);
      assert.ok(f.rowOverflow <= 0, `restart at ${width}: the row does not overflow (${f.rowOverflow}px)`);
      assert.ok(f.pressesInside, `restart at ${width}: every answer is inside the row`);
      assert.equal(f.toggleCovers, 0, `restart at ${width}: the toggle covers no answer`);
      assert.ok(f.toggleInside, `restart at ${width}: the toggle is inside the card`);
      // claunch-0uwor: on the narrowest phone the controls row still fits
      // the card — the three presses wrap inside it rather than run past the
      // card's right edge, and every one of them is drawn.
      assert.equal(f.controlsPresses && f.controlsPresses.length, 3,
        `restart at ${width}: all three controls are drawn (${f.controlsPresses})`);
      const dockFits = await page.evaluate((sel) => {
        const node = document.querySelector(sel);
        const dock = node.querySelector(":scope > .notice-controls");
        const b = node.getBoundingClientRect();
        return [...dock.querySelectorAll("button")]
          .every(x => { const r = x.getBoundingClientRect();
            return r.left >= b.left - 1 && r.right <= b.right + 1; });
      }, R);
      assert.ok(dockFits, `restart at ${width}: every control is inside the card`);
    }
    await page.setViewportSize({ width: 390, height: 844 });
    await settle();

    // 2. the toggle opens the card and folds it back.
    await clickToggle(R);
    m = await measure(R);
    assert.ok(!/\bfolded\b/.test(m.classes), "restart open: not folded");
    assert.ok(m.text.includes("reason: apply the new build"), "restart open: the reason is drawn");
    assert.ok(m.text.includes("auto-approves in"), "restart open: the session line is drawn");
    for (const label of ["Approve", "Approve, with profiling", "+5 min", "Reject", "1h", "6h", "24h"]) {
      assert.ok(m.presses.includes(label), `restart open: ${label} is drawn (${m.presses})`);
    }
    assert.ok(m.whenShown, "restart open: the age line is drawn");
    assert.equal(m.toggle, "▾ less", "restart open: the toggle reads less");
    await clickToggle(R);
    m = await measure(R);
    assert.match(m.classes, /\bfolded\b/, "restart: folded again by a second press");
    assert.ok(m.height <= collapsedMax(m), `restart refolded: two rows and the preview (${m.height})`);

    // 3. many answers and a long title: still two rows.
    await load(390, 844);
    await page.evaluate(rec => applyRunGate([rec], []), MANY_ASK);
    await settle();
    const G = "#notices > .run-gate";
    m = await measure(G);
    assert.match(m.classes, /\bfold-two-row\b/, `many: marked two-row (${m.classes})`);
    assert.match(m.classes, /\bfolded\b/, `many: folded (${m.classes})`);
    assert.deepEqual(m.shownChildren, ["notice-close", "notice-controls", "notice-title", "notice-fold", "gate-actions"],
      "many folded: Delete, the controls row, title, preview and actions");
    assert.ok(m.closeInside, "many folded: Delete is reachable inside the card");
    assert.ok(m.titleH <= m.titleLineH * 1.5, `many folded: the title is one line (${m.titleH})`);
    assert.ok(m.titleCut, "many folded: the long title is cut");
    assert.equal(m.buttonRows, 1, "many folded: the seven answers do not wrap");
    assert.ok(m.toggleInside, "many folded: the toggle stays inside the card");
    assert.ok(m.foldLines > 1.5 && m.foldLines <= 2.05,
      `many folded: the preview is two lines (${m.foldLines})`);
    assert.ok(m.height <= collapsedMax(m), `many folded: two rows and the preview (${m.height} <= ${collapsedMax(m)})`);
    await clickToggle(G);
    m = await measure(G);
    assert.ok(m.text.includes("회차 정리가 끝났다"), "many open: the body is drawn");
    // Hide moved to the fixed controls row (claunch-0uwor); the waits stay
    // on the answers row.
    for (const label of ["1h", "6h", "24h"]) {
      assert.ok(m.presses.includes(label), `many open: ${label} is drawn`);
    }
    assert.ok((m.controlsPresses || []).includes("Hide"), `many open: Hide is drawn (${m.controlsPresses})`);

    // 4. a short card still folds its aside presses away.
    await load(390, 844);
    await page.evaluate(rec => applyRunGate([rec], []), SHORT_ASK);
    await settle();
    m = await measure(G);
    assert.match(m.classes, /\bfolded\b/, `short: folded (${m.classes})`);
    assert.deepEqual(m.presses, ["end", "hold"], "short folded: the answers only");
    // Its body is one line, so the preview is one line and still clamped.
    assert.ok(m.foldShown && m.foldLines <= 2.05,
      `short folded: its one-line body is previewed (${m.foldLines})`);
    assert.ok(m.height <= collapsedMax(m), `short folded: two rows and the preview (${m.height})`);
    await clickToggle(G);
    m = await measure(G);
    assert.ok((m.controlsPresses || []).includes("Hide"), "short open: Hide is drawn");
    await clickToggle(G);
    const beforeDelete = page.url();
    const answers = [];
    const onRequest = req => {
      if (req.method() === "POST" && /\/api\/(?:cflow2\/approve|sessions\/)/.test(req.url())) {
        answers.push(req.url());
      }
    };
    page.on("request", onRequest);
    await page.getByRole("button", { name: "Delete notification", exact: true }).tap();
    await settle();
    assert.equal(await measure(G), null, "a phone tap deletes the folded gate card");
    assert.equal(page.url(), beforeDelete, "Delete does not open the session on a phone");
    assert.deepEqual(answers, [], "Delete posts no gate answer or session action on a phone");
    assert.equal(await page.evaluate(() => gateWaitingCount()), 0, "Delete removes its waiting count");
    page.off("request", onRequest);

    // 5. a plain notice: title, then the toggle.
    await load(390, 844);
    await page.evaluate(() => notify("a long notice title that does not fit on one line of a phone card",
      "first line of the sub\nsecond line of the sub\nthird line", { sticky: true, key: "plain" }));
    await settle();
    const P = "#notices > .notice";
    m = await measure(P);
    assert.match(m.classes, /\bfolded\b/, `plain: folded (${m.classes})`);
    // A plain notice's sub is its body, so the fold keeps two lines of it.
    // A plain notice's sub is its body, so the fold keeps it — the sub is
    // smaller text than a card's markdown body, so it is measured against the
    // clamp (two lines of the box's own em), not against the sub's own lines.
    assert.ok(m.foldShown && m.foldH <= m.foldLineH * 2 + 1,
      `plain folded: the sub is previewed inside the two-line clamp (${m.foldH})`);
    assert.ok(m.text.includes("first line of the sub"), "plain folded: the preview is the sub itself");
    assert.ok(m.titleH <= m.titleLineH * 1.5, "plain folded: the title is one line");
    assert.ok(m.height <= m.titleLineH * 1.5 + 30 + 2 * 8 + 4 + m.foldLineH * 2 + 1,
      `plain folded: title, toggle and the preview (${m.height})`);
    await clickToggle(P);
    m = await measure(P);
    assert.ok(m.text.includes("first line of the sub"), "plain open: the sub is drawn");

    // 7. a title-only notice with a long title folds to two rows.
    const LONG_TITLE = "session s7149 finished its round and asks for the landing of claunch-8czp7.8";
    await load(390, 844);
    await page.evaluate(t => notify(t, "", { sticky: true, key: "titleonly" }), LONG_TITLE);
    await settle();
    m = await measure(P);
    assert.match(m.classes, /\bfold-two-row\b/, `title-only: marked two-row (${m.classes})`);
    assert.match(m.classes, /\bfolded\b/, `title-only: folded (${m.classes})`);
    assert.ok(m.titleH <= m.titleLineH * 1.5, `title-only folded: the title is one line (${m.titleH} vs ${m.titleLineH})`);
    assert.ok(m.titleCut, "title-only folded: the long title is cut");
    assert.ok(!m.whenShown, "title-only folded: the age line is put away");
    assert.equal(m.toggle, "▸ more", "title-only folded: the toggle is drawn");
    assert.ok(m.toggleInside, "title-only folded: the toggle is inside the card");
    assert.ok(m.height <= m.titleLineH * 1.5 + 30 + 2 * 8 + 4, `title-only folded: two rows tall (${m.height})`);
    await clickToggle(P);
    m = await measure(P);
    assert.ok(!/\bfolded\b/.test(m.classes), "title-only open: not folded");
    assert.ok(!m.titleCut, "title-only open: the title is not cut");
    assert.ok(m.text.includes(LONG_TITLE), "title-only open: the whole title is drawn");
    assert.ok(m.whenShown, "title-only open: the age line is drawn");
    assert.equal(m.toggle, "▾ less", "title-only open: the toggle reads less");
    await clickToggle(P);
    m = await measure(P);
    assert.match(m.classes, /\bfolded\b/, "title-only: folded again by a second press");

    // 8. a title-only notice that fits one line folds too (user,
    //    2026-11-12: the floating card opens collapsed, whatever its
    //    content). What it still shows while folded is its title and its
    //    toggle, and the age line comes back with the toggle. Before that
    //    request the phone rule left such a card unfolded, because there was
    //    nothing too tall to fold.
    await load(390, 844);
    await page.evaluate(() => notify("round landed", "", { sticky: true, key: "titleshort" }));
    await settle();
    m = await measure(P);
    assert.match(m.classes, /\bfolded\b/, `short title-only: folded (${m.classes})`);
    assert.equal(m.toggle, "▸ more", "short title-only: the toggle is drawn");
    assert.ok(m.titleH <= m.titleLineH * 1.5, "short title-only folded: the title is one line");
    assert.ok(!m.whenShown, "short title-only folded: the age line is put away");
    // Two rows: the title and the toggle, which on a card with no actions
    // row is a press of its own under the title.
    assert.ok(m.height <= m.titleLineH * 1.5 + m.buttonH + 2 * 8 + 2 + 12,
      `short title-only folded: two rows tall (${m.height})`);
    await clickToggle(P);
    m = await measure(P);
    assert.ok(!/\bfolded\b/.test(m.classes), "short title-only open: not folded");
    assert.ok(m.whenShown, "short title-only open: the age line is drawn");
    assert.ok(m.titleH <= m.titleLineH * 1.5, "short title-only open: the title is still one line");

    // 6. desktop takes the same collapsed mode (user, 2026-11-12: the
    //    floating card opens collapsed the way the notification window's
    //    rows do). The rule that used to stop at 600px now holds at 1440px
    //    too, and the height-threshold fold (claunch-qf41a's five-line
    //    preview) does not stack under it: a strip card has ONE fold.
    await load(1440, 900);
    await page.evaluate(t => notify(t, "", { sticky: true, key: "titleonly" }), LONG_TITLE);
    await settle();
    m = await measure(P);
    assert.match(m.classes, /\bfold-two-row\b/, `desktop: marked two-row (${m.classes})`);
    assert.match(m.classes, /\bfolded\b/, `desktop: a title-only notice opens collapsed (${m.classes})`);
    assert.ok(m.titleCut, "desktop collapsed: the long title is cut");
    assert.equal(m.toggle, "▸ more", "desktop collapsed: the toggle is drawn");
    await page.evaluate(() => dismissNotice("titleonly"));
    await page.evaluate(rec => applyRunGate([rec], []), MANY_ASK);
    await settle();
    m = await measure(G);
    assert.match(m.classes, /\bfold-two-row\b/, `desktop: two-row (${m.classes})`);
    assert.match(m.classes, /\bfolded\b/, `desktop: the long card opens collapsed (${m.classes})`);
    // claunch-0uwor: Hide is on the fixed controls row and stays drawn while
    // folded; the reminder waits are still behind the fold.
    assert.ok((m.controlsPresses || []).includes("Hide"),
      `desktop collapsed: Hide is on the controls row (${m.controlsPresses})`);
    assert.ok(!m.presses.includes("Hide") && !m.presses.includes("1h"),
      `desktop collapsed: the waits are behind the fold (${m.presses})`);
    for (const want of ["end", "hold"]) {
      assert.ok(m.presses.includes(want), `desktop collapsed: the answer ${want} is drawn`);
    }
    assert.ok(m.foldShown && m.foldLines > 1.5 && m.foldLines <= 2.05,
      `desktop collapsed: the body is previewed in two lines (${m.foldLines})`);
    await clickToggle(G);
    m = await measure(G);
    assert.ok((m.controlsPresses || []).includes("Hide"), "desktop open: Hide is drawn");
    assert.ok(m.text.includes("회차 정리가 끝났다"), "desktop open: the body is drawn");
    await clickToggle(G);
    await settle();
    m = await measure(G);
    assert.match(m.classes, /\bfolded\b/, "desktop: folded again by a second press");
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate(rec => applyRunGate([rec], []), SHORT_ASK);
    await settle();
    m = await measure(G);
    assert.match(m.classes, /\bfolded\b/, `desktop: a short card opens collapsed too (${m.classes})`);
    assert.ok(m.height <= collapsedMax(m), `desktop collapsed: two rows and the preview (${m.height})`);
    // The short face is the phone's: the desktop's collapsed restart card
    // keeps the whole label (claunch-8czp7.11).
    await page.evaluate(() => applyRunGate([], []));
    await page.evaluate(() => refreshRestartGate());
    restartOn = true;
    await page.evaluate(() => refreshRestartGate());
    await page.waitForSelector(R);
    await settle();
    m = await measure(R);
    assert.match(m.classes, /\bfolded\b/, `desktop: the restart card opens collapsed (${m.classes})`);
    assert.deepEqual(m.presses, ["Approve", "Approve, with profiling", "Reject"],
      `desktop collapsed: the profiled approval keeps its label (${m.presses})`);

    assert.deepEqual(errors, [], "no page errors");
    console.log("noticephonefold_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
