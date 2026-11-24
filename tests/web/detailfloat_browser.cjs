/* The details panel as a window of its own (claunch-arhf5.2).

   The panel is the reader's reference column, not one of the panes, so it has
   a toggle apart from them: it floats while every pane stays docked, and the
   panes float while it stays in the rail. The toggle stands in the panel's own
   head (claunch-arhf5.1.2), which is also what makes it survive the poll: the
   head is drawn once and the body is what gets rebuilt. This drives the
   shipped app.js in a real browser and checks

     toggle   -- ⇗ float takes the panel out of the rail into #detail-win and
                 puts it back; the rail's drag bar goes with it either way,
                 and the terminal gets the width back;
     apart    -- neither switch moves the other: turning the panel into a
                 window leaves the panes docked, and turning the panes into
                 windows leaves the panel a window;
     window   -- the head drags the box, the grip sizes it, and both write the
                 session's layout so the next visit opens where this one left
                 it;
     borrow   -- a page that borrowed the panel keeps it: the toggle is off
                 while the borrow lasts, and the window never takes the node
                 away from that page;
     per-name -- the switch belongs to the session the rail describes, so
                 walking to a session that never floated it docks it again;
     poll     -- renderSession leaves the head's nodes where they are and
                 rebuilds only the body, so the toggle is still the same
                 element after a poll and a press still lands on it.

   syncSplitPane's own subject is floatpane_check.js; here it is stubbed to
   null so only the details panel's placement is under this harness's eyes.
   Everything else — the markup, the stylesheet, app.js — is the shipped code. */
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../../src/claude_launcher/web/static");

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
    await page.addInitScript(() => { window.setInterval = () => 0; });
    await page.route("http://detailfloat.test/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith("/api/")) return route.fulfill({ json: {} });
      const name = url.pathname === "/" ? "index.html"
        : url.pathname.replace(/^\/static\//, "").replace(/^\//, "");
      let body;
      try { body = fs.readFileSync(path.join(root, name)); }
      catch { return route.fulfill({ status: 404, body: "" }); }
      if (name === "app.js") body = body.toString().replace(/^boot\(\);$/m, '');
      const type = name.endsWith(".js") ? "text/javascript"
        : name.endsWith(".css") ? "text/css" : "text/html";
      return route.fulfill({ body, contentType: type });
    });
    await page.goto("http://detailfloat.test/");

    const setup = await page.evaluate(() => {
      try { localStorage.clear(); } catch { /* storage off */ }
      currentName = "d1";
      currentPage = "terminal";
      sessName = "d1";
      // The panel's own draw, head and body: the toggle is built with the
      // head, so the harness gets it the way the dashboard does rather than
      // by writing markup the shipped code would never produce.
      renderSession({ session: { name: "d1", status: "running", cwd: "/w",
                                 cols: 80, rows: 24 } });
      // The head is up in a live session; this harness is only about the
      // panel, so it shows the bar.
      $("term-header").classList.remove("hidden");
      syncDetailPanel();
      const sw = $("sess-view");
      return {
        chip: !!$("sess-detailfloat"),
        chipInPanel: !!$("sess-detailfloat") && sw.contains($("sess-detailfloat")),
        win: !!$("detail-win"),
        parent: sw.parentNode && sw.parentNode.id,
        toolbarChip: !!$("term-detailfloat"),
        layers: [!!sw.querySelector(".sess-head-layer"), !!sw.querySelector(".sess-body-layer")],
      };
    });
    assert.equal(setup.chip, true, "the panel's head has no float toggle");
    assert.equal(setup.chipInPanel, true, "the float toggle is not inside the panel");
    assert.equal(setup.toolbarChip, false, "the terminal toolbar still carries the panel's toggle");
    assert.deepEqual(setup.layers, [true, true], "the panel is not drawn as a head and a body");
    assert.equal(setup.win, true, "the markup has no details window");
    assert.equal(setup.parent, "layout", `the panel did not start in the rail (${setup.parent})`);

    const stored = () => page.evaluate(() => {
      const key = Object.keys(localStorage).find((k) => k.startsWith("claunch_sesslayout:"));
      return key ? (JSON.parse(localStorage.getItem(key) || "{}")) : {};
    });
    const snap = () => page.evaluate(() => {
      const view = $("sess-view");
      const win = $("detail-win");
      const wr = win.getBoundingClientRect();
      const vr = view.getBoundingClientRect();
      return {
        parent: view.parentNode ? (view.parentNode.id || view.parentNode.className) : null,
        docked: view.classList.contains("docked"),
        floatBody: view.classList.contains("float-body"),
        bodyFloat: document.body.classList.contains("detail-float"),
        splitFloat: document.body.classList.contains("split-float"),
        winHidden: win.classList.contains("hidden"),
        win: { left: Math.round(wr.left), top: Math.round(wr.top),
               w: Math.round(wr.width), h: Math.round(wr.height) },
        view: { right: Math.round(vr.right), bottom: Math.round(vr.bottom) },
        chip: $("sess-detailfloat") ? $("sess-detailfloat").getAttribute("aria-pressed") : null,
        chipDisabled: $("sess-detailfloat") ? !!$("sess-detailfloat").disabled : null,
        splitBar: !$("detail-split").classList.contains("hidden"),
      };
    });

    // ---- the toggle: out of the rail, and back ----
    const docked = await snap();
    assert.equal(docked.docked, true, "a wide screen did not dock the panel");
    assert.equal(docked.winHidden, true, "the details window starts up");
    assert.equal(docked.chip, "false", "the toggle reads pressed before it is");
    assert.equal(docked.splitBar, true, "the rail's drag bar is not up");

    // Driven through the element: the toggle stands in the panel's head, so
    // what is measured here is what the press does.
    await page.evaluate(() => $("sess-detailfloat").click());
    const floating = await snap();
    assert.equal(floating.parent, "detail-win-body",
                 `the panel did not move into its window (${floating.parent})`);
    assert.equal(floating.floatBody, true, "the panel kept the rail's column skin");
    assert.equal(floating.docked, false, "the panel is docked inside a window");
    assert.equal(floating.winHidden, false, "the window did not open");
    assert.equal(floating.bodyFloat, true, "the page did not learn the panel floats");
    assert.equal(floating.splitFloat, false,
                 "the panel's own toggle turned the panes' floating mode on");
    assert.equal(floating.chip, "true", "the toggle did not read pressed");
    assert.equal(floating.splitBar, false, "the rail's drag bar stayed up under a window");
    assert.ok(floating.view.right <= floating.win.w + floating.win.left + 0.5,
              `the panel draws past its window: ${JSON.stringify(floating)}`);
    assert.ok(floating.win.w >= 260, `the window opened too small (${floating.win.w})`);
    const afterToggle = (await stored()).d1;
    assert.equal(afterToggle.detailFloat, true, "the switch was not written to the session's layout");
    assert.ok(afterToggle.detailRect && afterToggle.detailRect.w > 0,
              `the opening box was not written down (${JSON.stringify(afterToggle.detailRect)})`);

    // ---- apart: the panes' own mode does not move the panel ----
    await page.evaluate(() => {
      setSessLayout("d1", { float: true, floatPanes: [] });
      syncDetailPanel();
    });
    const both = await snap();
    assert.equal(both.splitFloat, true, "the panes' floating mode did not turn on");
    assert.equal(both.bodyFloat, true, "the panes' mode closed the details window");
    assert.equal(both.winHidden, false, "the details window went away with the panes' mode");
    assert.equal(both.parent, "detail-win-body", "the panel fell back into the rail");
    await page.evaluate(() => {
      setSessLayout("d1", { float: false, floatPanes: [] });
      syncDetailPanel();
    });

    // ---- the window: its head moves it, its grip sizes it ----
    const head = await page.evaluate(() => {
      const r = $("detail-win").querySelector(".float-win-head").getBoundingClientRect();
      return { x: Math.round(r.left + 40), y: Math.round(r.top + r.height / 2) };
    });
    const beforeDrag = await snap();
    await page.mouse.move(head.x, head.y);
    await page.mouse.down();
    for (let i = 1; i <= 6; i++) await page.mouse.move(head.x - (90 * i) / 6, head.y - (60 * i) / 6);
    await page.mouse.up();
    const moved = await snap();
    assert.ok(Math.abs(moved.win.left - (beforeDrag.win.left - 90)) <= 2,
              `the head did not move the window: ${beforeDrag.win.left} -> ${moved.win.left}`);
    assert.equal(moved.win.w, beforeDrag.win.w, "moving the window resized it");
    const movedRect = (await stored()).d1.detailRect;
    assert.equal(movedRect.w, moved.win.w, "the moved box was not written to the layout");

    const grip = await page.evaluate(() => {
      const r = $("detail-win").querySelector(".split-frame-grip").getBoundingClientRect();
      return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
    });
    await page.mouse.move(grip.x, grip.y);
    await page.mouse.down();
    for (let i = 1; i <= 6; i++) await page.mouse.move(grip.x + (70 * i) / 6, grip.y + (50 * i) / 6);
    await page.mouse.up();
    const sized = await snap();
    assert.ok(sized.win.w > moved.win.w + 40 && sized.win.h > moved.win.h + 20,
              `the grip did not size the window: ${JSON.stringify(moved.win)} -> ${JSON.stringify(sized.win)}`);
    assert.ok(sized.win.left === moved.win.left && Math.abs(sized.win.top - moved.win.top) <= 2,
              "sizing the window moved its opposite corner");

    // ---- borrow: a page that has the panel keeps it ----
    const borrowed = await page.evaluate(() => {
      const slot = document.createElement("div");
      slot.id = "borrow-slot";
      document.getElementById("main").appendChild(slot);
      hostSessDetail(slot, "d1");
      syncDetailPanel();
      const view = $("sess-view");
      return {
        parent: view.parentNode && (view.parentNode.id || view.parentNode.className),
        winHidden: $("detail-win").classList.contains("hidden"),
        chipDisabled: !!$("sess-detailfloat").disabled,
      };
    });
    assert.equal(borrowed.parent, "borrow-slot", "the borrow lost the panel to the window");
    assert.equal(borrowed.winHidden, true, "the details window stayed up over a borrowed panel");
    assert.equal(borrowed.chipDisabled, true, "the toggle is pressable while a page has the panel");
    await page.evaluate(() => {
      releaseSessDetail();
      // releaseSessDetail hands the panel's subject back to what the address
      // names, and this harness's address names nothing: put the subject back
      // by hand, the way walking into a terminal would — which also draws the
      // panel again, head and all (the toggle is in that head now).
      sessName = "d1";
      renderSession({ session: { name: "d1", status: "running", cwd: "/w",
                                 cols: 80, rows: 24 } });
      syncDetailPanel();
    });

    // ---- the window's own `dock` hands it back to the rail ----
    await page.evaluate(() => $("detail-win-dock").click());
    const back = await snap();
    assert.equal(back.parent, "layout", `the panel did not return to the rail (${back.parent})`);
    assert.equal(back.docked, true, "the panel came back without its column skin");
    assert.equal(back.floatBody, false, "the panel kept the window's body class");
    assert.equal(back.bodyFloat, false, "the page still thinks the panel floats");
    assert.equal(back.winHidden, true, "the details window stayed up");
    assert.equal(back.chip, "false", "the toggle still reads pressed");
    assert.equal(back.splitBar, true, "the rail's drag bar did not come back");
    assert.equal((await stored()).d1.detailFloat, false, "docking was not written to the layout");

    // ---- per-name: another session brings its own answer ----
    const other = await page.evaluate(() => {
      setSessLayout("d1", { detailFloat: true });
      syncDetailPanel();
      const first = {
        parent: $("sess-view").parentNode && $("sess-view").parentNode.id,
        winHidden: $("detail-win").classList.contains("hidden"),
      };
      // Walk to a session that never floated it.
      setSessLayout("d2", { detailFloat: false });
      sessName = "d2";
      syncDetailPanel();
      return {
        first,
        second: {
          parent: $("sess-view").parentNode && $("sess-view").parentNode.id,
          winHidden: $("detail-win").classList.contains("hidden"),
        },
      };
    });
    assert.equal(other.first.parent, "detail-win-body", "the toggle did not reopen the window");
    assert.equal(other.second.parent, "layout", "another session's panel stayed a window");
    assert.equal(other.second.winHidden, true, "another session's window stayed up");

    // ---- poll: the head keeps its nodes, the values in it still move ----
    // This is the half of claunch-arhf5.1.2 the toggle rides on: a press is
    // bound when the head is built, so a head rebuilt every two seconds would
    // drop the press that was in flight. Three polls, one of them carrying a
    // value that changed, and the toggle is still the element it was.
    const polled = await page.evaluate(() => {
      setSessLayout("d1", { detailFloat: false });
      sessName = "d1";
      syncDetailPanel();
      const view = $("sess-view");
      const head = view.querySelector(".sess-head-layer");
      const chip = $("sess-detailfloat");
      const data = { session: { name: "d1", status: "running", cwd: "/w",
                                cols: 80, rows: 24 } };
      renderSession(data);
      renderSession(data);
      const quiet = view.querySelector(".sess-head-layer") === head
        && $("sess-detailfloat") === chip;
      renderSession({ session: { ...data.session, status: "idle" } });
      const badge = head && head.querySelector('[data-sess-part="status"]');
      return {
        quiet,
        headSame: view.querySelector(".sess-head-layer") === head,
        chipSame: $("sess-detailfloat") === chip,
        chipInHead: !!head && head.contains($("sess-detailfloat")),
        status: badge ? badge.textContent : null,
        body: !!view.querySelector(".sess-body-layer"),
      };
    });
    assert.equal(polled.quiet, true, "a quiet poll replaced the head's nodes");
    assert.equal(polled.headSame, true, "a poll that changed the status replaced the head");
    assert.equal(polled.chipSame, true, "the float toggle was replaced by the poll");
    assert.equal(polled.chipInHead, true, "the float toggle left the panel's head");
    assert.equal(polled.status, "idle", "the status in the head did not follow the poll");
    assert.equal(polled.body, true, "the panel lost its body layer");
    await page.evaluate(() => $("sess-detailfloat").click());
    const afterPoll = await snap();
    assert.equal(afterPoll.parent, "detail-win-body",
                 "the toggle that survived the poll stopped moving the panel");
    assert.equal(afterPoll.chip, "true", "the surviving toggle did not read pressed");

    console.log("ok: the details panel floats on its own toggle");
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
