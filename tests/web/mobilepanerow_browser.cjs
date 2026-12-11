/* The phone's pane row (claunch-u7mcb.2) and the one breakpoint the phone
   surfaces share (claunch-u7mcb.4).

   What is held here, in a real browser with the shipped UI and a fixture
   daemon:

   - at 390px #mobile-pane-row is one line under #mobile-top and above the
     terminal, and lists the header's shown pane buttons, the talk panes
     (chat, threads, qa) first;
   - a tab opens its pane over the terminal (body.split-phone, the overlay's
     kind), reads selected, a second press on it closes the pane, a press on
     another tab swaps the pane, and one Back closes it;
   - the corner notice strip, the phone's notice line, the pane row and the
     phone top bar all switch at the same width as MOBILE_MQ (820px): at 601,
     700 and 820px the strip is hidden and the phone rows are up (the user's
     report on th-45d639: a 601-820px screen drew the phone's top bar and the
     desktop's floating cards together); at 821px and 1280px it is the other
     way round. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const sessions = [{
  name: "s101", status: "running", cwd: "/repo/claunch",
  harness: "claude", profile: "work", role: "worker",
  created_at: "2026-11-06T08:00:00Z", task: "fixture task",
}];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: false };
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

const TALK = ["chat", "threads", "qa"];

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({
      viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
    });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
    });
    const origin = `http://127.0.0.1:${server.address().port}`;
    await page.goto(origin + "/#/s/s101");
    await page.waitForFunction(() => typeof term !== "undefined" && term && term.cols > 0
      && document.body.dataset.page === "terminal", null, { timeout: HARNESS_TIMEOUT });
    await page.waitForFunction(() => {
      const r = document.getElementById("mobile-pane-row");
      return r && r.querySelectorAll(".mobile-pane-tab").length > 0;
    }, null, { timeout: HARNESS_TIMEOUT });
    await page.waitForTimeout(300);

    const row = () => page.evaluate(() => {
      const r = document.getElementById("mobile-pane-row");
      const box = (e) => e.getBoundingClientRect();
      const top = box(document.getElementById("mobile-top"));
      const rb = box(r);
      const t = box(document.getElementById("terminal"));
      const wf = document.getElementById("term-wf");
      return {
        shown: getComputedStyle(r).display !== "none" && rb.height > 0,
        height: rb.height, top: rb.top, bottom: rb.bottom,
        barBottom: top.bottom, termTop: t.top,
        tabs: [...r.querySelectorAll(".mobile-pane-tab")].map((b) => ({
          kind: b.dataset.pane, selected: b.getAttribute("aria-selected"),
          top: box(b).top,
        })),
        shownButtons: Object.entries(HEADER_PANES)
          .filter(([id]) => id !== "term-brief")
          .filter(([id]) => { const b = document.getElementById(id); return b && !b.classList.contains("hidden"); })
          .map(([, k]) => k),
        phone: document.body.classList.contains("split-phone"),
        kind: wf.classList.contains("hidden") ? null
          : (wf.querySelector(".split-frame")?.dataset.kind || null),
      };
    });
    const tap = (kind) => page.locator(`#mobile-pane-row .mobile-pane-tab[data-pane="${kind}"]`).click();
    const settle = () => page.waitForTimeout(350);

    // 390px: the row, where it sits, and what it lists.
    let r = await row();
    assert.equal(r.shown, true, "390px: #mobile-pane-row is not shown");
    assert.ok(r.top >= r.barBottom - 1, `390px: the row (top ${r.top}) is not under #mobile-top (bottom ${r.barBottom})`);
    assert.ok(r.bottom <= r.termTop + 1, `390px: the row (bottom ${r.bottom}) overlaps the terminal (top ${r.termTop})`);
    assert.ok(r.height <= 40, `390px: the row is ${r.height}px high, more than one line`);
    const lines = new Set(r.tabs.map((t) => Math.round(t.top)));
    assert.equal(lines.size, 1, `390px: the tabs wrap onto ${lines.size} lines`);
    const kinds = r.tabs.map((t) => t.kind);
    assert.deepEqual([...kinds].sort(), [...r.shownButtons].sort(),
      `390px: the row lists ${kinds} but the header shows ${r.shownButtons}`);
    const talkShown = TALK.filter((k) => kinds.includes(k));
    assert.ok(talkShown.length > 0, "390px: no talk pane in the row");
    assert.deepEqual(kinds.slice(0, talkShown.length), talkShown,
      `390px: the talk panes do not lead the row (${kinds})`);
    assert.ok(r.tabs.every((t) => t.selected === "false"), "390px: a tab reads selected at rest");
    assert.equal(r.phone, false);

    // A tab opens its pane, the same tab closes it.
    const first = kinds[0];
    const other = kinds.find((k) => k !== first);
    await tap(first);
    await settle();
    r = await row();
    assert.equal(r.phone, true, `${first}: the tab did not open the overlay`);
    assert.equal(r.kind, first, `${first}: the overlay shows ${r.kind}`);
    assert.deepEqual(r.tabs.filter((t) => t.selected === "true").map((t) => t.kind), [first],
      `${first}: the selected tab is not the open pane`);
    await tap(first);
    await settle();
    r = await row();
    assert.equal(r.phone, false, `${first}: a second press did not close the pane`);
    assert.ok(r.tabs.every((t) => t.selected === "false"), `${first}: a tab still reads selected after closing`);

    // Another tab swaps the pane; one Back closes it.
    await tap(first);
    await settle();
    await tap(other);
    await settle();
    r = await row();
    assert.equal(r.kind, other, `swap: the overlay shows ${r.kind}, not ${other}`);
    assert.deepEqual(r.tabs.filter((t) => t.selected === "true").map((t) => t.kind), [other],
      "swap: the selected tab did not follow the pane");
    await page.goBack();
    await settle();
    r = await row();
    assert.equal(r.phone, false, "swap: one Back did not close the pane");
    assert.equal(await page.evaluate(() => document.body.dataset.page), "terminal");

    // One breakpoint for every phone surface: MOBILE_MQ's.
    const surfaces = () => page.evaluate(() => {
      const shown = (id) => {
        const e = document.getElementById(id);
        return !!e && getComputedStyle(e).display !== "none";
      };
      return {
        mq: MOBILE_MQ.matches,
        top: shown("mobile-top"),
        paneRow: shown("mobile-pane-row"),
        // The notice line hides itself when the reader put it away or there
        // is nothing to count; what is held is the stylesheet's step, so the
        // .hidden class is lifted for the reading.
        noticeRow: (() => {
          const e = document.getElementById("mobile-notice-row");
          const had = e.classList.contains("hidden");
          e.classList.remove("hidden");
          const v = getComputedStyle(e).display !== "none";
          if (had) e.classList.add("hidden");
          return v;
        })(),
        strip: shown("notices"),
        head: shown("notice-head"),
      };
    });
    for (const width of [390, 601, 700, 820, 821, 1280]) {
      await page.setViewportSize({ width, height: 844 });
      await page.waitForTimeout(250);
      const s = await surfaces();
      const phone = width <= 820;
      assert.equal(s.mq, phone, `${width}px: MOBILE_MQ.matches is ${s.mq}`);
      assert.equal(s.top, phone, `${width}px: #mobile-top shown is ${s.top}`);
      assert.equal(s.paneRow, phone, `${width}px: #mobile-pane-row shown is ${s.paneRow}`);
      assert.equal(s.noticeRow, phone, `${width}px: #mobile-notice-row shown is ${s.noticeRow}`);
      assert.equal(s.strip, !phone, `${width}px: the corner strip #notices shown is ${s.strip}`);
      // The desktop draws #notice-head only while there are notices; the
      // phone must not draw it at all.
      if (phone) assert.equal(s.head, false, `${width}px: #notice-head is shown`);
    }

    assert.deepEqual(errors, []);
    console.log("mobilepanerow_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
