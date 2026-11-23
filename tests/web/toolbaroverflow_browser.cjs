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
      const page = await browser.newPage({ viewport: { width: 3000, height: 900 } });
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
    const sweep = (page, from, to) => page.evaluate(async ({ from, to }) => {
      const layout = document.getElementById("layout");
      const h = document.getElementById("term-header");
      const frame = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      const key = el => el.id || [...el.classList].find(c => c.startsWith("term-")) || "";
      const out = [];
      for (let w = from; w >= to; w--) {
        layout.style.width = `${w}px`;
        await frame();
        const items = [...h.children].flatMap(el => el.classList.contains("term-actions") ? [...el.children] : [el])
          .filter(el => el.id !== "term-more" && el.id !== "term-title"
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
        });
      }
      return out;
    }, { from, to });

    // The sweep starts where the whole labelled row fits with room to spare.
    // With term-subprocbtn on the row the labelled row needs about 2435px, so
    // a sweep from 2400 met the squeeze in its first column on some runs
    // (gap 9.5 at 2400px) and failed the full-row check (claunch-jc99t.1).
    const [FROM, TO, PARTS] = [2800, 160, 4];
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
      if (b.overflowsBox) problems.push(`${b.at}px: the row overflows its box`);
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
    const ORDER = [
      "term-goto", "term-pin", "term-fork", "term-merge", "term-retro", "term-rebrief",
      "term-webdebug", "term-observer", "term-blockbar", "term-procsbtn", "term-landingqbtn",
      "term-conn",
      "term-zoom", "term-view", "term-life",
      "term-chartbtn", "term-categorybtn", "term-wrapupbtn", "term-planbtn", "term-chatbtn", "term-subprocbtn", "term-beadstreebtn", "term-fleetbtn", "term-reviewreq", "term-clibtn", "term-vmbtn", "term-splitbtn", "term-simsbtn",
      "term-qabtn", "term-threadsbtn", "term-brief", "term-details",
      "term-reminder", "term-hold", "term-link", "term-scroll", "term-size",
      "term-tps", "term-note", "term-handle", "term-status",
    ];
    const ROW_PINNED = ["term-goto"];
    const seen = Object.keys(full.row);
    assert.deepEqual(seen.filter(k => !ORDER.includes(k)), [], "every control on the row has a place in the order");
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
      const leave = present.filter(k => k !== "term-details" && !ROW_PINNED.includes(k));
      if (!prefix(leave, k => r.row[k].state === "menu"))
        orderProblems.push(`${r.at}px: menu ${leave.filter(k => r.row[k].state === "menu")} is not a prefix of the order`);
    }
    assert.deepEqual(orderProblems.slice(0, 5), [], `${orderProblems.length} widths off the order`);
    // A pinned control stays on the row at every width, as a glyph once it
    // has given up its label (claunch-xbhbg.1: goto vanished into the menu).
    for (const k of ROW_PINNED) {
      assert(full.row[k], `${k} is on the full row`);
      const gone = rows.filter(r => !r.row[k] || r.row[k].state === "menu").map(r => r.at);
      assert.deepEqual(gone.slice(0, 5), [], `${k} left the row at ${gone.length} widths`);
      assert.equal(rows[rows.length - 1].row[k].state, "icon", `${k} is a glyph at the narrowest column`);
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
    assert.deepEqual(await lit(180, "term-qabtn", "has-resource"), { inMenu: true, more: ["has-resource"] },
      "a lit QA button in the menu lights ⋯");
    await page.locator("#term-more").click();
    assert.equal(await page.locator("#term-overflow-menu .term-btn.has-resource").count(), 1,
      "the QA button's proxy in the menu is lit too");
    await page.keyboard.press("Escape");
    assert.deepEqual(await lit(180, "term-threadsbtn", "has-news"), { inMenu: true, more: ["has-news"] },
      "thread news in the menu lights ⋯ with the news colour");
    assert.deepEqual(await lit(180, [["term-qabtn", "has-resource"], ["term-threadsbtn", "has-news"]]),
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
    // At the widest column with a menu, the QA button is still on the row.
    const roomy = rows[firstMenu].at;
    const onRow = await lit(roomy, "term-qabtn", "has-resource");
    assert.equal(onRow.inMenu, false, `QA is on the row at ${roomy}px`);
    assert.deepEqual(onRow.more, [], "a lit control on the row does not light ⋯");
    assert.deepEqual(errors, []);

    const glyphs = Object.values(at(rows[firstMenu].at - 0 + 0).row).filter(c => c.state === "icon").length;
    console.log(`toolbaroverflow: squeeze from ${rows.find(r => r.gap < 10).at}px, first glyph at ${firstIcon}px,`
      + ` menu from ${rows[firstMenu].at}px (${glyphs} glyphs on the row then), 1px sweep ${FROM}..${TO} monotonic`);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
