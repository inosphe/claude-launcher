/* The threads conversation head in a real browser at several widths
   (claunch-tcofp). The real index.html, the real threads-pane.js and the real
   stylesheet; only the daemon is a fixture.

   What happened without this rule: `.th-convo-title` breaks anywhere
   (`overflow-wrap: anywhere`, `min-width: 0`) while the action buttons
   are `white-space: nowrap` items whose minimum size is their whole label.
   In one unwrappable row the title was therefore the only item left to shrink,
   and once the pane's right half was narrower than the meta and the buttons
   together it went to zero: a one-character column 587px tall, with the
   buttons running past the pane's right edge.

   What has to hold now, at every width:
     1. the title keeps a readable box (it is not a sliver: width >= 100px and
        its height stays a few lines, not the head's whole height);
     2. nothing in the head is laid out past the pane's right edge;
     3. the actions are one group (`.th-convo-acts`), right-aligned at
        the head's right end, so they read as the head's top-right controls
        whether they share the title's row or take their own;
     4. at a wide width they stay on the title's row (the group does not
        wrap away from the title while there is room).

   The head's actions, in threads-pane.js order (`acts.append(...)`): mute,
   favorite (claunch-8aw16.12), ask QA, invite guest, child guest, resend,
   close. Close is last on purpose (claunch-8aw16.12.1.1): a bare ✕ beside
   the title reads as a delete, and its undo only stands there once the
   thread is closed. ACTIONS below is that count; a button added to or
   removed from the head changes it here as well (claunch-8aw16.12.1).
   The group's quiet grey is checked against the two on-state colours as
   well: equal specificity and a later rule made it swallow the lit star
   and bell, which no layout assertion would have noticed.
*/
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const ACTIONS = 7;

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "application/javascript", ".css": "text/css", ".html": "text/html" };

const THREAD = {
  id: "th-776237",
  title: "claunch-2wneb: settle-stall 게이트 개선 방향 결정",
  status: "open", session: "s1", guests: [], links: [], last_seq: 2,
  created_at: "2026-11-12T10:00:00+00:00", updated_at: "2026-11-12T10:05:00+00:00",
};
const CONVO = {
  thread: THREAD,
  messages: [
    { seq: 1, author: "user", text: "게이트를 어떻게 개선할까요?", at: "2026-11-12T10:00:00+00:00" },
    { seq: 2, author: "session", text: "1+3안으로 진행합니다.", at: "2026-11-12T10:03:00+00:00" },
  ],
};

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/threads") {
      return res.end(JSON.stringify({ open: 1, total: 1, threads: [THREAD], guest_threads: [] }));
    }
    if (url.pathname === `/api/threads/${THREAD.id}`) return res.end(JSON.stringify(CONVO));
    return res.end("{}");
  }
  const rel = url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, "");
  const file = path.join(root, rel);
  try {
    const data = fs.readFileSync(file);
    res.setHeader("Content-Type", TYPES[path.extname(file)] || "application/octet-stream");
    res.end(data);
  } catch { res.statusCode = 404; res.end(); }
});

/* Mount the real talk pane into a host of a fixed width and read back how the
   head laid out. The host stands in for whatever the split frame gives the
   pane -- the rule under test is the head's, not the frame's. */
async function measure(page, width) {
  return page.evaluate(async (w) => {
    document.getElementById("probe-host")?.remove();
    const host = document.createElement("div");
    host.id = "probe-host";
    host.style.cssText = `position:fixed;top:0;left:0;width:${w}px;height:600px;` +
      "background:#0d1117;z-index:99999;";
    document.body.append(host);
    globalThis.TalkPane.mount(host, "s1", { mode: "threads", api: (p, o) => fetch(p, o) });
    const until = Date.now() + 5000;
    while (!host.querySelector(".th-convo-head") && Date.now() < until) {
      await new Promise((ok) => setTimeout(ok, 20));
    }
    const head = host.querySelector(".th-convo-head");
    if (!head) throw new Error("the conversation head never drew");
    const box = (el) => el.getBoundingClientRect();
    const round = (v) => Math.round(v * 10) / 10;
    const rect = (el) => {
      const r = box(el);
      return { left: round(r.left), right: round(r.right), top: round(r.top), width: round(r.width), height: round(r.height) };
    };
    const headRect = rect(head);
    const buttons = [...head.querySelectorAll(".term-btn")];
    const acts = head.querySelector(".th-convo-acts");
    return {
      pane: rect(host.querySelector(".th-main")),
      head: headRect,
      title: rect(head.querySelector(".th-convo-title")),
      acts: acts ? rect(acts) : null,
      buttonCount: buttons.length,
      buttonRows: new Set(buttons.map((b) => Math.round(box(b).top))).size,
      widest: Math.max(...[...head.querySelectorAll("*"), head].map((el) => round(box(el).right))),
    };
  }, width);
}

(async () => {
  const port = await safeListen(server);
  const browser = budgeted(await chromium.launch());
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${port}/`);
    await page.waitForFunction(() => !!globalThis.TalkPane && !!globalThis.ThreadsPane,
      null, { timeout: HARNESS_TIMEOUT });

    // Wide: the actions stay beside the title, on its row.
    const wide = await measure(page, 1200);
    assert.equal(wide.buttonCount, ACTIONS, `the head carries its ${ACTIONS} actions`);
    assert.ok(wide.acts, "the actions are one group");
    // 300, and it holds again: the seven labels became glyphs with their
    // names in aria-label (claunch-8aw16.12.1.1), which gave the title back
    // the room the text took (277.4px, two lines, at 1200px before).
    assert.ok(wide.title.width >= 300, `the title keeps its room: ${wide.title.width}px`);
    assert.equal(wide.buttonRows, 1, "with room, the actions stay on one row");
    assert.ok(Math.abs(wide.acts.top - wide.title.top) < 20,
      "with room, the actions sit on the title's row");

    // The quiet grey the group gave every glyph (claunch-8aw16.12.1.1) is
    // (0,2,0) and sits after `.th-fav-toggle[aria-pressed="true"]` and
    // `.th-mute-toggle[aria-pressed="true"]` (also (0,2,0)), so on its own it
    // also won the cascade for their on-state colour and the lit star and
    // bell went grey -- the glyph still changed, the colour that said "on"
    // did not. The two stateful buttons have to keep their own colours on
    // top of the group's rule.
    const colours = await page.evaluate(() => {
      const head = document.querySelector("#probe-host .th-convo-head");
      const read = (sel, pressed) => {
        const b = head.querySelector(sel);
        if (!b) return null;
        b.setAttribute("aria-pressed", pressed ? "true" : "false");
        return getComputedStyle(b).color;
      };
      return {
        fav: read(".th-fav-toggle", true),
        mute: read(".th-mute-toggle", true),
        quiet: read(".th-fav-toggle", false),
      };
    });
    assert.equal(colours.fav, "rgb(227, 179, 65)", `the starred favourite stays gold: ${colours.fav}`);
    assert.equal(colours.mute, "rgb(210, 153, 34)", `the muted bell stays amber: ${colours.mute}`);
    assert.equal(colours.quiet, "rgb(125, 133, 144)", `an off toggle keeps the group's grey: ${colours.quiet}`);

    // And the pressed colour has to survive the other states. The group's
    // rule repainted the on-state wherever a later state rule names no
    // colour, so hover, keyboard focus and disabled are each read on a
    // pressed button; the focus case also reads the ring, because a button
    // whose border this group removed is the one a keyboard user loses.
    const favSel = "#probe-host .th-convo-head .th-fav-toggle";
    await page.evaluate((sel) => {
      document.querySelector(sel).setAttribute("aria-pressed", "true");
    }, favSel);
    await page.hover(favSel);
    const hovered = await page.$eval(favSel, (b) => getComputedStyle(b).color);
    assert.equal(hovered, "rgb(227, 179, 65)", `hover does not grey the lit favourite: ${hovered}`);

    const disabled = await page.evaluate((sel) => {
      const b = document.querySelector(sel);
      b.disabled = true;
      const c = getComputedStyle(b).color;
      b.disabled = false;
      return c;
    }, favSel);
    assert.equal(disabled, "rgb(227, 179, 65)", `disabled does not grey the lit favourite: ${disabled}`);

    let focused = false;
    for (let i = 0; i < 200 && !focused; i += 1) {
      await page.keyboard.press("Tab");
      focused = await page.evaluate((sel) => document.activeElement === document.querySelector(sel), favSel);
    }
    assert.ok(focused, "the head's buttons are reachable with Tab");
    const focus = await page.$eval(favSel, (b) => {
      const s = getComputedStyle(b);
      return {
        visible: b.matches(":focus-visible"),
        outline: s.outlineStyle,
        width: parseFloat(s.outlineWidth),
        colour: s.color,
      };
    });
    assert.ok(focus.visible, "keyboard focus reaches :focus-visible on the button");
    assert.notEqual(focus.outline, "none", `the focused button keeps a focus ring: ${focus.outline}`);
    assert.ok(focus.width > 0, `the focus ring has a width: ${focus.width}px`);
    assert.equal(focus.colour, "rgb(227, 179, 65)", `focus does not grey the lit favourite: ${focus.colour}`);

    // Narrow: the head wraps, the title stays readable and nothing overflows.
    for (const width of [700, 620, 560, 480]) {
      const m = await measure(page, width);
      assert.ok(m.title.width >= 100,
        `at ${width}px the title keeps a readable box, got ${m.title.width}px`);
      assert.ok(m.title.height <= 90,
        `at ${width}px the title is a few lines, not a column: ${m.title.height}px tall`);
      assert.ok(m.widest <= m.pane.right + 1,
        `at ${width}px nothing is laid out past the pane: ${m.widest} > ${m.pane.right}`);
      assert.ok(m.acts && m.acts.right <= m.pane.right + 1,
        `at ${width}px the action group ends inside the pane`);
      assert.ok(Math.abs(m.acts.right - m.pane.right) <= 2,
        `at ${width}px the action group is right-aligned: ${m.acts.right} vs ${m.pane.right}`);
      assert.equal(m.buttonCount, ACTIONS, `at ${width}px all ${ACTIONS} actions are still there`);
      assert.ok(m.head.height <= 220, `at ${width}px the head is not a column: ${m.head.height}px`);
    }

    assert.deepEqual(errors, [], "the page raised no errors");
    console.log("threads head layout checks passed");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
