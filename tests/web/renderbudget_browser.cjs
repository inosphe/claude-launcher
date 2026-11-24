/* The floating canvas draws only part of what is up on it (claunch-arhf5.3).

   Several windows can be open at once (claunch-arhf5). Each live one keeps
   drawing — the session's window owns a live terminal stream, a pane window
   polls and rebuilds itself — and the daemon carries sixteen streams on one
   control socket (daemon/channel.py MAX_CHANNELS). The page therefore keeps a
   budget: at most N windows draw at a time (five unless the reader sets
   another number per session), the rest are suspended, and a suspended window
   is the last frame it drew plus the press that brings it back.

   What this measures, on the shipped app.js in Chromium:

     default -- five windows draw; a sixth, opened last, is born suspended and
                shows the badge, while the five that were up keep drawing;
     frame   -- a suspended window keeps what it had drawn (its content is
                still there, unchanged) and the badge sits over its body;
     press   -- pressing a suspended window makes it live and gives up the
                slot of the window touched longest ago, never the pressed one;
     stream  -- the session's window is the one with a stream: suspending it
                closes the link, resuming it opens one again;
     state   -- a session's state buys no slot and costs none: a held session's
                windows draw under the same budget as any other's, and a press
                under it stands through the next poll (claunch-gptzz.1). A
                press also takes its slot under the budget the reader set, not
                the default;
     press2  -- the budget's own two presses move it (five to four suspends
                one more window) and the number is written per session;
     zoom    -- the session's text-size pill is in the session window's head
                while the session floats and back in the header when it docks
                (claunch-arhf5.4).

   boot() is stripped and every /api read is answered with {}, so nothing here
   talks to a daemon; the windows are opened through the shipped paths
   (openSessionWindow, ensureFloatWin) and the budget is the shipped code. */
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../../src/claude_launcher/web/static");
// The session poll's answer, moved by the test: the asleep/wake section goes
// through refreshSessions, because that poll is what carries a session's
// state into the page.
let rail = { sessions: [] };

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    await page.addInitScript(() => { window.setInterval = () => 0; });
    await page.route("http://budget.test/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === "/api/sessions") return route.fulfill({ json: rail });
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
    await page.goto("http://budget.test/");

    const setup = await page.evaluate(() => {
      window.__errors = [];
      try { localStorage.clear(); } catch { /* storage off */ }
      syncSplitPane = () => {};              // the reconcile is this harness's
      currentName = "budget";
      document.getElementById("term-wf").classList.remove("hidden");
      document.body.classList.add("split-float");
      paintFloatTop();
      // The stream the session window spends: counted instead of opened.
      window.__calls = { close: 0, open: 0 };
      ws = { readyState: 1 };
      closeLink = () => { window.__calls.close += 1; ws = null; };
      openSocket = () => { window.__calls.open += 1; ws = { readyState: 1 }; };
      // The session's window, then four pane windows: five live.
      openSessionWindow("budget");
      for (const kind of ["run", "sims", "category", "chart"]) ensureFloatWin(kind);
      syncRenderBudget();
      return { budget: renderBudgetFor("budget"), live: [...document.querySelectorAll(".float-win")].length };
    });
    assert.equal(setup.budget, 5, `the default budget is ${setup.budget}, not 5`);

    const snap = () => page.evaluate(() => {
      const winKey = (n) => (n.id === "term-session" ? "session" : n.dataset.kind);
      const wins = [...document.querySelectorAll(".float-win")].filter((n) => !n.classList.contains("hidden"));
      const out = {};
      for (const n of wins) {
        const badge = n.querySelector(":scope > .win-pause");
        out[winKey(n)] = {
          suspended: n.classList.contains("win-suspended"),
          badge: !!(badge && badge.getClientRects().length),
          badgeText: badge ? badge.textContent.trim() : null,
          hasBody: !!n.querySelector(".float-win-body, .split-frame-body"),
          z: parseInt(getComputedStyle(n).zIndex, 10) || 0,
        };
      }
      let budget = null;
      try {
        const key = Object.keys(localStorage).find((k) => k.startsWith("claunch_sesslayout:"));
        const all = key ? JSON.parse(localStorage.getItem(key) || "{}") : {};
        budget = (all.budget || {}).budget ?? null;
      } catch { /* storage off */ }
      return {
        wins: out,
        level: (document.getElementById("term-budget-level") || {}).textContent || "",
        calls: { ...window.__calls },
        budget,
        errors: window.__errors,
      };
    });

    // ---- default: five draw, the sixth is born suspended ----
    const five = await snap();
    assert.deepEqual(Object.keys(five.wins).sort(),
                     ["category", "chart", "run", "session", "sims"],
                     `the canvas holds ${JSON.stringify(Object.keys(five.wins))}`);
    assert.equal(Object.values(five.wins).filter((w) => w.suspended).length, 0,
                 "a window was suspended while the budget had room");
    assert.equal(five.level, "5/5", `the readout says ${five.level}, not 5/5`);

    await page.evaluate(() => { ensureFloatWin("plan"); syncRenderBudget(); });
    const six = await snap();
    const live = Object.entries(six.wins).filter(([, w]) => !w.suspended).map(([k]) => k);
    const paused = Object.entries(six.wins).filter(([, w]) => w.suspended).map(([k]) => k);
    assert.equal(live.length, 5, `six windows left ${live.length} drawing: ${JSON.stringify(live)}`);
    assert.deepEqual(paused, ["session"],
                   `the window given up was ${JSON.stringify(paused)}, not the one touched longest ago`);
    assert.equal(six.wins.session.badge, true, "a suspended window shows no badge");
    assert.equal(six.wins.session.badgeText, "paused — press to resume",
                 `the badge reads ${JSON.stringify(six.wins.session.badgeText)}`);
    assert.equal(six.wins.session.hasBody, true, "a suspended window lost the frame it drew");
    assert.equal(six.level, "5/5", `the readout says ${six.level}, not 5/5 with one window paused`);

    // ---- press: the pressed window draws, the longest-untouched gives up ----
    await page.evaluate(() => {
      const win = document.getElementById("term-session");
      win.querySelector(":scope > .win-pause").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const pressed = await snap();
    assert.equal(pressed.wins.session.suspended, false, "the pressed window stayed suspended");
    assert.equal(pressed.wins.session.badge, false, "the badge stayed after the resume");
    assert.equal(pressed.wins.run.suspended, true,
                 `the slot came from ${JSON.stringify(Object.entries(pressed.wins).filter(([, w]) => w.suspended).map(([k]) => k))}, not the run window touched first`);

    // A window touched again is the newest, so the next press takes another.
    await page.evaluate(() => { raiseFloatWin(document.querySelector('.float-win[data-kind="run"]')); });
    const raised = await snap();
    assert.equal(raised.wins.run.suspended, false, "raising a suspended window did not resume it");
    assert.equal(raised.wins.sims.suspended, true, "the raised window did not take a slot from another");

    // ---- the session window is the one with a stream ----
    const streams = await snap();
    assert.equal(streams.calls.close, 1,
                 `suspending the session window closed the link ${streams.calls.close} time(s)`);
    await page.evaluate(() => {
      const win = document.getElementById("term-session");
      if (win.classList.contains("win-suspended")) {
        win.querySelector(":scope > .win-pause").dispatchEvent(new MouseEvent("click", { bubbles: true }));
      } else {
        suspendFloatWin("session");
        window.__calls.closeBefore = window.__calls.close;
      }
    });
    const resumed = await page.evaluate(() => {
      suspendFloatWin("session");
      const closed = window.__calls.close;
      resumeFloatWin("session");
      return { closed, opened: window.__calls.open, suspended: winSuspended("session") };
    });
    assert.ok(resumed.opened >= 1, "resuming the session window did not open a link");
    assert.equal(resumed.suspended, false, "the session window stayed suspended after the resume");

    // ---- a session's state does not buy or cost a slot ----
    // Driven through the poll, not by calling syncRenderBudget here: the
    // question is whether a state change that arrives on /api/sessions moves
    // the budget on its own (claunch-arhf5.3 review). Every other trigger is a
    // window or a press, so a hand call would measure the wrong door.
    //
    // held and paused used to be special: such a session's windows were all
    // suspended and cost no slot. That let the state take every window down and
    // a press could not keep one up — the next poll closed it again
    // (claunch-gptzz.1). Now the windows are counted like any other's.
    rail = { sessions: [{ name: "budget", status: "exited", held_at: "2026-11-13T00:00:00Z" }] };
    const held = await page.evaluate(async () => {
      await refreshSessions({ direct: true });
      const wins = [...document.querySelectorAll(".float-win")]
        .filter((n) => !n.classList.contains("hidden"));
      const level = (document.getElementById("term-budget-level") || {}).textContent || "";
      return {
        level,
        budget: renderBudgetFor("budget"),
        live: wins.filter((n) => !n.classList.contains("win-suspended")).length,
        open: wins.length,
      };
    });
    // Six windows are up from the press section, so budget 5 leaves exactly one
    // suspended — the same one any other session's state would leave. Held used
    // to mean zero live.
    assert.equal(held.level, "5/5",
                 `a held session's readout says ${held.level}, not 5/5 — its state changed the budget`);
    assert.equal(held.live, held.budget,
                 `a held session left ${held.live} of ${held.open} windows drawing under budget ${held.budget}; its state must not cost a slot`);

    // ---- and the press under it holds: the same poll does not close it ----
    // The churn claunch-gptzz.1 removed. Pressing a suspended window brought it
    // back only until the next poll re-applied the session's state; now the
    // poll re-applies nothing but the budget, so the press stands.
    const pressedUnderHold = await page.evaluate(async () => {
      const suspendedWin = [...document.querySelectorAll(".float-win")]
        .find((n) => !n.classList.contains("hidden") && n.classList.contains("win-suspended"));
      if (!suspendedWin) return { skipped: true };
      const badge = suspendedWin.querySelector(":scope > .win-pause");
      if (badge) badge.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      const afterPress = suspendedWin.classList.contains("win-suspended");
      await refreshSessions({ direct: true });
      return { skipped: false, afterPress, afterPoll: suspendedWin.classList.contains("win-suspended") };
    });
    assert.equal(pressedUnderHold.skipped, false, "no suspended window was up to press");
    assert.equal(pressedUnderHold.afterPress, false, "the press did not resume the window");
    assert.equal(pressedUnderHold.afterPoll, false,
                 "the next poll suspended a window the reader had just pressed — the session's state still governs the budget");

    // ---- the press never widens a budget the reader lowered ----
    // Back to a running record first: this section is about the budget the pool
    // remembers, not about a session's state.
    rail = { sessions: [{ name: "budget", status: "running" }] };
    const narrowed = await page.evaluate(async () => {
      await refreshSessions({ direct: true });
      setRenderBudget("budget", 2);
      const liveNow = () => [...document.querySelectorAll(".float-win")]
        .filter((n) => !n.classList.contains("hidden") && !n.classList.contains("win-suspended")).length;
      const before = liveNow();
      const victim = [...document.querySelectorAll(".float-win")]
        .find((n) => !n.classList.contains("hidden") && n.classList.contains("win-suspended"));
      if (victim) {
        const badge = victim.querySelector(":scope > .win-pause");
        if (badge) badge.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      }
      const after = liveNow();
      setRenderBudget("budget", 5);
      // Only a press brings a window back, so put the ones this section took
      // down back up: the later sections measure the budget's own presses and
      // assume a full canvas.
      for (const n of [...document.querySelectorAll(".float-win")]) {
        if (!n.classList.contains("hidden") && n.classList.contains("win-suspended")) {
          const badge = n.querySelector(":scope > .win-pause");
          if (badge) badge.dispatchEvent(new MouseEvent("click", { bubbles: true }));
        }
      }
      return { before, after, restored: liveNow() };
    });
    assert.equal(narrowed.before, 2,
                 `budget 2 left ${narrowed.before} windows drawing, not 2`);
    assert.equal(narrowed.after, 2,
                 `pressing one window at budget 2 left ${narrowed.after} drawing — a press raised the budget`);

    // ---- the budget's own presses, and the number is the session's ----
    const budget = await page.evaluate(() => {
      sessionsCache = [];
      syncRenderBudget();
      document.getElementById("term-budget-out").click();
      const four = [renderBudgetFor("budget"), document.getElementById("term-budget-level").textContent];
      for (let i = 0; i < 12; i++) document.getElementById("term-budget-out").click();
      const floor = renderBudgetFor("budget");
      for (let i = 0; i < 20; i++) document.getElementById("term-budget-in").click();
      const ceiling = renderBudgetFor("budget");
      let stored = null;
      try {
        const key = Object.keys(localStorage).find((k) => k.startsWith("claunch_sesslayout:"));
        stored = key ? (JSON.parse(localStorage.getItem(key) || "{}").budget || {}).budget : null;
      } catch { /* storage off */ }
      return { four, floor, ceiling, stored };
    });
    assert.equal(budget.four[0], 4, `the − press left the budget at ${budget.four[0]}`);
    assert.equal(budget.four[1], "4/4", `the readout says ${budget.four[1]} after −`);
    assert.equal(budget.floor, 1, `the smallest budget is ${budget.floor}, not 1`);
    assert.equal(budget.ceiling, 16, `the largest budget is ${budget.ceiling}, not 16`);
    assert.equal(budget.stored, 16, `the budget was not written to the session's layout (${budget.stored})`);

    // ---- the session's text-size pill rides with the window ----
    const zoom = await page.evaluate(() => {
      const pill = () => document.querySelector(".term-zoom");
      const inWin = () => !!document.querySelector("#term-session .float-win-head .term-zoom");
      const inHead = () => !!document.querySelector("#term-header > .term-zoom");
      // openSessionWindow ran in the setup; the pill must already be up there.
      const floated = { win: inWin(), head: inHead() };
      closeSessionWindow();
      const docked = { win: inWin(), head: inHead() };
      openSessionWindow("budget");
      const again = { win: inWin(), head: inHead() };
      // The pill is moved, not rebuilt: its presses still reach it.
      const before = document.getElementById("term-zoom-level").textContent;
      document.querySelector("#term-session .float-win-head #term-zoom-in").click();
      const after = document.getElementById("term-zoom-level").textContent;
      return { floated, docked, again, before, after, count: document.querySelectorAll(".term-zoom").length,
               pill: !!pill() };
    });
    assert.equal(zoom.count, 1, `the page carries ${zoom.count} text-size pills`);
    assert.deepEqual(zoom.floated, { win: true, head: false },
                     `while floating the pill is ${JSON.stringify(zoom.floated)}`);
    assert.deepEqual(zoom.docked, { win: false, head: true },
                     `docked the pill is ${JSON.stringify(zoom.docked)}`);
    assert.deepEqual(zoom.again, { win: true, head: false },
                     `floating again the pill is ${JSON.stringify(zoom.again)}`);
    assert.notEqual(zoom.after, zoom.before,
                    `the pill's press did not change the size (${zoom.before} -> ${zoom.after})`);

    // ---- the briefing's press says what it just did ----
    // The button owns the briefing's window while the panels float, so its
    // ▸/▾ and aria-pressed have to follow the press itself; reading them from
    // the state before the press left the closed window's button still saying
    // it was open (claunch-arhf5.3 review).
    const brief = await page.evaluate(() => {
      // The header button takes the window branch only while the session is
      // laid out as floating, which is what the body class draws here.
      setSessLayout("budget", { float: true });
      applyBriefingTop();
      const btn = document.getElementById("term-brief");
      const read = () => ({
        text: btn.textContent.trim(), pressed: btn.getAttribute("aria-pressed"),
        open: (sessLayoutFor("budget").floatPanes || []).includes("briefing"),
      });
      btn.click();
      const opened = read();
      btn.click();
      const closed = read();
      return { opened, closed };
    });
    assert.equal(brief.opened.open, true, "the briefing button did not open a window");
    assert.deepEqual([brief.opened.pressed, brief.opened.text], ["true", "▾ briefing"],
                     `opened, the button reads ${JSON.stringify(brief.opened)}`);
    assert.equal(brief.closed.open, false, "the second press did not close the briefing window");
    assert.deepEqual([brief.closed.pressed, brief.closed.text], ["false", "▸ briefing"],
                     `closed, the button reads ${JSON.stringify(brief.closed)}`);

    console.log("renderbudget_browser.cjs: ok");
  } finally {
    await browser.close();
  }
})().catch((exc) => {
  console.error(exc && exc.stack ? exc.stack : String(exc));
  process.exit(1);
});
