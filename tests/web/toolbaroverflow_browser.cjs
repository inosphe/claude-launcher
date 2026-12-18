/* The session header gives up space in three ordered stages (claunch-xbhbg).

   `toolbar.js` used to keep every label while moving controls into the `⋯`
   menu, and once more than half had left it turned the whole row into glyphs
   at once. That flip was hundreds of pixels wide, so one pixel of column
   changed the whole bar, and a put-back pass then brought narrow controls
   back out of the menu, so which controls were where did not follow the
   width in any order (claunch-8ntfx's rule, replaced at the user's request).

   The rule held here, on the real header markup, style.css and toolbar.js:

     1. squeeze: the gap and the buttons' side padding shrink first, by the
        missing width;
     2. iconify: then one control at a time, in MINIMIZE_ORDER, becomes a glyph;
     3. overflow: only once no control is left to iconify do controls go into
        the menu, in the same order.

   So as the column narrows a pixel at a time, no control ever gets wider,
   the glyph set and the menu set only grow, the menu is empty while any
   control could still turn into a glyph, and a step changes at most one
   control's state (the step that brings up `⋯` itself excepted: the button
   takes its own width). And a lit control that went into the menu lights the
   menu's button, since it cannot be seen where it is. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
// The header is <template> markup now (a canvas tile mounts a second copy of
// it, session-header.js); headerMarkup() is the same element the session
// screen ends up with, and slicing index.html here would carry `</template>`.
const { headerMarkup } = require("./header_fixture.cjs");
const header = headerMarkup(html);

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    const open = async () => {
      // Wider than the sweep's start width: the sweep drives #layout's own
      // width, but the header inside it cannot be measured wider than the
      // page, so a viewport narrower than FROM would clamp every reading.
      const page = await browser.newPage({ viewport: { width: 3600, height: 900 } });
      page.on("pageerror", e => errors.push(String(e)));
      await page.setContent(`<div id="layout">${header}</div>`);
      await page.addStyleTag({ path: path.join(root, "style.css") });
      await page.addStyleTag({ content: "#layout { display:block; position:relative; width:100%; }" });
      await page.evaluate(() => {
        document.getElementById("term-header").classList.remove("hidden");
        for (const [id, text] of Object.entries({
          "term-title": "s5860", "term-status": "busy",
          "term-timer": "Ⅱ role reminder in 7:12", "term-timer-skip": "⏭",
          "term-hold": "delivery: would queue — busy", "term-zoom-level": "13px",
        })) {
          const el = document.getElementById(id);
          if (!el) continue;
          el.textContent = text;
          el.classList.remove("hidden");
        }
        // The landing strip's children are row items of their own (the strip
        // is `display: contents`, toolbar.js FLATTEN), and a leader with a
        // landing in flight and a queue waiting on it is exactly the case
        // the row is crowded in.
        //
        // `#term-landing` MUST be shown here, and this is the reason: this
        // harness's `shown()` filter SKIPS any control whose computed display
        // is `none`, so a control left hidden is silently absent from every
        // placement assertion below. That is how this harness was green for
        // a whole commit without ever having measured the strip -- the strip
        // was `display: none` because its child was hidden, so `ORDER` never
        // met it. Hiding any control here re-opens the same hole: the check
        // goes green and measures nothing. (claunch-mlarx.1)
        const landing = document.getElementById("term-landing");
        if (landing) {
          landing.classList.remove("hidden");
          const s = landing.querySelector("summary");
          if (s) s.textContent = "착지 대기 2/4 · 처리 시작 예상 2–5분";
        }
        // The failed-run badge, for the same reason (claunch-mlarx.1.2): it is
        // ROW_PINNED in toolbar.js and has no glyph, and while it stayed
        // `hidden` here no assertion below ever met it. The markup is what
        // app.js renderTermFatal writes.
        const fatal = document.getElementById("term-fatal");
        if (fatal) {
          fatal.innerHTML = '<span class="fatal-text">fatal: run start failed (improv-worker-v2)</span>'
            + '<button type="button" class="fatal-dismiss">×</button>';
          fatal.classList.remove("hidden");
        }
        // The leader's queue pair, for the same reason (claunch-mlarx.1.3):
        // #1380 moved it into the strip and this harness never showed it, so
        // the fitter's missing reach went unmeasured. The line's markup is
        // what app.js renderTermLandingQ writes.
        const queueBtn = document.getElementById("term-landingqbtn");
        if (queueBtn) { queueBtn.textContent = "landing 5 ▾"; queueBtn.classList.remove("hidden"); }
        const queue = document.getElementById("term-landingq");
        if (queue) {
          queue.innerHTML = '<div class="lq-line"><span class="lq-count">5 requests</span>'
            + '<span class="lq-status lq-requested">requested 3</span>'
            + '<span class="lq-status lq-waiting">waiting 2</span><span class="lq-oldest">oldest 12m</span></div>';
          queue.classList.remove("hidden");
          // What app.js renderTermLandingQ does whenever the line shows: the
          // line becomes the header's second row (claunch-mlarx.1.3, user
          // decision line-width ④).
          document.getElementById("term-header").classList.add("landingq-open");
        }
      });
      // index.html loads quietdom.js before every other script; its same-value
      // guards are part of what the fitter sees on each repaint.
      await page.addScriptTag({ path: path.join(root, "quietdom.js") });
      await page.addScriptTag({ path: path.join(root, "toolbar.js") });
      return page;
    };

    // One sweep inside a page: set the width, wait for the fitting frame (two
    // frames: the resize is observed after layout, the fit runs on the next
    // frame), record every control. ~2640 widths at two frames each is over a
    // minute on one page, so four pages sweep a quarter each at once; each
    // starts one pixel above its quarter so the seams are compared too.
    // The header's containers whose children are row items, pinned here as
    // toolbar.js FLATTEN pins them (both `display: contents`). The harness
    // keeps its own copy so that a product that stops flattening the strip
    // still has its children read here -- and they then fail the order.
    const FLATTEN = ["term-actions", "term-landing-strip"];
    const sweep = (page, from, to) => page.evaluate(async ({ from, to, FLATTEN }) => {
      const layout = document.getElementById("layout");
      const h = document.getElementById("term-header");
      const frame = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      const key = el => el.id || [...el.classList].find(c => c.startsWith("term-")) || "";
      const out = [];
      for (let w = from; w >= to; w--) {
        layout.style.width = `${w}px`;
        await frame();
        const items = [...h.children].flatMap(el => FLATTEN.some(c => el.classList.contains(c)) ? [...el.children] : [el])
          .filter(el => el.id !== "term-more" && el.id !== "term-title" && el.id !== "term-landingq"
            && (el.classList.contains("toolbar-overflow") || getComputedStyle(el).display !== "none"));
        const details = document.getElementById("term-details");
        const row = {};
        for (const el of [...items, details]) {
          const state = el.classList.contains("toolbar-overflow") ? "menu"
            : el.hasAttribute("data-toolbar-glyph") ? "icon" : "label";
          row[key(el)] = { state, width: state === "menu" ? 0 : el.getBoundingClientRect().width };
        }
        out.push({
          at: w, row,
          gap: parseFloat(getComputedStyle(h).columnGap),
          more: !document.getElementById("term-more").classList.contains("hidden"),
          overflowsBox: h.scrollWidth > h.clientWidth + 0.5,
          // `#term-details` is absolutely placed (right: 14px), so a flow
          // item sliding under it moves neither scrollWidth nor clientWidth:
          // `overflowsBox` cannot see it. The row items whose box reaches into
          // the details button's box, read from both rectangles.
          underDetails: (() => {
            if (!details || getComputedStyle(details).display === "none") return [];
            const d = details.getBoundingClientRect();
            return items.filter(el => el !== details && !el.classList.contains("toolbar-overflow"))
              .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.right > d.left + 0.5 && r.left < d.right - 0.5 && r.bottom > d.top && r.top < d.bottom; })
              .map(key);
          })(),
          line: (() => {
            // The queue line on its own row: below every row item, as wide as
            // the header's content box, and how much of its text is cut.
            const q = document.getElementById("term-landingq");
            const qr = q.getBoundingClientRect();
            const style = getComputedStyle(h);
            const content = h.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
            // `#term-details` is absolutely placed, not a flow item of either
            // row: it is checked against the menu row's middle instead.
            const rowItems = items.filter(el => !el.classList.contains("toolbar-overflow") && el.id !== "term-details");
            const rowBottom = Math.max(...rowItems.map(el => el.getBoundingClientRect().bottom));
            const mid = (el) => { const r = el.getBoundingClientRect(); return (r.top + r.bottom) / 2; };
            const goto = document.getElementById("term-goto");
            const details = document.getElementById("term-details");
            const lq = q.querySelector(".lq-line");
            return { top: qr.top, rowBottom, width: qr.width, content,
              wrapped: rowItems.filter(el => el.getBoundingClientRect().top >= goto.getBoundingClientRect().bottom).map(key),
              detailsOff: details && getComputedStyle(details).display !== "none" ? mid(details) - mid(goto) : 0,
              menu: q.classList.contains("toolbar-overflow"),
              cut: lq ? lq.scrollWidth - lq.clientWidth : 0, natural: lq ? lq.scrollWidth : 0 };
          })(),
        });
      }
      return out;
    }, { from, to, FLATTEN });

    // The sweep starts where the whole labelled row fits with room to spare.
    // With term-subprocbtn on the row the labelled row needed about 2435px, so
    // a sweep from 2400 met the squeeze in its first column on some runs
    // (gap 9.5 at 2400px) and failed the full-row check (claunch-jc99t.1).
    // The landing strip adds about 216px plus a gap when a landing is in
    // flight (claunch-mlarx.1), so 2800 no longer fits the labelled row.
    //
    // This start width is NOT a realistic viewport: it exists only to be the
    // widest column where the whole labelled row fits, so the sweep can begin
    // from a fully labelled row and walk down. Every real width (1440-2560)
    // is inside the sweep below it. That is why the value is read as
    // "what does this harness measure", not as "how wide is a screen", and
    // why the headroom is deliberately large: 2800 + 216 = 3016 is the
    // arithmetic minimum, and 3400 leaves ~370px so the next control added
    // to the header does not break this assertion before anyone looks at it.
    // The same value was raised once before for term-subprocbtn (the 2400
    // that met the squeeze in its first column, claunch-jc99t.1); when it
    // moves again, say here which control grew the row and by how much.
    // The sweep runs all the way down to 160 and every width is asserted
    // (claunch-mlarx.1.1 removed the FLOOR exemption below 332).
    const [FROM, TO, PARTS] = [3400, 160, 4];
    const cut = Math.ceil((FROM - TO + 1) / PARTS);
    const pages = await Promise.all(Array.from({ length: PARTS }, open));
    const page = pages[0];
    const parts = await Promise.all(pages.map((p, i) =>
      sweep(p, FROM - i * cut + (i ? 1 : 0), Math.max(TO, FROM - (i + 1) * cut + 1))));
    const rows = parts.flatMap((part, i) => (i ? part.slice(1) : part));
    for (let i = 1; i < rows.length; i++) assert.equal(rows[i].at, rows[i - 1].at - 1, "the quarters join up");
    const at = w => rows.find(r => r.at === w);
    const states = r => Object.values(r.row).map(c => c.state);
    const full = rows[0];
    assert(states(full).every(s => s === "label") && full.gap === 10 && !full.more,
      `the widest column is the full row: ${JSON.stringify(full)}`);

    const problems = [];
    let squeezed = false;
    for (let i = 1; i < rows.length; i++) {
      const a = rows[i - 1];
      const b = rows[i];
      // Every width, down to 160. Below 332px the row used to overflow its
      // own box while `#term-landing` was visible (claunch-mlarx.1.1: threshold
      // 331px on 70566dd9d^, 794a89453 and 13dc3cef7 alike, none with it
      // hidden); that range was exempted by a FLOOR constant here. The fix
      // lets the landing progress leave the row last (ROW_LAST in toolbar.js),
      // so the exemption is gone and every width is asserted.
      if (b.overflowsBox) problems.push(`${b.at}px: the row overflows its box`);
      if (b.underDetails.length) problems.push(`${b.at}px: ${b.underDetails.join(", ")} under #term-details`);
      if (b.gap < a.gap - 2) problems.push(`${b.at}px: the gap jumped ${a.gap} -> ${b.gap}`);
      if (b.gap > a.gap + 0.01) problems.push(`${b.at}px: the gap grew ${a.gap} -> ${b.gap}`);
      if (b.gap < 10) squeezed = true;
      let changed = 0;
      for (const [k, cb] of Object.entries(b.row)) {
        const ca = a.row[k];
        if (!ca) continue;
        if (cb.width > ca.width + 0.5) problems.push(`${b.at}px: ${k} grew ${ca.width.toFixed(1)} -> ${cb.width.toFixed(1)}`);
        const rank = { label: 0, icon: 1, menu: 2 };
        if (rank[cb.state] < rank[ca.state]) problems.push(`${b.at}px: ${k} went back ${ca.state} -> ${cb.state}`);
        if (cb.state !== ca.state) changed++;
        // Glyphs only once the spacing is as tight as it goes.
        if (cb.state === "icon" && b.gap > 4.01) problems.push(`${b.at}px: ${k} is a glyph with gap ${b.gap}`);
      }
      if (changed > 1 && !(b.more && !a.more))
        problems.push(`${b.at}px: ${changed} controls changed state in one pixel`);
    }
    assert(squeezed, "the spacing squeezes before anything else");
    // The queue line is the header's second row at every width (user decision
    // line-width ④, claunch-mlarx.1.3): below the whole menu row, as wide as
    // the header's content box, never sent to the menu, and its text whole
    // wherever the header is at least as wide as the text. On the menu row it
    // was cut to a 21-45px stub between 2000 and 1000px.
    const lineProblems = [];
    for (const r of rows) {
      const l = r.line;
      if (l.menu) lineProblems.push(`${r.at}px: the queue line went to the menu`);
      if (l.top < l.rowBottom - 0.5) lineProblems.push(`${r.at}px: the queue line is on the menu row (top ${l.top.toFixed(1)} < ${l.rowBottom.toFixed(1)})`);
      if (Math.abs(l.width - l.content) > 1) lineProblems.push(`${r.at}px: the queue line is ${l.width.toFixed(1)}px, not the row's ${l.content.toFixed(1)}px`);
      if (l.wrapped.length) lineProblems.push(`${r.at}px: ${l.wrapped} wrapped off the menu row`);
      if (Math.abs(l.detailsOff) > 1) lineProblems.push(`${r.at}px: the details chip is ${l.detailsOff.toFixed(1)}px off the menu row's middle`);
      if (l.content >= l.natural + 1 && l.cut > 0.5) lineProblems.push(`${r.at}px: the queue line is cut by ${l.cut}px with ${l.content.toFixed(0)}px of room`);
    }
    assert.deepEqual(lineProblems.slice(0, 5), [], `${lineProblems.length} widths with the queue line off its own row`);
    // The menu is empty while any control could still become a glyph: the
    // controls that are labels at the first width with a menu are exactly the
    // ones that are labels at the last width without it (their glyph is no
    // narrower than their label, so they never iconify).
    const firstMenu = rows.findIndex(r => r.more);
    assert(firstMenu > 0, "the narrowest column needs the menu");
    const lastRow = rows[firstMenu - 1];
    const labelled = r => Object.entries(r.row).filter(([, c]) => c.state === "label").map(([k]) => k).sort();
    assert.deepEqual(labelled(rows[firstMenu]).filter(k => rows[firstMenu].row[k].state !== "menu"),
      labelled(lastRow).filter(k => rows[firstMenu].row[k].state !== "menu"),
      "the menu opens only once nothing left on the row can still turn into a glyph");
    assert.deepEqual(problems.slice(0, 10), [], `${problems.length} problems in the 1px sweep`);

    // The order itself, pinned here and not read from toolbar.js, so a
    // reordered MINIMIZE_ORDER fails until this list is changed with it.
    // A control added to the row is a control this list has not met yet, and
    // the first assert below names it: the VM button shipped in the header
    // (index.html's `term-vmbtn`) without landing here, so the harness failed
    // on clean master until `term-vmbtn` was put where MINIMIZE_ORDER keeps
    // it, between `term-clibtn` and `term-splitbtn` (claunch-u0wyo.1). The
    // sub procedure button (`term-subprocbtn`, claunch-8t5r0.3) then shipped
    // without a place in MINIMIZE_ORDER itself, so it never iconified or
    // left for the menu; it sits after `term-planbtn`, as in the header
    // (claunch-jc99t.1). The details panel's own float toggle was in this
    // list until it moved into the panel's head (claunch-arhf5.1.2); the
    // `details` chip is now the last control before the reminder frame.
    // Every width must be one position on it: the controls that are glyphs
    // or in the menu are a prefix of it (controls that never iconify, their
    // glyph being no narrower than their label, left out), and the controls
    // in the menu are a prefix of it without the details lane and the
    // controls pinned to the row.
    // `#term-landing` (claunch-mlarx.1) is listed for the completeness
    // assertion below -- "every control on the row has a place in the order"
    // -- and for nothing else: it has no glyph and is ROW_PINNED, so neither
    // prefix check reads its position, and toolbar.js leaves it out of
    // MINIMIZE_ORDER for the same reason (NOT_RANKED below says so). The
    // queue line `term-landingq` is not here: it is the header's second row
    // (user decision line-width ④), checked on its own below
    // (claunch-mlarx.1.3).
    const ORDER = [
      "term-goto", "term-pin", "term-fx", "term-fork", "term-merge", "term-reparent", "term-retro",
      "term-landing",
      "term-webdebug", "term-observer", "term-blockbar", "term-procsbtn", "term-landingqbtn",
      "term-conn",
      "term-zoom", "term-view", "term-life",
      // The pane buttons are the pane list's sources, never on the row
      // (claunch-u7mcb.6); the one panes button stands where the talk panes'
      // buttons stood.
      "term-reviewreq",
      "term-panesbtn", "term-brief", "term-details",
      "term-reminder", "term-hold", "term-link", "term-scroll", "term-size",
      "term-tps", "term-note", "term-handle", "term-status",
      "term-fatal",
    ];
    // Controls that stay on the row at every width. `#term-landing` is pinned
    // again as it was before #1380: the strip around it is `display:
    // contents`, a container the fitter flattens, not a row item
    // (claunch-mlarx.1.3).
    const ROW_PINNED = ["term-goto"];
    // Pinned, but it may still leave, and only last (claunch-mlarx.1.1, user
    // decision d-how): once every other control that can leave is in the
    // menu and the row still overflows, the landing progress goes too.
    // The fatal badge follows it, last of all (claunch-mlarx.1.2, user
    // decision d-fatal): pinned, it overflowed the box from 425px down.
    const ROW_LAST = ["term-landing", "term-fatal"];
    const LEAVES_AT = { "term-landing": 563, "term-fatal": 475 };
    // Pinned controls whose text must survive at every width. This is a
    // separate list from ROW_PINNED because it answers a different question:
    // ROW_PINNED says "never leaves the row", this says "never becomes a
    // glyph". A control can be both (`term-landing`), and `term-goto` is pinned
    // without being here because losing its label to a glyph is what it is
    // supposed to do. Derived `neverGlyph` below cannot carry this: a control
    // that wrongly iconified would drop out of that set and the assertion
    // would then expect the wrong thing.
    const MUST_KEEP_LABEL = ["term-landing", "term-fatal"];
    const seen = Object.keys(full.row);
    assert.deepEqual(seen.filter(k => !ORDER.includes(k)), [], "every control on the row has a place in the order");
    // The reverse: every name in ORDER is a row item this run measured. A
    // name the row never shows is a check that measures nothing -- #1380's
    // `term-landingqbtn` sat in ORDER for a whole commit while the harness
    // never showed it (claunch-mlarx.1.3).
    // The controls this harness leaves hidden are named, so the list is a
    // measured fact: a name added to ORDER without being shown fails here,
    // and so does a listed control that starts showing. These twelve were in
    // ORDER on master without ever being measured; showing them widens the
    // full row and moves the width the landing progress leaves at (ROW_LAST).
    const NOT_SHOWN = ["term-fork", "term-merge", "term-blockbar", "term-procsbtn",
      "term-link", "term-scroll", "term-size", "term-tps", "term-note", "term-handle"];
    assert.deepEqual(ORDER.filter(k => !seen.includes(k)), NOT_SHOWN, "every name in the order is on the measured row, except NOT_SHOWN");
    // And ORDER against the product's MINIMIZE_ORDER, both ways and in
    // sequence. ORDER stays a pinned copy (a reordered product list fails
    // here until this list moves with it); what this adds is that neither
    // list can gain or lose a name alone. NOT_RANKED is on the row but has
    // no rank in the product (pinned and glyphless); NOT_ON_ROW is ranked in
    // the product but this harness does not show it.
    const NOT_RANKED = ["term-landing"];
    const NOT_ON_ROW = ["term-defupdate"];
    const product = (() => {
      const src = fs.readFileSync(path.join(root, "toolbar.js"), "utf8");
      const at = src.indexOf("const MINIMIZE_ORDER = [");
      assert(at >= 0, "toolbar.js declares MINIMIZE_ORDER");
      return [...src.slice(at, src.indexOf("];", at)).matchAll(/"([^"]+)"/g)].map(m => m[1]);
    })();
    assert.deepEqual(ORDER.filter(k => !NOT_RANKED.includes(k)), product.filter(k => !NOT_ON_ROW.includes(k)),
      "the harness ORDER and toolbar.js MINIMIZE_ORDER name the same controls in the same sequence");
    for (const k of NOT_ON_ROW) assert(product.includes(k) && !ORDER.includes(k), `${k} is ranked in the product only`);
    for (const k of NOT_RANKED) assert(!product.includes(k) && ORDER.includes(k), `${k} is on the row only`);
    const neverGlyph = new Set(seen.filter(k => rows.every(r => !r.row[k] || r.row[k].state !== "icon")
      && lastRow.row[k] && lastRow.row[k].state === "label"));
    const prefix = (list, on) => {
      const flags = list.map(on);
      const n = flags.indexOf(false);
      return n < 0 || flags.slice(n).every(f => !f);
    };
    const orderProblems = [];
    for (const r of rows) {
      const present = ORDER.filter(k => r.row[k]);
      const glyphs = present.filter(k => !neverGlyph.has(k));
      if (!prefix(glyphs, k => r.row[k].state !== "label"))
        orderProblems.push(`${r.at}px: glyphs ${glyphs.filter(k => r.row[k].state !== "label")} are not a prefix of the order`);
      const leave = present.filter(k => k !== "term-details" && !ROW_PINNED.includes(k) && !ROW_LAST.includes(k));
      if (!prefix(leave, k => r.row[k].state === "menu"))
        orderProblems.push(`${r.at}px: menu ${leave.filter(k => r.row[k].state === "menu")} is not a prefix of the order`);
    }
    assert.deepEqual(orderProblems.slice(0, 5), [], `${orderProblems.length} widths off the order`);
    // ROW_LAST: each leaves only after every other control that can leave,
    // ROW_LAST's earlier members included (the fatal badge after the landing
    // progress), and once gone it stays gone at every narrower width. The
    // rows run from wide to narrow.
    for (const k of ROW_LAST) {
      assert(full.row[k], `${k} is on the full row`);
      const after = ROW_LAST.slice(ROW_LAST.indexOf(k));
      const early = rows.filter(r => r.row[k] && r.row[k].state === "menu"
        && ORDER.some(o => !after.includes(o) && o !== "term-details" && !ROW_PINNED.includes(o) && r.row[o] && r.row[o].state !== "menu"));
      assert.deepEqual(early.map(r => r.at).slice(0, 5), [], `${k} left the row before every other control did`);
      const first = rows.findIndex(r => r.row[k] && r.row[k].state === "menu");
      assert(first >= 0, `${k} never left the row: the narrowest widths did not need it to (re-measure, the ROW_LAST rule may be dead)`);
      const back = rows.slice(first).filter(r => r.row[k] && r.row[k].state !== "menu").map(r => r.at);
      assert.deepEqual(back.slice(0, 5), [], `${k} came back to the row at narrower widths`);
      // Where it leaves is the fitter's own room model, not the box: that
      // model counts the reserve `#term-details` floats in (absolute,
      // right: 14px), so it calls the row full before the box overflows.
      // The difference is that button's place, not slack: with the reserve
      // left out of the ROW_LAST check the row slid under `#term-details` at
      // 32 widths (529..520px first, claunch-mlarx.1.1.1), which
      // `overflowsBox` cannot see and `underDetails` above does. Measured at
      // f793b7aea on this fixture (the landing progress, the fatal badge and
      // `#term-details` all shown; `aria-pressed` on details only recolours
      // it, style.css): the progress leaves at 563px, the badge at 475px.
      // Allowed off by 2px: the sweep steps 1px and the reserve is a ceil(),
      // so the model can land a pixel either way (toolbar.js). A change past
      // that moves where these leave and is re-measured here on purpose.
      const at = rows[first].at;
      assert(Math.abs(at - LEAVES_AT[k]) <= 2, `${k} leaves at ${at}px, measured ${LEAVES_AT[k]}px (re-measure if the row changed)`);
    }
    // A pinned control stays on the row at every width. Two kinds sit there:
    // ones that give up their label for a glyph (claunch-xbhbg.1: goto
    // vanished into the menu once), and ones whose label IS the answer and so
    // never iconifies -- `#term-landing` carries the landing summary in
    // a <summary>, and `data-toolbar-glyph` sets `font-size: 0`, which would
    // erase the words instead of abbreviating them. It is pinned for
    // the row prefix above, but it is a `neverGlyph` control: it keeps its
    // text at the narrowest column, and that is the assertion for it.
    for (const k of ROW_PINNED) {
      assert(full.row[k], `${k} is on the full row`);
      const gone = rows.filter(r => !r.row[k] || r.row[k].state === "menu").map(r => r.at);
      assert.deepEqual(gone.slice(0, 5), [], `${k} left the row at ${gone.length} widths`);
      const atNarrowest = rows[rows.length - 1].row[k].state;
      assert.equal(atNarrowest, neverGlyph.has(k) ? "label" : "icon",
        `${k} is a ${neverGlyph.has(k) ? "label (it never iconifies)" : "glyph"} at the narrowest column`);
    }
    // `neverGlyph` is derived from this very run's readings, so the assertion
    // above cannot fail for a control that SHOULD keep its label: if `term-landing`
    // iconified, it would simply fall out of `neverGlyph`, the assertion would
    // then expect `"icon"`, and it would pass. The requirement is
    // one-directional and has to be stated rather than inferred --
    // `data-toolbar-glyph` sets `font-size: 0`, so iconifying it erases
    // the landing summary instead of abbreviating it, and nothing else in this
    // harness would notice (claunch-mlarx.1).
    for (const k of MUST_KEEP_LABEL) {
      const iconAt = rows.filter(r => r.row[k] && r.row[k].state !== "label" && r.row[k].state !== "menu").map(r => r.at);
      assert.deepEqual(iconAt.slice(0, 5), [],
        `${k} must keep its label at every width: a glyph sets font-size: 0 and erases its text`);
      assert(rows[rows.length - 1].row[k], `${k} is on the narrowest row`);
    }
    // And the first control to give up its label is the order's first one.
    const firstGlyphRow = rows.find(r => states(r).includes("icon"));
    assert.deepEqual(Object.keys(firstGlyphRow.row).filter(k => firstGlyphRow.row[k].state === "icon"),
      [ORDER.filter(k => full.row[k] && !neverGlyph.has(k))[0]], "the first glyph is the first in the order");

    // Nothing here may feed itself: a held column must hold still, on both
    // sides of the first glyph and of the first menu item.
    const firstIcon = rows.find(r => states(r).includes("icon")).at;
    for (const w of [firstIcon, firstIcon + 1, rows[firstMenu].at, rows[firstMenu].at + 1]) {
      await page.locator("#layout").evaluate((el, px) => { el.style.width = `${px}px`; }, w);
      const seq = await page.evaluate(() => new Promise(done => {
        const h = document.getElementById("term-header");
        const sig = () => `${h.style.getPropertyValue("--tb-gap")}|${h.querySelectorAll("[data-toolbar-glyph]").length}|`
          + h.querySelectorAll(".toolbar-overflow").length;
        const out = []; let n = 60;
        const step = () => { out.push(sig()); (--n ? requestAnimationFrame(step) : done(out.slice(5))); };
        requestAnimationFrame(step);
      }));
      assert.equal(new Set(seq).size, 1, `the row holds still at ${w}px: ${[...new Set(seq)].join(" / ")}`);
    }

    // app.js rewrites the whole class list of the status, tps, hold and link
    // chips on every poll. The glyph state is an attribute so that write
    // cannot take it off: the chip is still a glyph after the write.
    const glyphHold = rows.find(r => r.row["term-hold"] && r.row["term-hold"].state === "icon").at;
    await page.locator("#layout").evaluate((el, px) => { el.style.width = `${px}px`; }, glyphHold);
    const kept = await page.evaluate(() => new Promise(done => {
      const hold = document.getElementById("term-hold");
      requestAnimationFrame(() => requestAnimationFrame(() => {
        const before = hold.hasAttribute("data-toolbar-glyph");
        hold.className = "term-btn hold-chip";
        const right = hold.hasAttribute("data-toolbar-glyph");
        requestAnimationFrame(() => requestAnimationFrame(() =>
          done({ before, right, after: hold.hasAttribute("data-toolbar-glyph") })));
      }));
    }));
    assert.deepEqual(kept, { before: true, right: true, after: true },
      `a whole-class write keeps the hold chip a glyph at ${glyphHold}px`);

    // A lit control in the menu lights `⋯`; on the row it does not.
    const lit = async (w, id, cls) => {
      await page.locator("#layout").evaluate((el, px) => { el.style.width = `${px}px`; }, w);
      await page.evaluate(({ id, cls }) => {
        for (const el of document.querySelectorAll(".has-resource, .has-news")) el.classList.remove("has-resource", "has-news");
        for (const [i, c] of id ? (Array.isArray(id) ? id : [[id, cls]]) : []) document.getElementById(i).classList.add(c);
      }, { id, cls });
      await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));
      return page.evaluate((id) => {
        const more = document.getElementById("term-more");
        return {
          inMenu: id ? (Array.isArray(id) ? id : [[id]]).every(([i]) => document.getElementById(i).classList.contains("toolbar-overflow")) : null,
          more: ["has-resource", "has-news"].filter(c => more.classList.contains(c)),
        };
      }, id);
    };
    // The pane lights ride on the one panes button (claunch-u7mcb.6): app.js
    // paintPanesButton folds the pane buttons' lights into it, so it is the
    // lit control the row and the menu meet.
    assert.deepEqual(await lit(180, "term-panesbtn", "has-resource"), { inMenu: true, more: ["has-resource"] },
      "a lit panes button in the menu lights ⋯");
    await page.locator("#term-more").click();
    assert.equal(await page.locator("#term-overflow-menu .term-btn.has-resource").count(), 1,
      "the panes button's proxy in the menu is lit too");
    await page.keyboard.press("Escape");
    assert.deepEqual(await lit(180, "term-panesbtn", "has-news"), { inMenu: true, more: ["has-news"] },
      "pane news in the menu lights ⋯ with the news colour");
    assert.deepEqual(await lit(180, [["term-panesbtn", "has-resource"], ["term-panesbtn", "has-news"]]),
      { inMenu: true, more: ["has-news"] }, "news and a resource both in the menu: ⋯ wears news alone");
    assert.deepEqual(await lit(180, null), { inMenu: null, more: [] }, "nothing lit, ⋯ unlit");
    // The menu lists what it holds in row order, whatever order it was
    // filled in: the plain buttons' proxies follow the buttons on the row.
    await page.locator("#term-more").click();
    const menuOrder = await page.evaluate(() => {
      const label = el => el.getAttribute("aria-label") || el.textContent;
      const row = [...document.querySelectorAll("#term-header button.toolbar-overflow")].map(label);
      const proxies = [...document.querySelectorAll("#term-overflow-menu .term-btn")].map(label).filter(l => row.includes(l));
      return { row, proxies };
    });
    await page.keyboard.press("Escape");
    assert(menuOrder.row.length > 2, `several buttons in the menu at 180px: ${menuOrder.row}`);
    assert.deepEqual(menuOrder.proxies, menuOrder.row, "the menu lists its buttons in row order");
    // At the widest column with a menu, the panes button is still on the row.
    const roomy = rows[firstMenu].at;
    const onRow = await lit(roomy, "term-panesbtn", "has-resource");
    assert.equal(onRow.inMenu, false, `the panes button is on the row at ${roomy}px`);
    assert.deepEqual(onRow.more, [], "a lit control on the row does not light ⋯");
    // The fatal badge in the menu reads as its wording and a dismiss button
    // that says what it dismisses (claunch-mlarx.1.2, review @ 153b19b14):
    // its only button is the ×, and taking that as the badge's proxy left the
    // menu a bare "×" that resolved a failure it never named.
    await page.locator("#layout").evaluate((el, px) => { el.style.width = `${px}px`; }, TO);
    await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));
    assert(await page.evaluate(() => document.getElementById("term-fatal").classList.contains("toolbar-overflow")),
      `the fatal badge is in the menu at ${TO}px`);
    await page.locator("#term-more").click();
    const fatalMenu = await page.evaluate(() => [...document.querySelectorAll("#term-overflow-menu .term-btn")]
      .map(el => ({ tag: el.tagName.toLowerCase(), text: el.textContent.trim() })));
    await page.keyboard.press("Escape");
    assert(fatalMenu.some(p => p.tag === "span" && p.text === "fatal: run start failed (improv-worker-v2)"),
      `the menu carries the fatal badge's wording as a line: ${JSON.stringify(fatalMenu)}`);
    assert(fatalMenu.some(p => p.tag === "button" && /dismiss/.test(p.text) && /start failure/.test(p.text)),
      `the menu's dismiss item says what it dismisses: ${JSON.stringify(fatalMenu)}`);
    assert(!fatalMenu.some(p => p.text === "×"), `no bare "×" in the menu: ${JSON.stringify(fatalMenu)}`);
    assert.deepEqual(errors, []);

    const glyphs = Object.values(at(rows[firstMenu].at - 0 + 0).row).filter(c => c.state === "icon").length;
    console.log(`toolbaroverflow: squeeze from ${rows.find(r => r.gap < 10).at}px, first glyph at ${firstIcon}px,`
      + ` menu from ${rows[firstMenu].at}px (${glyphs} glyphs on the row then), 1px sweep ${FROM}..${TO} monotonic`);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
