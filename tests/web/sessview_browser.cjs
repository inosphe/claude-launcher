/* The session's view, remembered per session, and the split pane under the
   HTML view (claunch-br7qh), in the whole app against a fixture daemon:
   picking HTML on s1, looking at s2 and following s1's rail link back lands
   on s1's conversation page; the split pane opened there sits between the
   conversation and the session line, and its bar resizes the two. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const {chromium} = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const {safeListen} = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const sessions = ["s1", "s2"].map(name => ({name, status: "exited", exit_code: 0,
  cwd: "/repo", harness: "codex", profile: "codex"}));
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = {version: "fixture", boot_id: "test"};
    if (url.pathname === "/api/sessions") data = {sessions};
    if (url.pathname.endsWith("/capture")) data = {lines: []};
    if (url.pathname.endsWith("/transcript")) data = {records: [], more: false};
    if (url.pathname.endsWith("/threads")) data = {threads: []};
    res.end(JSON.stringify(data)); return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});
const box = (page, sel) => page.locator(sel).evaluate(n => {
  const r = n.getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, height: r.height};
});
const rect = (page, sel) => page.locator(sel).evaluate(n => {
  const r = n.getBoundingClientRect();
  return {top: r.top, left: r.left, right: r.right, bottom: r.bottom,
          width: r.width, height: r.height};
});
(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({headless: true}));
  try {
    // Wide enough that the threads button stays on the toolbar row: the row
    // peels its controls into the overflow menu from the right as the column
    // narrows (toolbar.js), and at 1440 the threads button is in that menu --
    // hidden, so the click below could never land. What this harness holds is
    // the view memory and the split pane, not when a button leaves the row;
    // toolbar_browser.cjs measures that.
    const page = await browser.newPage({viewport: {width: 2600, height: 900}});
    // The pane buttons are the sources of the header's one pane list
    // (claunch-u7mcb.6) and never on the bar: a pane opens from that list.
    const openFromList = async (id) => {
      await page.locator("#term-panesbtn").click();
      await page.locator(`#pane-menu .pane-menu-item[data-pane="${id}"]`).click();
    };
    const errors = []; page.on("pageerror", e => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture"));
    // The rail's default filter holds running, hold, delayed and paused, so an
    // ended session is drawn and then filtered out. Both fixture sessions are
    // exited; ask for the category they land in (killed) or the row is never
    // visible to click.
    await page.addInitScript(() => localStorage.setItem("claunch_session_filter:/",
      JSON.stringify(["running", "hold", "delayed", "paused", "killed"])));
    await page.goto(`http://127.0.0.1:${server.address().port}/#/s/s1`);
    await page.locator('#session-list li.sess-card[data-name="s1"]').waitFor();

    // HTML on s1, then s2 by its rail row, then s1 by its rail row.
    await page.locator('#term-view label:has(input[value="html"])').click();
    await page.waitForFunction(() => location.hash.startsWith("#/log/s1"));
    await page.locator('#session-list li.sess-card[data-name="s2"]').click({position: {x: 30, y: 10}});
    await page.waitForFunction(() => location.hash.startsWith("#/s/s2"));
    // s2 has no choice of its own: its terminal.
    await page.waitForFunction(() =>
      document.querySelector('input[name="term-view"][value="cli"]').checked);
    await page.locator('#session-list li.sess-card[data-name="s1"]').click({position: {x: 30, y: 10}});
    await page.waitForFunction(() => location.hash.startsWith("#/log/s1"));
    await page.waitForFunction(() =>
      document.querySelector('input[name="term-view"][value="html"]').checked);
    assert.ok(!await page.locator('#term-header').evaluate(n => n.classList.contains("hidden")),
              "the session header stays up on the HTML view it was routed to");
    assert.ok(await page.locator('#log-view').evaluate(n => n.classList.contains("in-session")));

    // Back from there goes to s2, not through a #/s/s1 the reader never saw.
    await page.goBack();
    await page.waitForFunction(() => location.hash.startsWith("#/s/s2"));
    await page.goForward();
    await page.waitForFunction(() => location.hash.startsWith("#/log/s1"));
    // ...and is s1's HTML view again, though s2 was attached on the way.
    await page.waitForFunction(() => !document.getElementById("term-header").classList.contains("hidden")
      && document.getElementById("log-view").classList.contains("in-session"));

    // The threads pane, opened on the HTML view.
    await openFromList("term-threadsbtn");
    await page.waitForFunction(() => !document.getElementById("term-wf").classList.contains("hidden"));
    const log = await box(page, "#log-view");
    const bar = await box(page, "#term-split");
    const pane = await box(page, "#term-wf");
    const composer = await box(page, "#term-composer");
    assert.ok(log.height > 80 && pane.height > 80, JSON.stringify({log, pane}));
    assert.ok(log.bottom <= bar.top + 1 && bar.bottom <= pane.top + 1 && pane.bottom <= composer.top + 1,
              "conversation, bar, pane, session line — top to bottom: " +
              JSON.stringify({log, bar, pane, composer}));
    const ratio = log.height / (log.height + pane.height);
    assert.ok(Math.abs(ratio - 0.6) < 0.05, `default share ${ratio}`);

    // Drag the bar down: the conversation grows, the choice is kept.
    const x = 700, y = bar.top + bar.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x, y + 120, {steps: 6});
    await page.mouse.up();
    const log2 = await box(page, "#log-view");
    assert.ok(log2.height > log.height + 60, JSON.stringify({before: log, after: log2}));
    const kept = await page.evaluate(() => JSON.parse(localStorage.getItem("claunch_sesslayout:/")).s1);
    assert.equal(kept.view, "html");
    assert.equal(kept.pane, "threads");
    assert.ok(kept.split && kept.ratio > 0.62, JSON.stringify(kept));

    // CLI keeps the same pane under the terminal; the choice flips to cli.
    await page.locator('#term-view label:has(input[value="cli"])').click();
    await page.waitForFunction(() => location.hash.startsWith("#/s/s1"));
    assert.ok(!await page.locator('#term-wf').evaluate(n => n.classList.contains("hidden")));
    // Written by route() on the hashchange, which lands after the address.
    await page.waitForFunction(() =>
      JSON.parse(localStorage.getItem("claunch_sesslayout:/")).s1.view === "cli");

    /* --- floating mode (claunch-xkw8o, claunch-arhf5) ---------------------
       One pane floating means all of them do: the pane becomes a window on a
       canvas, the session itself is one more window on the same canvas, and
       another pane opens beside the first instead of replacing it. */
    const floatBox = page.locator("#term-wf .split-frame-floatbox");
    assert.ok(await floatBox.count() === 1, "the pane's head carries the float checkbox");
    await floatBox.check();
    await page.waitForFunction(() =>
      document.body.classList.contains("split-float"));
    assert.ok(await page.locator("#term-split").evaluate(n => n.classList.contains("hidden")),
              "floating: the bar is gone (there is no boundary left to drag)");
    const threadsWin = page.locator('#term-wf .float-win[data-kind="threads"]');
    await threadsWin.waitFor();
    assert.equal(await threadsWin.evaluate(n => getComputedStyle(n).position),
                 "absolute", "floating: the pane is a box over the canvas");
    // The session is a window too, and the terminal lives inside it.
    await page.waitForFunction(() =>
      document.getElementById("term-session")
      && !document.getElementById("term-session").classList.contains("hidden"));
    assert.ok(await page.evaluate(() =>
      document.getElementById("terminal").parentElement.id === "term-session-body"),
      "floating: the terminal moved into the session's own window");
    const composerFloat = await box(page, "#term-composer");
    const mainFloat = await box(page, "#main");
    assert.ok(Math.abs(composerFloat.bottom - mainFloat.bottom) < 1.5,
              "the input line stays the column's bottom row: "
              + JSON.stringify({line_bottom: composerFloat.bottom, main_bottom: mainFloat.bottom}));
    const threadsRect = await rect(page, '#term-wf .float-win[data-kind="threads"]');
    assert.ok(threadsRect.bottom <= composerFloat.top + 1,
              "a pane window opens clear of the input line: "
              + JSON.stringify({win: threadsRect, line: composerFloat}));

    // A second pane opens beside the first — nothing is exclusive here.
    await openFromList("term-splitbtn");
    await page.waitForFunction(() =>
      document.querySelectorAll("#term-wf .float-win").length === 2);
    const runWin = page.locator('#term-wf .float-win[data-kind="run"]');
    await runWin.waitFor();
    assert.ok(await page.locator("#term-splitbtn").evaluate(n => n.getAttribute("aria-pressed") === "true")
              && await page.locator("#term-threadsbtn").evaluate(n => n.getAttribute("aria-pressed") === "true"),
              "both open panes read pressed at once");
    assert.ok(await threadsWin.count() === 1,
              "opening a second pane does not replace the first");

    // Pressing a window raises it above the others.
    const runZ = await runWin.evaluate(n => Number(getComputedStyle(n).zIndex));
    // Press a part of the lower window the upper one does not cover: the
    // cascade leaves a strip along its right and bottom edges showing.
    const under = await rect(page, '#term-wf .float-win[data-kind="threads"]');
    await page.mouse.click(under.left + 40, under.bottom - 10);
    const threadsZ = await threadsWin.evaluate(n => Number(getComputedStyle(n).zIndex));
    assert.ok(threadsZ > runZ,
              "pressing a window brings it to the front: "
              + JSON.stringify({threads: threadsZ, run: runZ}));

    // Press the run window's head — it is the upper-left one, so its head is
    // clear — and it comes to the front for the sizing below. The threads
    // window overlaps its bottom-right corner.
    const runHead = await rect(page, '#term-wf .float-win[data-kind="run"] .split-frame-head');
    await page.mouse.click(runHead.left + 30, runHead.top + 6);
    assert.ok(await runWin.evaluate(n => Number(getComputedStyle(n).zIndex)) > threadsZ,
              "pressing it again puts it back on top");
    // Drag it in off the corner first: the Operator's floating button sits in
    // the bottom-right of the viewport, over that window's grip.
    await page.mouse.move(runHead.left + 30, runHead.top + 6);
    await page.mouse.down();
    await page.mouse.move(runHead.left - 400, runHead.top - 160, {steps: 6});
    await page.mouse.up();

    // Sizing a pane window does not touch the session's window.
    const termWinBefore = await rect(page, "#term-session");
    const runRectBefore = await rect(page, '#term-wf .float-win[data-kind="run"]');
    const paneGrip = await rect(page, '#term-wf .float-win[data-kind="run"] .split-frame-grip');
    await page.mouse.move(paneGrip.left + paneGrip.width / 2, paneGrip.top + paneGrip.height / 2);
    await page.mouse.down();
    await page.mouse.move(paneGrip.left + paneGrip.width / 2 - 120,
                          paneGrip.top + paneGrip.height / 2 - 80, {steps: 6});
    await page.mouse.up();
    const runRect2 = await rect(page, '#term-wf .float-win[data-kind="run"]');
    const termWinAfter = await rect(page, "#term-session");
    assert.ok(runRect2.width < runRectBefore.width - 60
              && runRect2.height < runRectBefore.height - 40,
              "the grip sizes the pane window: "
              + JSON.stringify({before: runRectBefore, after: runRect2}));
    assert.ok(Math.abs(termWinAfter.width - termWinBefore.width) < 1
              && Math.abs(termWinAfter.height - termWinBefore.height) < 1,
              "sizing a pane window leaves the session's window alone: "
              + JSON.stringify({before: termWinBefore, after: termWinAfter}));

    // Closing one window leaves the other up.
    await page.locator('#term-wf .float-win[data-kind="threads"] .split-frame-close').click();
    await page.waitForFunction(() =>
      document.querySelectorAll("#term-wf .float-win").length === 1);
    assert.ok(await page.locator('#term-wf .float-win[data-kind="run"]').count() === 1,
              "the window that was not closed is still up");
    assert.ok(await page.locator("#term-threadsbtn").evaluate(n => n.getAttribute("aria-pressed") === "false"),
              "...and its button reads off");

    // The session's own window has a grip of its own: sizing it resizes the
    // terminal inside it (the point of the session being a window).
    const sessGrip = await rect(page, "#term-session .split-frame-grip");
    const termInnerBefore = await rect(page, "#terminal");
    await page.mouse.move(sessGrip.left + sessGrip.width / 2, sessGrip.top + sessGrip.height / 2);
    await page.mouse.down();
    await page.mouse.move(sessGrip.left + sessGrip.width / 2 - 160,
                          sessGrip.top + sessGrip.height / 2 - 100, {steps: 6});
    await page.mouse.up();
    const termInnerAfter = await rect(page, "#terminal");
    assert.ok(termInnerAfter.width < termInnerBefore.width - 80,
              "the session's grip sizes it, and the terminal with it: "
              + JSON.stringify({before: termInnerBefore, after: termInnerAfter}));

    const floated = await page.evaluate(() => JSON.parse(localStorage.getItem("claunch_sesslayout:/")).s1);
    assert.equal(floated.float, true);
    assert.deepEqual(floated.floatPanes, ["run"]);
    assert.ok(floated.floats.run.w > 0 && floated.termRect.w > 0,
              "both the pane's box and the session's are remembered: " + JSON.stringify(floated));

    // The mode and the boxes survive a reload.
    await page.reload();
    await page.waitForFunction(() =>
      document.body.classList.contains("split-float"));
    await page.locator('#term-wf .float-win[data-kind="run"] .split-frame-body').waitFor();
    assert.ok(await page.evaluate(() =>
      document.getElementById("terminal").parentElement.id === "term-session-body"),
      "the session is a window again after a reload");
    const runRect3 = await rect(page, '#term-wf .float-win[data-kind="run"]');
    assert.ok(Math.abs(runRect3.width - runRect2.width) < 2
              && Math.abs(runRect3.height - runRect2.height) < 2,
              "the pane window's box is remembered: " + JSON.stringify({before: runRect2, after: runRect3}));

    // Unchecking the box on a window docks that pane and ends the mode.
    await page.locator('#term-wf .float-win[data-kind="run"] .split-frame-floatbox').uncheck();
    await page.waitForFunction(() =>
      !document.body.classList.contains("split-float"));
    assert.ok(!await page.locator("#term-split").evaluate(n => n.classList.contains("hidden")),
              "docked again: the bar is back");
    assert.ok(await page.evaluate(() =>
      document.getElementById("terminal").parentElement.id !== "term-session-body"),
      "docked again: the terminal is back in the column");
    const barBack = await box(page, "#term-split");
    const paneBack = await box(page, "#term-wf");
    assert.ok(barBack.bottom <= paneBack.top + 1,
              "docked again: the pane is under the bar, not over the terminal: "
              + JSON.stringify({barBack, paneBack}));

    /* --- what a press may and may not take down (claunch-arhf5 review) ----
       A window keeps its own key as its contents change tabs, a conversation
       button over "both" leaves the other windows up, and no window reaches
       above the canvas into the session's head. (The reader's own openings —
       a new question, a plan decision — are measured in floatpane_check.) */
    await page.locator("#term-wf .split-frame-floatbox").check();
    await page.waitForFunction(() =>
      document.body.classList.contains("split-float"));
    await openFromList("term-threadsbtn");
    await page.waitForFunction(() =>
      !!document.querySelector('#term-wf .float-win[data-kind="threads"]'));
    // The talk window's tabs: both columns in the same window, same host.
    const talkWin = page.locator('#term-wf .float-win[data-kind="threads"]');
    const talkBoxBefore = await rect(page, '#term-wf .float-win[data-kind="threads"]');
    await talkWin.locator('.talk-tab[data-mode="both"]').click();
    await page.waitForFunction(() =>
      !!document.querySelector('#term-wf .float-win[data-kind="both"]'));
    assert.equal(await page.locator('#term-wf .float-win[data-kind="threads"]').count(), 0,
                 "the tab press renames the window instead of opening a second one");
    const talkBoxAfter = await rect(page, '#term-wf .float-win[data-kind="both"]');
    assert.ok(Math.abs(talkBoxAfter.width - talkBoxBefore.width) < 1
              && Math.abs(talkBoxAfter.height - talkBoxBefore.height) < 1,
              "the tab press does not move or resize the window: "
              + JSON.stringify({before: talkBoxBefore, after: talkBoxAfter}));
    // Its head still drags it, and the box lands under the kind it has now.
    // The head's left half is the tabs here (the conversation pane puts them
    // there), so the grab is the strip between them and the head's controls.
    const headRect = await rect(page, '#term-wf .float-win[data-kind="both"] .split-frame-head');
    const tabsRect = await rect(page, '#term-wf .float-win[data-kind="both"] .talk-tabs');
    const ctlRect = await rect(page, '#term-wf .float-win[data-kind="both"] .split-frame-ctl');
    const grabX = tabsRect.right + 20;
    assert.ok(grabX < ctlRect.left,
              "the head has room to grab between the tabs and its controls: "
              + JSON.stringify({tabs: tabsRect.right, ctl: ctlRect.left}));
    await page.mouse.move(grabX, headRect.top + headRect.height / 2);
    await page.mouse.down();
    await page.mouse.move(grabX - 180, headRect.top + headRect.height / 2 + 90, {steps: 6});
    await page.mouse.up();
    const talkBoxMoved = await rect(page, '#term-wf .float-win[data-kind="both"]');
    assert.ok(Math.abs(talkBoxMoved.left - talkBoxAfter.left) > 100,
              "the renamed window drags as itself: "
              + JSON.stringify({before: talkBoxAfter, after: talkBoxMoved}));
    const moved = await page.evaluate(() => JSON.parse(localStorage.getItem("claunch_sesslayout:/")).s1);
    assert.ok(moved.floats.both && moved.floats.both.w > 0
              && !(moved.floats.threads && moved.floats.threads.w > 0),
              "the box is written under the window's new kind: " + JSON.stringify(moved.floats));
    assert.deepEqual(moved.floatPanes.slice().sort(), ["both", "run"],
                     "the layout's open windows moved with it too");

    // Pressing ? questions over the "both" window takes that column down and
    // leaves the run window — the others are not collateral.
    await openFromList("term-qabtn");
    await page.waitForFunction(() =>
      !!document.querySelector('#term-wf .float-win[data-kind="threads"]'));
    assert.equal(await page.locator('#term-wf .float-win[data-kind="run"]').count(), 1,
                 "a conversation button over 'both' leaves the other windows up");
    const afterPress = await page.evaluate(() => JSON.parse(localStorage.getItem("claunch_sesslayout:/")).s1);
    assert.deepEqual(afterPress.floatPanes.slice().sort(), ["run", "threads"],
                     "one column of 'both' stays, as the other column's window");

    // Nothing reaches above the canvas: a remembered box taller than the
    // column is cut to the canvas, and the cut is not written back.
    await page.evaluate(() => {
      const all = JSON.parse(localStorage.getItem("claunch_sesslayout:/"));
      all.s1.termRect = { w: 700, h: 5000, right: 12, bottom: 100 };
      localStorage.setItem("claunch_sesslayout:/", JSON.stringify(all));
    });
    await page.reload();
    await page.waitForFunction(() => document.body.classList.contains("split-float"));
    await page.locator('#term-wf .float-win[data-kind="run"] .split-frame-body').waitFor();
    const head = await rect(page, "#term-header");
    const sessTall = await rect(page, "#term-session");
    assert.ok(sessTall.top >= head.bottom - 1,
              "a tall session window stops at its head: "
              + JSON.stringify({head: head.bottom, win_top: sessTall.top}));
    assert.ok(await page.evaluate(() => {
      const b = document.getElementById("term-title").getBoundingClientRect();
      const el = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
      return !!el && !!el.closest("#term-header");
    }), "the session's header is still what the reader presses");
    const keptTall = await page.evaluate(() => JSON.parse(localStorage.getItem("claunch_sesslayout:/")).s1);
    assert.equal(keptTall.termRect.h, 5000,
                 "the box was cut to the canvas, not written down at the cut: "
                 + JSON.stringify(keptTall.termRect));

    // A window parked at the canvas top on a taller screen keeps a large
    // bottom offset; the same numbers on a shorter one would carry it up over
    // the head, so the canvas bounds the offset as well as the height.
    await page.evaluate(() => {
      const all = JSON.parse(localStorage.getItem("claunch_sesslayout:/"));
      all.s1.floats = {...all.s1.floats, run: {w: 400, h: 160, right: 40, bottom: 600}};
      localStorage.setItem("claunch_sesslayout:/", JSON.stringify(all));
    });
    await page.setViewportSize({width: 1100, height: 600});
    await page.reload();
    await page.waitForFunction(() => document.body.classList.contains("split-float"));
    await page.locator('#term-wf .float-win[data-kind="run"]').waitFor();
    const shortHead = await rect(page, "#term-header");
    const shortRun = await rect(page, '#term-wf .float-win[data-kind="run"]');
    assert.ok(shortRun.top >= shortHead.bottom - 1,
              "a window kept at the canvas top stays under it on a shorter screen: "
              + JSON.stringify({head: shortHead.bottom, win_top: shortRun.top}));
    const covered = await page.evaluate(() => {
      // Buttons the toolbar folded away have no box; a point taken from one
      // would be (0, 0) and say nothing about what the head can be pressed on.
      const btns = [...document.querySelectorAll("#term-header button")]
        .filter((b) => b.getBoundingClientRect().width > 0);
      return btns.map((b) => {
        const r = b.getBoundingClientRect();
        const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        const on = el ? (el.closest(".float-win") ? "win"
                        : (el.closest("#term-header") ? "head" : String(el.className))) : "none";
        return {id: b.id || b.textContent.trim().slice(0, 12), hit: on};
      }).filter((x) => x.hit !== "head");
    });
    assert.deepEqual(covered, [], "no window covers a button of the session's header");

    assert.deepEqual(errors, []);
    console.log("session view browser checks passed");
  } finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
})().catch(e => { console.error(e); process.exitCode = 1; server.close(); });
