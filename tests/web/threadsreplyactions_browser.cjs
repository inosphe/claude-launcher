/* The All-threads page's reply action must actually be reachable
   (claunch-8aw16.8). The user reported 「답장을 쓸 수 없다」 on #/threads/tree:
   threads-history.js drew the strip into the bubble (`.thh-msg`), but two
   rules only knew the session pane's class (`.th-msg`) -- the reveal on hover
   (mirrored in style.css) and, after that, the containing block: the strip is
   `position: absolute; top: -9px; left: 8px` and `.thh-msg` had no
   `position: relative`, so it anchored to BODY and sat at the document's
   top-left corner (y = -9) no matter where the bubble was.

   A node harness cannot see any of this -- it never evaluates CSS, so
   `th-act-reply` was "drawn" even while the browser hid it for good. This
   serves the real style.css through a route stub, rebuilds the bubble the way
   threads-history.js `message()` builds it, and checks in headless chromium:
     1. off-hover the strip is hidden and positioned against the bubble
        (`offsetParent`), not the document;
     2. the strip's box is where the CSS says it is -- `top: -9px; left: 8px`
        measured from the bubble's own box, so it straddles the bubble's top
        edge;
     3. hovering reveals it without moving the bubble, and the reply button is
        a real hit target;
     4. the focus-within rule still reveals it (the keyboard path). */
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("fs");
const path = require("path");
const assert = require("assert");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

// The bubble threads-history.js draws for a user's message on the feed pages
// (message(): `.thh-msg thh-<author>`, a `.thh-meta` row, a body, and the
// action strip `.th-reply-actions` last).
const REPLICA = `<!doctype html><html><head>
<link rel="stylesheet" href="http://threply.test/static/style.css">
<style>body { margin: 0; background: #14161a; }</style></head><body>
<div class="thh-msgs" style="width: 600px; padding: 60px 40px;">
  <div class="thh-msg thh-user" id="u1">
    <div class="thh-meta">
      <span class="thh-who">나</span><span class="thh-at">오후 1:55</span>
      <span class="th-msg-id">m-1</span>
      <a class="thh-pane-link" href="#">세션 패널</a>
    </div>
    <div class="thh-body">짧은 메시지</div>
    <div class="th-reply-actions" id="acts">
      <button class="th-act th-act-reply" id="reply" type="button">답장</button>
      <button class="th-act th-act-quote" id="quote" type="button">인용해서 새 쓰레드로 시작</button>
    </div>
  </div>
</div></body></html>`;

const NEAR = 2;   // px: sub-pixel layout noise only

function near(actual, expected, what) {
  assert(Math.abs(actual - expected) <= NEAR,
    `${what}: expected ${expected}px (±${NEAR}), measured ${actual}px`);
}

const at = (page, sel) => page.evaluate((s) => {
  const el = document.querySelector(s);
  const r = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  return { top: r.top, left: r.left, bottom: r.bottom, width: r.width,
           borderTop: parseFloat(cs.borderTopWidth) || 0,
           borderLeft: parseFloat(cs.borderLeftWidth) || 0,
           visibility: cs.visibility,
           offsetParent: el.offsetParent ? el.offsetParent.className || el.offsetParent.tagName : null };
}, sel);

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 900, height: 500 } });
    await page.route("http://threply.test/**", (route) => {
      const u = new URL(route.request().url());
      if (u.pathname === "/static/style.css")
        return route.fulfill({ body: fs.readFileSync(path.join(root, "style.css")), contentType: "text/css" });
      return route.fulfill({ body: REPLICA, contentType: "text/html" });
    });
    await page.goto("http://threply.test/", { timeout: HARNESS_TIMEOUT });

    // the stylesheet actually applied (the All-threads user bubble's navy)
    assert.equal(await page.evaluate(() =>
      getComputedStyle(document.querySelector(".thh-msg.thh-user")).backgroundColor), "rgb(16, 32, 58)");

    const off = { bubble: await at(page, "#u1"), strip: await at(page, "#acts") };

    assert.equal(off.strip.visibility, "hidden", "off-hover the reply strip must be hidden");
    // The bug this pins: without `position: relative` on `.thh-msg` the
    // absolute strip anchors to BODY, which is what put the buttons at the
    // document's top-left corner (measured there: strip {x: 8, y: -9}).
    assert.equal(off.strip.offsetParent, "thh-msg thh-user",
      `the strip must be contained by the bubble; measured offsetParent=${off.strip.offsetParent}`);
    // `top: -9px; left: 8px` resolve against the containing block's PADDING
    // box, so the bubble's own 1px border sits between the two measurements.
    const padTop = off.bubble.top + off.bubble.borderTop;
    const padLeft = off.bubble.left + off.bubble.borderLeft;
    near(off.strip.top, padTop - 9, "strip top (padding box - 9)");
    near(off.strip.left, padLeft + 8, "strip left (padding box + 8)");
    // straddling the top edge: the strip's bottom is below the bubble's top
    assert(off.strip.bottom > off.bubble.top,
      `the strip must straddle the bubble's top edge: strip.bottom ${off.strip.bottom} <= bubble.top ${off.bubble.top}`);

    await page.hover("#u1");
    const on = { bubble: await at(page, "#u1"), strip: await at(page, "#acts") };
    assert.equal(on.strip.visibility, "visible", "hover must reveal the reply strip");
    near(on.bubble.left, off.bubble.left, "the strip must not move the bubble on hover");
    near(on.strip.top, padTop - 9, "strip top while hovered");
    await page.click("#reply");   // a real hit target, back in the bubble's corner

    // keyboard path: focus-within still reveals the strip
    await page.evaluate(() => { document.getElementById("u1").blur(); document.body.click(); });
    const focus = await page.evaluate(() => {
      const user = document.getElementById("u1");
      user.tabIndex = -1;
      user.focus();
      document.getElementById("reply").focus();
      return getComputedStyle(document.getElementById("acts")).visibility;
    });
    assert.equal(focus, "visible", "focus-within must reveal the reply strip");

    console.log("threads reply actions sit on the bubble and reveal: passed",
      `strip (${Math.round(off.strip.left)}, ${Math.round(off.strip.top)}) vs bubble`
      + ` (${Math.round(off.bubble.left)}, ${Math.round(off.bubble.top)}) --`
      + ` top = bubble.top ${-9}px, left = bubble.left + 8px; hover=${on.strip.visibility}`);
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
