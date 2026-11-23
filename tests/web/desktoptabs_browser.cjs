/* The desktop session tab bar draws 📌 · 👁 · ✕ only where they are wanted,
   and keeps the pinned tabs narrow on the left (claunch-8czp7.9).

   Full shipped UI (index.html, app.js, style.css) with a local fixture
   daemon; no real session is controlled. 17 tabs -- 12 pinned and the 5
   recent ones the history keeps -- the shape of the screenshot in th-b54b81.
   At desktop width (1000px and 1440px):

   (1) an inactive tab the pointer is not on draws none of its three buttons,
       and they take no width;
   (2) the active tab, the tab under the pointer and the tab holding keyboard
       focus draw them, and they work (📌 unpins, ✕ closes);
   (3) the pinned tabs sit on the left with one rule after them, and a
       pinned tab is narrower than the same tab unpinned;
   (4) a pinned tab whose buttons are hidden still carries the 📌 mark;
   (6) a tab at the end of a row that widens under the pointer does not
       flicker between rows (app.js wireSessionTabReveal);
   (7) focus a mouse press leaves behind does not keep a tab wide, so the
       next press on another tab is not lost;
   and (5) at phone width (820px) none of this applies: the rule is not
   drawn and the pointer, focus or pin state does not change a tab's
   buttons, its width or its mark -- that bar is claunch-8czp7.1's. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const names = Array.from({ length: 17 }, (_, i) => `s71${String(i).padStart(2, "0")}-worker`);
const pins = names.slice(0, 12);
const sessions = names.map((name, i) => ({ name, status: i % 3 ? "exited" : "busy", cwd: "/repo", harness: "claude" }));
const writes = [];
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    if (req.method !== "GET") writes.push(req.url);
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: false };
    else if (url.pathname.endsWith("/capture")) data = { lines: ["Session snapshot"] };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    res.end(JSON.stringify(data));
    return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

/* Per tab: buttons drawn (display != none and width > 0), the buttons' total
   width, the tab's own box, the pin mark, and the rule's place in the bar. */
function readBar() {
  const bar = document.getElementById("session-tabs");
  const tabs = [...bar.querySelectorAll(":scope > .session-tab")].map((el) => {
    const buttons = [...el.querySelectorAll(":scope > button")];
    const shown = buttons.filter((b) => getComputedStyle(b).display !== "none" && b.getBoundingClientRect().width > 0);
    const r = el.getBoundingClientRect();
    const mark = getComputedStyle(el.querySelector(".session-tab-open"), "::after").content;
    return {
      name: el.dataset.name, pinned: el.classList.contains("pinned"), active: el.classList.contains("active"),
      buttons: shown.length, buttonWidth: buttons.reduce((n, b) => n + b.getBoundingClientRect().width, 0),
      left: Math.round(r.left), top: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height),
      mark: mark && mark !== "none" && mark !== "normal" ? mark : "",
    };
  });
  const kids = [...bar.children].filter((el) => !el.classList.contains("session-tab-leaving"));
  const seps = kids.map((el, i) => el.classList.contains("session-tabs-sep") ? i : -1).filter((i) => i >= 0);
  const sep = bar.querySelector(".session-tabs-sep");
  return {
    tabs, seps,
    sepShown: !!sep && getComputedStyle(sep).display !== "none" && sep.getBoundingClientRect().width > 0,
    rows: new Set(tabs.map((t) => t.top)).size,
  };
}

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 800 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    const entries = names.map((name, i) => ({ name, used: i + 1 }));
    await page.addInitScript(([entries, pins]) => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      if (!localStorage.getItem("tabs-seeded")) {
        localStorage.setItem("claunch_session_tabs:/", JSON.stringify(entries));
        localStorage.setItem("claunch_session_pins:/", JSON.stringify(pins));
        localStorage.setItem("tabs-seeded", "true");
      }
    }, [entries, pins]);
    const active = names[16];
    await page.goto(`http://127.0.0.1:${server.address().port}/#/s/${active}`);
    await page.locator(".session-tab.active").waitFor();
    const tab = (name) => page.locator(`#session-tabs > .session-tab[data-name="${name}"]`);
    // Off the bar, then until the tabs' move animations (animateSessionTabs)
    // have finished, so a box read next is where the tab will stay.
    const away = async () => {
      await page.mouse.move(5, 790);
      await page.waitForFunction(() => !document.getAnimations().some((a) =>
        a.playState === "running" && a.effect?.target?.closest?.("#session-tabs")));
    };
    const read = () => page.evaluate(readBar);

    for (const width of [1440, 1000]) {
      await page.setViewportSize({ width, height: 800 });
      await away();
      await page.waitForTimeout(80);
      const m = await read();
      assert.equal(m.tabs.length, 17, "17 tabs on the bar");
      // (1) only the active tab draws its buttons when the pointer is away.
      for (const t of m.tabs) {
        if (t.active) assert.equal(t.buttons, 3, `${width}: the active tab draws 📌 👁 ✕`);
        else {
          assert.equal(t.buttons, 0, `${width}: inactive ${t.name} draws no button`);
          assert.equal(t.buttonWidth, 0, `${width}: inactive ${t.name}'s buttons take no width`);
        }
      }
      // A hidden button is not a hole in the row: every tab keeps one height.
      assert.equal(new Set(m.tabs.map((t) => t.height)).size, 1, `${width}: tabs share one height`);
      // (3) pinned first, then exactly one rule, then the recent tabs.
      assert.deepEqual(m.tabs.map((t) => t.pinned), [...Array(12).fill(true), ...Array(5).fill(false)]);
      assert.deepEqual(m.seps, [12], `${width}: one rule, right after the 12 pinned tabs`);
      assert(m.sepShown, `${width}: the rule is drawn`);
      // (4) a pinned tab with hidden buttons still says it is pinned.
      for (const t of m.tabs) {
        if (t.pinned && !t.active) assert.match(t.mark, /📌/, `${width}: pinned ${t.name} carries the 📌 mark`);
        if (!t.pinned) assert.equal(t.mark, "", `${width}: recent ${t.name} carries no mark`);
      }
      console.log(`${width}px: ${m.rows} row(s) for 17 tabs`);
    }
    await page.setViewportSize({ width: 1440, height: 800 });
    await away();

    // (2) the tab under the pointer draws its buttons, and they work.
    const target = names[3];
    await tab(target).locator(".session-tab-open").hover();
    let m = await read();
    assert.equal(m.tabs.find((t) => t.name === target).buttons, 3, "the tab under the pointer draws 📌 👁 ✕");
    assert.equal(m.tabs.find((t) => t.name === target).mark, "", "with its buttons drawn the 📌 button is the mark");
    assert.equal(m.tabs.filter((t) => t.buttons).length, 2, "only it and the active tab");
    await tab(target).locator(".session-tab-pin").click();
    await page.waitForFunction((n) => !document.querySelector(`.session-tab[data-name="${n}"]`).classList.contains("pinned"), target);
    assert.deepEqual(await page.evaluate(() => JSON.parse(localStorage.getItem("claunch_session_pins:/"))),
                     pins.filter((n) => n !== target), "the revealed 📌 unpins");
    // The unpinned tab moved to the recent group; it is still the one under
    // the pointer's last entry, and the rule moved with the group boundary.
    m = await read();
    assert.deepEqual(m.seps, [11], "the rule follows the pinned group");
    await away();

    // (3) a pinned tab is narrower than the same tab unpinned (both hidden).
    const narrow = names[0];
    const pinnedWidth = (await read()).tabs.find((t) => t.name === narrow).width;
    await tab(narrow).locator(".session-tab-open").hover();
    await tab(narrow).locator(".session-tab-pin").click();
    await page.waitForFunction((n) => !document.querySelector(`.session-tab[data-name="${n}"]`).classList.contains("pinned"), narrow);
    await away();
    await page.waitForTimeout(50);
    const unpinnedWidth = (await read()).tabs.find((t) => t.name === narrow)?.width;
    assert(unpinnedWidth > pinnedWidth, `a pinned tab (${pinnedWidth}px) is narrower than unpinned (${unpinnedWidth}px)`);

    // (2) keyboard focus on an inactive tab draws its buttons, and Tab moves
    // from the tab's anchor onto its 📌.
    const keyed = names[5];
    // Focus arrives by keyboard: Tab from the tab before it, whose own
    // buttons are hidden, lands on this tab's anchor.
    await tab(names[4]).locator(".session-tab-open").focus();
    await page.keyboard.press("Tab");
    assert.equal(await page.evaluate(() => document.activeElement?.dataset.action + ":" + document.activeElement?.dataset.name),
                 `open:${keyed}`, "Tab skips a tab's hidden buttons");
    m = await read();
    assert.equal(m.tabs.find((t) => t.name === keyed).buttons, 3, "a focused tab draws 📌 👁 ✕");
    await page.keyboard.press("Tab");
    assert.equal(await page.evaluate(() => document.activeElement?.dataset.action + ":" + document.activeElement?.dataset.name),
                 `pin:${keyed}`, "Tab reaches the focused tab's 📌");
    await page.evaluate(() => document.activeElement?.blur());

    // (7) a mouse press leaves focus on the pressed button; that focus does
    // not keep its tab wide, or the next press on another tab would blur it,
    // narrow it, and slide the button being pressed out from under the
    // pointer between pointerdown and pointerup (the click lands on the bar).
    const pressed = names[1];
    await tab(pressed).locator(".session-tab-open").hover();
    await tab(pressed).locator(".session-tab-observe").click();
    assert.equal(await page.evaluate(() => document.activeElement?.dataset.name), pressed, "the pressed 👁 holds focus");
    await away();
    assert.equal((await read()).tabs.find((t) => t.name === pressed).buttons, 0,
                 "a mouse-focused tab draws no buttons once the pointer is gone");
    // (2) ✕ on a revealed tab closes it and controls no session.
    const closing = names[6];
    await tab(closing).locator(".session-tab-open").hover();
    await tab(closing).locator(".session-tab-close").click();
    await page.waitForFunction((n) => !document.querySelector(`.session-tab[data-name="${n}"]`), closing);
    await away();

    // (6) no row flicker: at each width, the pointer on the right end of each
    // row's last tab leaves that tab revealed in one place, frame after frame.
    const unstable = [];
    for (let width = 840; width <= 1440; width += 24) {
      await page.setViewportSize({ width, height: 800 });
      await away();
      await page.waitForTimeout(40);
      const ends = await page.evaluate(() => {
        const t = [...document.querySelectorAll("#session-tabs > .session-tab")];
        return t.filter((el, i) => !t[i + 1] || Math.round(t[i + 1].getBoundingClientRect().top) !== Math.round(el.getBoundingClientRect().top))
          .filter((el) => !el.classList.contains("active")).map((el) => el.dataset.name);
      });
      for (const name of ends) {
        // A poll's rebuild empties and refills the bar; between the two the
        // tab has no box (boundingBox() is null), so read it again.
        let box = null;
        for (let k = 0; k < 25 && !box; k++) {
          box = await tab(name).boundingBox();
          if (!box) await page.waitForTimeout(20);
        }
        assert(box, `${name} has a box at width ${width}`);
        // A tab past the viewport's right edge (the page scrolls sideways at
        // the narrowest widths) has no point a pointer can rest on.
        if (box.x + box.width - 3 >= width) continue;
        await page.mouse.move(box.x + box.width - 3, box.y + box.height / 2);
        const seen = new Set();
        for (let k = 0; k < 10; k++) {
          await page.waitForTimeout(20);
          // By name each time: a poll may rebuild the bar (the dot's grade
          // ages), and the rebuilt tab carries the class over. offsetTop is
          // the row in the bar, untouched by a rebuild's move animation.
          seen.add(await page.evaluate((n) => {
            const el = document.querySelector(`#session-tabs > .session-tab[data-name="${n}"]`);
            return el ? `${el.classList.contains("revealed")}@${el.offsetTop}` : "gone";
          }, name));
        }
        if (seen.size !== 1 || ![...seen][0].startsWith("true")) unstable.push(`${width} ${name}: ${[...seen].join(" ")}`);
        await away();
      }
    }
    assert.deepEqual(unstable, [], "a row-end tab under the pointer stays revealed in one place");

    // (5) phone width: none of the desktop rules apply.
    await page.setViewportSize({ width: 820, height: 800 });
    await away();
    await page.waitForTimeout(80);
    m = await read();
    assert(!m.sepShown, "820px: no rule");
    assert(m.tabs.every((t) => t.mark === ""), "820px: no pin mark");
    const probe = m.tabs.find((t) => t.pinned && !t.active).name;
    const before = m.tabs.find((t) => t.name === probe);
    await tab(probe).evaluate((el) => el.classList.add("revealed"));
    const after = (await read()).tabs.find((t) => t.name === probe);
    await tab(probe).evaluate((el) => el.classList.remove("revealed"));
    assert.deepEqual([after.buttons, after.width], [before.buttons, before.width],
                     "820px: revealing a tab changes nothing");
    // The pinned tab's name is cut at the same 160px as any other tab.
    assert.equal(await tab(probe).locator(".session-tab-name").evaluate((el) => getComputedStyle(el).maxWidth), "160px",
                 "820px: a pinned tab is not narrowed");

    assert(!writes.some((url) => /\/(kill|pause|archive|input|terminate)/.test(url)), "tab buttons control no session");
    assert.deepEqual(errors, []);
    console.log("desktoptabs browser checks passed");
  } finally { await browser.close(); await new Promise((resolve) => server.close(resolve)); }
})().catch((e) => { console.error(e); process.exitCode = 1; server.close(); });
