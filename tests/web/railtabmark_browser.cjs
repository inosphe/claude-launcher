/* The rail's "this session has a tab above" mark, measured on the real page
   (claunch-d90yy).

   railtabmark_check holds what the code DECIDES and what the stylesheet
   DECLARES. Neither can answer the question the request actually asked —
   whether a reader looking down the rail can SEE which rows are already open
   as tabs. A rule can exist and lose the cascade to a later one; an
   absolutely positioned bar can be laid out at zero width; a pill can be
   drawn and then hidden by a density's `display: none` list.

   So this loads the shipped app.js and style.css against a fixture daemon,
   seeds the browser-local tab list the way a returning reader's browser holds
   it, and measures what the page paints:

     * a tabbed row wears the bar on its trailing edge, at the card's height;
     * an untabbed row paints nothing there, and no pill;
     * the pill is laid out on every card density, including the one-line card
       a fleet of reviewers is read at;
     * the bar does not move the row: the card's height and its left edge are
       the same as the same card without a tab;
     * closing a tab in the bar takes the mark off the row without a poll. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = process.env.STATIC_ROOT || path.join(__dirname, "../../src/claude_launcher/web/static");

/* Two compact cards, one one-line card and one expanded card, so the mark is
   measured at every density. `tab-a`/`tab-min` are the ones the seeded tab
   list names; their neighbours are the same cards without a tab. */
const sessions = [
  { name: "tab-a", status: "busy", role: "worker", profile: "nc", cwd: "/repo",
    parent: null, briefing: { one_line: "탭에 열려 있는 카드", state: "working" } },
  { name: "plain-b", status: "busy", role: "worker", profile: "nc", cwd: "/repo",
    parent: null, briefing: { one_line: "탭에 없는 카드", state: "working" } },
  { name: "tab-min", status: "idle", role: "reviewer", profile: "ds4", cwd: "/repo",
    parent: null, briefing: { one_line: "탭에 열려 있는 한 줄 카드", state: "idle" } },
  { name: "plain-min", status: "idle", role: "reviewer", profile: "ds4", cwd: "/repo",
    parent: null, briefing: { one_line: "탭에 없는 한 줄 카드", state: "idle" } },
];

const TABS = ["tab-a", "tab-min"];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname === "/boot.html") {
    /* The tab list is browser-local (SessionTabHistory, `claunch_session_tabs:
       <BASE>` with BASE="/" here). Seeded before boot, which is what a
       returning reader's browser holds. */
    res.setHeader("Content-Type", "text/html");
    return res.end(`<!doctype html><script>
      localStorage.setItem("claunch_token:/", "fixture-token");
      localStorage.setItem("claunch_session_tabs:/",
        ${JSON.stringify(JSON.stringify(TABS.map((name, i) => ({ name, used: i + 1 }))))});
      location.replace("/");
    </script>`);
  }
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    let data = {};
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "tabmark" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: true };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles|model-prices)$/
      .test(url.pathname)) data = /model-prices/.test(url.pathname) ? { prices: {} } : [];
    else if (url.pathname.endsWith("/capture")) data = { lines: [] };
    res.end(JSON.stringify(data));
    return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html"
    : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

/* What the page paints for one card: its box, the trailing bar's resolved
   geometry and colour, and whether the pill is laid out. */
const READ = `(() => {
  const shown = (el) => !!el && getComputedStyle(el).display !== "none"
    && el.getBoundingClientRect().width > 0;
  return [...document.querySelectorAll("#session-list li[data-name]")].map((li) => {
    const box = li.getBoundingClientRect();
    const mark = li.querySelector(".rail-tab-mark");
    const bar = getComputedStyle(li, "::after");
    const barWidth = parseFloat(bar.width) || 0;
    return {
      name: li.dataset.name,
      mode: li.dataset.railMode,
      h: Math.round(box.height),
      left: Math.round(box.left),
      right: Math.round(box.right),
      cls: li.classList.contains("rail-tab"),
      pill: shown(mark),
      pillText: mark ? mark.textContent : "",
      pillTitle: mark ? mark.title : "",
      bar: { content: bar.content, width: barWidth,
             right: parseFloat(bar.right) || 0,
             background: bar.backgroundColor },
    };
  });
})()`;

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 1000 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${server.address().port}/boot.html`);
    await page.locator('#session-list li.sess-card[data-name="tab-a"]').waitFor();

    let rows = await page.evaluate(READ);
    const by = (name) => rows.find((r) => r.name === name);
    assert.equal(rows.length, sessions.length, "the fixture fleet rendered");
    assert.deepEqual(errors, [], `the page threw: ${errors.join("; ")}`);

    /* ---- the mark is painted on the tabbed rows, and only there -------- */
    for (const name of TABS) {
      assert.equal(by(name).cls, true, `${name} is tabbed and wears the class`);
      assert.equal(by(name).pill, true, `${name} draws the ▭ pill`);
    }
    for (const name of ["plain-b", "plain-min"]) {
      assert.equal(by(name).cls, false, `${name} has no tab and no class`);
      assert.equal(by(name).pill, false, `${name} draws no pill`);
      assert.equal(by(name).bar.content, "none", `${name} paints no bar`);
    }
    assert.equal(by("tab-a").pillText, "▭", "the pill carries the glyph");
    assert.match(by("tab-a").pillTitle, /tab/i, "the pill says what it means on hover");

    /* ---- the bar is on the trailing edge, at the card's height --------- */
    for (const name of TABS) {
      const bar = by(name).bar;
      assert.equal(bar.content, '""', `${name} has a generated bar`);
      assert.equal(bar.width, 3, `${name} bar is 3px (got ${bar.width})`);
      assert.equal(bar.right, 0, `${name} bar is pinned to the trailing edge`);
      assert.notEqual(bar.background, "rgba(0, 0, 0, 0)", `${name} bar paints a colour`);
    }
    /* Teal, and not the accent blue or the lineage purple the two marks it
       shares a card with use. */
    assert.match(by("tab-a").bar.background, /57, 197, 207/,
      `the bar is teal (got ${by("tab-a").bar.background})`);

    /* ---- the pill survives every density ------------------------------ */
    assert.equal(by("tab-min").mode, "min", "the reviewer card is the one-line card");
    assert.equal(by("tab-min").pill, true,
      "the one-line card still draws the mark (the request's card is one of many)");
    assert.equal(by("tab-a").mode === "compact" || by("tab-a").mode === "expanded", true,
      `a worker card is not the one-line card (got ${by("tab-a").mode})`);

    /* ---- the mark costs the row nothing -------------------------------- */
    const density = (name) => rows.filter((r) => r.mode === by(name).mode);
    for (const name of ["tab-a", "tab-min"]) {
      const same = density(name);
      assert.ok(same.length >= 2,
        `${by(name).mode} has an untabbed card to compare against`);
      const heights = new Set(same.map((r) => r.h));
      assert.equal(heights.size, 1,
        `every ${by(name).mode} card is the same height (${[...heights].join(", ")})`);
      const lefts = new Set(same.map((r) => r.left));
      assert.equal(lefts.size, 1,
        `the mark moves no card sideways (${[...lefts].join(", ")})`);
    }

    /* ---- closing a tab takes the mark off without a poll --------------
       `closeSessionTab` repaints the bar's list; the rail's marks follow in
       the same call. Nothing here waits for /api/sessions. */
    await page.evaluate(() => {
      const li = document.querySelector('#session-list li[data-name="tab-a"]');
      li.querySelector(".sess-pin");           // the row's own controls exist
      window.closeSessionTab("tab-a");
    });
    await page.waitForFunction(() => {
      const li = document.querySelector('#session-list li[data-name="tab-a"]');
      return li && !li.classList.contains("rail-tab");
    }, null, { timeout: HARNESS_TIMEOUT });
    rows = await page.evaluate(READ);
    assert.equal(by("tab-a").cls, false, "the closed tab's row lost the class");
    assert.equal(by("tab-a").pill, false, "…and the pill");
    assert.equal(by("tab-a").bar.content, "none", "…and the bar");
    assert.equal(by("tab-min").cls, true, "the other open tab keeps its mark");

    assert.deepEqual(errors, [], `the page threw: ${errors.join("; ")}`);
    console.log("railtabmark_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => { console.error(err); process.exit(1); });
