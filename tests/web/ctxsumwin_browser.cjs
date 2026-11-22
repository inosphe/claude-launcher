/* The session window of the context page against the real dashboard
   (claunch-5cijd.10 R1).

   The context tree (static/ctxsum/tree.html, framed by the harness since
   claunch-5cijd.19 moved #/context to a panel) has a session window that
   (Shift+O) frames the dashboard once more at #/s/<name> with the rail
   hidden. The window shares localStorage with the dashboard around it, and
   the window's tab list is not written from inside it (opening a window is
   not a visit). Pinned here, with the shipped index.html and app.js on both
   levels:
     1. opening the window creates no tab in the dashboard;
     2. the header's pin chip pressed in the window pins the session in the
        dashboard around it: its tab bar shows the pinned tab at once, the
        pin is still there after the window closes, and after a reload;
     3. the header's ⇱ card pressed in the window closes the window and
        brings the session's card into view in the dashboard's rail (the
        window's own rail is hidden, so a reveal there showed nothing);
     4. the same ⇱ pressed in the timeline page's session window (#/timeline
        frames timeline/, whose window is its own warm dashboard frame)
        closes that window and brings the card into view in the dashboard's
        rail -- timeline/app.js frameKeys + gotoCard. The window is opened
        with the page's own openWin; the fixture has no decision to select. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html; charset=utf-8" };
const NOW = Math.floor(Date.now() / 1000);

// Enough rail cards that the last one starts out of view on a 900 px window.
const NAMES = Array.from({ length: 40 }, (_, i) => `w${String(i + 1).padStart(2, "0")}`);
const record = (name, i) => ({
  name, status: "busy", cwd: "/work/repo", command: "claude", created_at: NOW - 3600 + i,
  last_activity: NOW - i, project: "repo",
});
const node = (name, i) => ({
  id: `s:${name}`, kind: "session", session: name, title: name, task: `${name}의 태스크`, issue: "", issue_title: "",
  summary: null, summary_state: null, status: "busy", busy: true, ended: false, live: true,
  created_at: NOW - 3600 + i, touched_at: null, touch_kind: "", recent_at: null, touches: 0,
  unanswered: 0, unanswered_items: [], children: [], via: "topic",
});
const tree = () => {
  const roots = NAMES.map(node);
  return {
    view: "unified", generated_at: NOW,
    settings: { enabled: false, prune: true, flatten: true, quiet: false, prune_after: 43200 },
    roots, recent: [], fresh: roots,
    counts: { sessions: roots.length, live: roots.length, groups: 0, summarized: 0, unanswered: 0, last_activity: NOW },
  };
};
const touches = [];
const TL_NOW = new Date(NOW * 1000).toISOString().replace(/\.\d+Z$/, "Z");
const timelineView = () => ({
  now: TL_NOW, from: new Date((NOW - 86400) * 1000).toISOString().replace(/\.\d+Z$/, "Z"), hours: 24,
  version: 1, staticHash: "fixture",
  bands: [{ name: "미분류", categorized: false, open: 0,
    lanes: NAMES.map((n) => ({ id: `session:${n}`, depth: 0, parent: null, spawn_parent: null, category_path: [],
      sessions: [n], open: 0, project: "repo", kind: "session", ref: n, title: `${n}의 태스크`, status: "running" })) }],
  decisions: [{ key: "tmsg:th-w:1", kind: "decision", source: "thread", session: NAMES[NAMES.length - 1],
    t: new Date((NOW - 600) * 1000).toISOString().replace(/\.\d+Z$/, "Z"), t_close: null, state: "open", closer: null,
    title: "보고", body: "읽을 글", body_more: false, lane: `session:${NAMES[NAMES.length - 1]}`, tier: 1,
    words: ["blocking"], tier_rule: null, payload: { thread: "th-w", thread_title: "보고" } }],
  events: [], segments: [], edges: [],
  sessions: Object.fromEntries(NAMES.map((n) => [n, { status: "running", category: "running", project: "repo",
    issue: null, role: "worker", task: `${n}의 태스크`, parent: null }])),
  hidden: null, collectors: {}, dashboard: "../", static: "fixture", boot: "fixture",
});

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj, status = 200) => {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify(obj));
  };
  if (p.startsWith("/api/")) {
    let raw = "";
    req.on("data", (c) => { raw += c; });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : null;
      if (p === "/api/daemon") return json({ version: "fixture", boot_id: "test", uptime: 60 });
      if (p === "/api/sessions") return json({ sessions: NAMES.map(record), llm_configured: false });
      if (p === "/api/ctxsum/tree") return json(tree());
      if (p === "/api/ctxsum/touch") { touches.push(body); return json({ touch: { session: body.session, kind: body.kind, at: NOW, new: true } }); }
      if (p === "/api/timeline/view") return json(timelineView());
      if (p === "/api/timeline/version") return json({ version: 1, static: "fixture", boot: "fixture" });
      if (p === "/api/timeline/commands") return json({ commands: [] });
      if (p.startsWith("/api/ctxsum/sessions/")) return json({ session: p.split("/").pop(), summary: null, segments: [], events: [], unanswered: [] });
      return json({}, 404);
    });
    return;
  }
  const file = path.join(root, p === "/" ? "index.html" : p === "/timeline/" ? "timeline/index.html" : p.replace(/^\/static\//, ""));
  try {
    res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
    res.end(fs.readFileSync(file));
  } catch { res.writeHead(404); res.end(); }
});

(async () => {
  await safeListen(server);
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  const errors = [];
  try {
    const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } });
    await ctx.addInitScript(() => { try { localStorage.setItem("claunch_token:/", "fixture-token"); } catch { /* */ } });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`${base}#/`);
    // The dashboard framed static/ctxsum/ at #/context until claunch-5cijd.19;
    // since then #/context opens the attention path panel and frames
    // nothing. The tree (static/ctxsum/tree.html, removed by .14) is framed
    // here by the harness, as the dashboard framed it, so its session
    // window is still measured against the dashboard around it.
    const ctxFrame = async () => {
      await page.evaluate(() => {
        if (document.querySelector("iframe.context-frame")) return;
        const f = document.createElement("iframe");
        f.className = "context-frame";
        f.style.cssText = "position:fixed;left:320px;top:40px;width:1000px;height:820px;border:0;z-index:50";
        f.src = "static/ctxsum/tree.html";
        document.body.appendChild(f);
      });
      const el = await page.waitForSelector("iframe.context-frame");
      const f = await el.contentFrame();
      await f.waitForFunction(() => /tree\.html$/.test(location.pathname) && document.documentElement.dataset.booted === "1"
        && window.ctxsumPage && window.ctxsumPage.st.busy === 0);
      return f;
    };
    let cf = await ctxFrame();
    const last = NAMES[NAMES.length - 1];
    const winFrame = async () => (await cf.waitForSelector("#win-frame")).contentFrame();
    const tabs = () => page.$$eval("#session-tabs .session-tab", (els) => els.map((e) => [e.dataset.name || e.textContent.trim(), e.classList.contains("pinned")]));
    const pins = () => page.evaluate(() => JSON.parse(localStorage.getItem("claunch_session_pins:/") || "[]"));

    // 1. opening the window creates no tab
    await cf.click(`.row[data-id="s:${last}"] .name`);
    await cf.press("#tree", "Shift+O");
    let wf = await winFrame();
    await wf.waitForFunction((n) => location.hash === `#/s/${n}` && typeof currentName !== "undefined" && currentName === n, last);
    await wf.waitForSelector("#term-pin", { state: "attached" });
    assert.deepEqual(await tabs(), [], "opening the window creates no tab");

    // 2. the pin chip in the window pins the session in the dashboard around it
    await wf.$eval("#term-pin", (e) => e.click());  // in the toolbar overflow at this width
    await page.waitForFunction((n) => [...document.querySelectorAll("#session-tabs .session-tab.pinned")].some((e) => e.textContent.includes(n)), last, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual(await pins(), [last]);
    await cf.press("body", "Escape").catch(() => {});
    await wf.press("body", "Escape");
    await cf.waitForFunction(() => document.querySelector("#win-backdrop").classList.contains("win-off"));
    assert.deepEqual(await pins(), [last], "the pin outlives the window");
    assert.ok((await tabs()).some(([n, on]) => n.includes(last) && on), `the pinned tab stays: ${JSON.stringify(await tabs())}`);
    await page.reload();
    await page.waitForFunction((n) => [...document.querySelectorAll("#session-tabs .session-tab.pinned")].some((e) => e.textContent.includes(n)), last, { timeout: HARNESS_TIMEOUT });

    // 3. ⇱ card in the window reveals the card in the dashboard's rail
    cf = await ctxFrame();
    await page.evaluate(() => { document.querySelector("#session-list").scrollTop = 0; });
    const inRail = (n) => page.evaluate((name) => {
      const row = document.querySelector(`#session-list [data-name="${name}"]`);
      if (!row) return null;
      const a = row.getBoundingClientRect(), b = document.querySelector("#session-list").getBoundingClientRect();
      return a.top >= b.top - 1 && a.bottom <= b.bottom + 1;
    }, n);
    assert.equal(await inRail(last), false, "the last card starts out of view");
    await cf.click(`.row[data-id="s:${last}"] .name`);
    await cf.press("#tree", "Shift+O");
    wf = await winFrame();
    await wf.waitForFunction((n) => typeof currentName !== "undefined" && currentName === n, last);
    await wf.$eval("#term-goto", (e) => e.click());
    await cf.waitForFunction(() => document.querySelector("#win-backdrop").classList.contains("win-off"));
    await page.waitForFunction((n) => {
      const row = document.querySelector(`#session-list [data-name="${n}"]`);
      if (!row) return false;
      const a = row.getBoundingClientRect(), b = document.querySelector("#session-list").getBoundingClientRect();
      return a.top >= b.top - 1 && a.bottom <= b.bottom + 1;
    }, last, { timeout: HARNESS_TIMEOUT });

    // 4. ⇱ card in the timeline page's window reveals the card in the dashboard's rail
    await page.evaluate(() => { location.hash = "#/timeline"; });
    const tl = await (await page.waitForSelector("iframe.timeline-frame")).contentFrame();
    await tl.waitForSelector(".lane-row");
    await page.evaluate(() => { document.querySelector("#session-list").scrollTop = 0; });
    assert.equal(await inRail(last), false, "the last card starts out of view (timeline)");
    await tl.waitForFunction(() => typeof openWin === "function" && typeof st !== "undefined" && st.view);
    await tl.evaluate((n) => openWin(n, null), last);
    await tl.waitForFunction(() => st.warm && st.warm.ready);
    const tw = await (await tl.waitForSelector("#win-frame")).contentFrame();
    await tw.waitForFunction((n) => typeof currentName !== "undefined" && currentName === n, last);
    await tw.waitForSelector("#term-goto", { state: "attached" });
    await tw.$eval("#term-goto", (e) => e.click());
    await tl.waitForFunction(() => document.querySelector("#win-backdrop").classList.contains("win-off") && st.win === null);
    await page.waitForFunction((n) => {
      const row = document.querySelector(`#session-list [data-name="${n}"]`);
      if (!row) return false;
      const a = row.getBoundingClientRect(), b = document.querySelector("#session-list").getBoundingClientRect();
      return a.top >= b.top - 1 && a.bottom <= b.bottom + 1;
    }, last, { timeout: HARNESS_TIMEOUT });

    assert.deepEqual(errors, []);
    console.log("ctxsumwin: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
