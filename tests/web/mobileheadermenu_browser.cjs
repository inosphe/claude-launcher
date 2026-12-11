/* On a phone the session header (#term-header) is display:none, and ⋯ on the
   top bar (#m-more-menu) carries its controls instead, in three groups
   (패널 / 세션 조작 / 종료), built from the header each time the menu opens
   (claunch-8czp7.2). What is held here, in a real browser at 390px with the
   shipped UI and a fixture daemon:

   - every control the header shows (button, role=button, radio) is in the
     menu, except the ones that already have a mirror on the bar or in the
     menu, and those mirrors exist;
   - a control the header hides is not in the menu, nor is ⇱ card (no rail
     on a phone); no pane is in it (claunch-u7mcb.6): the pane buttons are the
     header's hidden list sources, the one panes button is left out, and the
     phone reaches every pane through its pane row (#mobile-pane-row), which
     is up under the bar;
   - each menu item's press reaches the header control it stands for (the
     desktop's handler), and the press closes the menu;
   - details and the briefing are under 패널, the lifecycle pill under 종료,
     the rest under 세션 조작;
   - a control added to the header after load shows up the next time the
     menu opens, and its press runs that control's own listener;
   - the menu fits under the bar and scrolls: its last item can be brought
     on screen;
   - at desktop width the header is up and the menu is not. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const sessions = ["s101", "s102"].map((name) => ({
  name, status: "running", cwd: "/repo/claunch",
  harness: "claude", profile: "work", role: "worker",
  created_at: "2026-11-12T08:00:00Z", task: "fixture task " + name,
}));

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: false };
    else if (url.pathname.endsWith("/capture")) data = { lines: ["Session snapshot"] };
    else if (/^\/api\/sessions\/[^/]+\/meta$/.test(url.pathname)) {
      const name = decodeURIComponent(url.pathname.split("/")[3]);
      data = { session: sessions.find((s) => s.name === name) || { name } };
    }
    else if (url.pathname === "/api/observer") data = { sessions: [], enabled: false };
    // s101 is a worker of a milestone fleet, so ⚑ fleet (claunch-zjbjs) is
    // one of the pane buttons the header shows.
    else if (url.pathname === "/api/fleet/members") data = { members: { s101: {
      launch: "fl-1", preset: "milestone", role: "worker", root: "s100", at: "t" } } };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

// Header controls with a mirror of their own on the phone bar or in ⋯.
const MIRRORS = {
  "term-conn": "m-conn", "term-link": "m-link", "term-size": "m-size",
  "term-zoom-out": "m-zoom-out", "term-zoom-in": "m-zoom-in",
  "term-resume": "m-resume", "term-pause": "m-pause", "term-kill": "m-kill",
  "term-archive": "m-archive",
};

// The header's controls as this harness reads them, independently of the
// menu's own builder: what is pressable and not hidden by a class/attribute
// between it and the header.
const headerControls = (page) => page.evaluate(() => {
  const header = document.getElementById("term-header");
  const hides = (el) => {
    for (let n = el; n && n !== header; n = n.parentElement) {
      if (n.classList.contains("hidden") || n.hidden) return true;
    }
    return false;
  };
  return [...header.querySelectorAll('button, [role="button"], input[type="radio"]')]
    .filter((el) => el.id !== "term-more" && !hides(el))
    .map((el) => el.id || `${el.name}:${el.value}`);
});

const menuItems = (page) => page.evaluate(() =>
  [...document.querySelectorAll("#m-more-menu .m-proxy")].map((b) => ({
    src: b.dataset.mSrc, text: b.textContent,
    group: b.closest(".m-group")?.dataset.mGroup,
  })));

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({
      viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
    });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
    const origin = `http://127.0.0.1:${server.address().port}`;
    await page.goto(origin + "/#/");
    await page.waitForTimeout(800);
    await page.evaluate(() => { location.hash = "#/s/s101"; });
    await page.waitForTimeout(600);

    assert.equal(await page.locator("#term-header").isVisible(), false, "the header is down on a phone");
    // The split-pane buttons are listed only once the phone can show their
    // pane (claunch-8czp7.7 raises PHONE_PANE_OVERLAY). Most checks run with
    // the flag up; the flag-down case is checked after them.
    await page.evaluate(() => { globalThis.PHONE_PANE_OVERLAY = true; });
    const more = page.locator("#m-more");
    await more.click();
    assert.equal(await page.locator("#m-more-menu").isVisible(), true, "⋯ opens the menu");

    const controls = await headerControls(page);
    const items = await menuItems(page);
    const srcs = new Set(items.map((i) => i.src));
    assert.ok(controls.length >= 20, `the header shows ${controls.length} controls`);
    for (const id of controls) {
      if (id === "term-goto") {
        assert.equal(srcs.has(id), false, "⇱ card has no target on a phone and is not in the menu");
      } else if (id === "term-panesbtn") {
        assert.equal(srcs.has(id), false, "the panes button is not in the menu: the pane row is the phone's");
      } else if (MIRRORS[id]) {
        assert.equal(await page.locator(`#${MIRRORS[id]}`).count(), 1, `#${id} has its mirror #${MIRRORS[id]}`);
        assert.equal(srcs.has(id), false, `#${id} is not repeated in the menu`);
      } else {
        assert.ok(srcs.has(id), `header control ${id} is in the menu (items: ${[...srcs].join(",")})`);
      }
    }
    // Nothing in the menu stands for a control the header does not show.
    for (const src of srcs) assert.ok(controls.includes(src), `menu item ${src} is a shown header control`);
    // A control the header hides stays out (fork/merge: no conversation).
    assert.equal(await page.locator("#term-fork").evaluate((b) => b.classList.contains("hidden")), true);
    assert.equal(srcs.has("term-fork"), false, "a hidden header control is not in the menu");

    // Groups.
    const groupOf = Object.fromEntries(items.map((i) => [i.src, i.group]));
    for (const id of ["term-details", "term-brief"]) {
      assert.equal(groupOf[id], "panel", `${id} is under 패널`);
    }
    for (const id of ["term-pin", "term-retro", "term-webdebug"]) {
      assert.equal(groupOf[id], "session", `${id} is under 세션 조작`);
    }
    assert.equal(groupOf["term-idle-hold"], "end", "hold is under 종료");
    assert.equal(await page.locator("#m-kill").evaluate((b) => b.closest(".m-group")?.dataset.mGroup), "end",
      "kill is under 종료");
    const heads = await page.$$eval("#m-more-menu .m-group:not(.hidden) .m-group-head", (hs) => hs.map((h) => h.textContent));
    assert.deepEqual(heads, ["패널", "세션 조작", "종료"]);
    // A glyph-only control is named in the list.
    const pin = items.find((i) => i.src === "term-pin");
    assert.match(pin.text, /pin/, `the pin item has a name: ${pin.text}`);
    assert.equal((pin.text.match(/📌/gu) || []).length, 1, `the glyph is named once: ${pin.text}`);
    const zoom = items.find((i) => i.src === "term-zoom-level");
    assert.match(zoom.text, /text size/, `the size readout has a name: ${zoom.text}`);

    // The menu scrolls inside the screen under the bar.
    const box = await page.evaluate(() => {
      const m = document.getElementById("m-more-menu");
      const b = m.getBoundingClientRect();
      const last = [...m.querySelectorAll(".m-act")].filter((x) => x.getBoundingClientRect().height > 0).pop();
      last.scrollIntoView({ block: "nearest" });
      const l = last.getBoundingClientRect();
      return { bottom: b.bottom, right: b.right, left: b.left, overflowY: getComputedStyle(m).overflowY,
               lastTop: l.top, lastBottom: l.bottom, menuTop: b.top, vh: innerHeight };
    });
    assert.ok(box.bottom <= box.vh, `the menu ends on screen: ${JSON.stringify(box)}`);
    assert.ok(box.left >= 0 && box.right <= 390, `the menu sits on screen: ${JSON.stringify(box)}`);
    assert.equal(box.overflowY, "auto");
    assert.ok(box.lastTop >= box.menuTop && box.lastBottom <= box.bottom + 1,
      `the last item scrolls into the menu: ${JSON.stringify(box)}`);

    // Every item's press reaches the header control it stands for.
    await page.evaluate((ids) => {
      window.__hits = {};
      for (const id of ids) {
        const el = id.includes(":")
          ? document.querySelector(`#term-header input[name="${id.split(":")[0]}"][value="${id.split(":")[1]}"]`)
          : document.getElementById(id);
        el.addEventListener("click", (e) => {
          e.stopImmediatePropagation(); e.preventDefault();
          window.__hits[id] = (window.__hits[id] || 0) + 1;
        }, { capture: true });
      }
    }, [...srcs]);
    await more.click(); // close
    for (const src of srcs) {
      await more.click();
      const proxy = page.locator(`#m-more-menu .m-proxy[data-m-src="${src}"]`);
      if (await proxy.isDisabled()) {
        await page.keyboard.press("Escape");
        continue;
      }
      await proxy.scrollIntoViewIfNeeded();
      await proxy.click();
      assert.equal(await page.evaluate((s) => window.__hits[s] || 0, src), 1, `${src}: the press reaches the header control`);
      assert.equal(await page.locator("#m-more-menu").isVisible(), false, `${src}: a pick closes the menu`);
    }

    // No pane is in the menu, with the overlay flag up or down
    // (claunch-u7mcb.6): the pane row under the bar lists them.
    const paneIds = await page.evaluate(() => Object.keys(HEADER_PANES).filter((id) => id !== "term-brief"));
    assert.equal(paneIds.length, 15);
    for (const id of paneIds) assert.equal(srcs.has(id), false, `${id} is in the ⋯ menu`);
    await page.evaluate(() => { delete globalThis.PHONE_PANE_OVERLAY; });
    await more.click();
    const now = new Set((await menuItems(page)).map((i) => i.src));
    for (const id of [...paneIds, "term-panesbtn"]) assert.equal(now.has(id), false, `without the flag: ${id} is in`);
    for (const src of srcs) assert.ok(now.has(src), `without the flag: ${src} stays`);
    await page.keyboard.press("Escape");
    await page.evaluate(() => { globalThis.PHONE_PANE_OVERLAY = true; });
    const row = await page.evaluate(() => {
      const r = document.getElementById("mobile-pane-row");
      return { up: !!r && r.getBoundingClientRect().height > 0,
               tabs: r ? [...r.querySelectorAll(".mobile-pane-tab")].map((b) => b.dataset.pane) : [] };
    });
    assert.equal(row.up, true, "the pane row is not up under the bar");
    for (const kind of ["chat", "threads", "qa", "plan", "run"]) {
      assert.ok(row.tabs.includes(kind), `the pane row has no ${kind} tab: ${row.tabs}`);
    }

    // A control added to the header later is in the menu, with its own handler.
    await page.evaluate(() => {
      const b = document.createElement("button");
      b.id = "term-fixture-new"; b.type = "button"; b.className = "term-btn split-btn";
      b.textContent = "◎ fixture";
      b.addEventListener("click", () => { window.__fixtureNew = (window.__fixtureNew || 0) + 1; });
      document.getElementById("term-details").before(b);
    });
    await more.click();
    const added = page.locator('#m-more-menu .m-proxy[data-m-src="term-fixture-new"]');
    assert.equal(await added.count(), 1, "a control added to the header is in the menu");
    assert.equal(await added.evaluate((b) => b.closest(".m-group").dataset.mGroup), "panel");
    await added.scrollIntoViewIfNeeded();
    await added.click();
    assert.equal(await page.evaluate(() => window.__fixtureNew), 1, "its press runs the control's own listener");

    // Desktop: the header is up, the phone bar and its menu are not.
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.waitForTimeout(300);
    assert.equal(await page.locator("#term-header").isVisible(), true, "the header is up on a desktop");
    assert.equal(await page.locator("#m-more-menu").isVisible(), false, "the phone menu is not");

    assert.deepEqual(errors.filter((e) => /m-more|mobile|MobileHeader|mobileHeader/.test(e)), []);
    console.log("mobileheadermenu_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
