/* In the mobile layout (app.js MOBILE_MQ, max-width 820px) there is no
   floating dock; Chat and Operator are reached from the pages
   (claunch-8czp7.3).

   The dock (#fab-dock: chat.js's Chat segment and operator_fab.js's Operator
   segment) sat over the row of buttons under the terminal on a 390px screen.
   What is held here, in a real browser with the shipped UI and a fixture
   daemon:

   - at 390px the dock is in the page (both scripts ran) and is not shown, on
     home and on a session page with its input bar up;
   - 더보기 (#/menu) lists Chat, and picking it opens the Chat page with the
     fixture room in it;
   - the Observer tab's top-bar Operator button opens the Operator
     conversation (#observer-dock) with the fixture operator in it;
   - Alt+O still opens the Operator dialog at 390px;
   - at 820px (no tab bar there, mobiletabs_browser.cjs) the dock is not
     shown either, and the rail's page grid (#rail-nav) carries Chat and
     Observer, whose top bar again carries Operator;
   - at 1280px the dock is shown with both segments. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const at = (n) => new Date(Date.UTC(2026, 10, 12, 9, 0, n)).toISOString();
const sessions = ["s101", "s102"].map((name) => ({
  name, status: "running", cwd: "/repo/claunch", harness: "claude", profile: "work",
  role: "worker", created_at: at(0), task: "fixture task " + name,
}));
const messages = [{ seq: 1, id: "h1", at: at(1), key: "historyKey01", name: "old", machine: "", body: "history" }];
const room = () => ({ mesh: "m", address: "m@pcA", project: "", authority: "pcA", local: true,
  last_seq: messages.length, last: messages[messages.length - 1] });
const feed = [
  { id: "p1", at: at(2), kind: "post", role: "bot", text: "관찰 보고", level: "info", refs: [], thread: "th-a" },
  { id: "a1", at: at(3), kind: "ask", role: "bot", type: "approve", text: "재시작할까요?", choices: [],
    level: "urgent", refs: [], answer: null, thread: "th-a" },
];
const operator = {
  id: "op1", name: "ops-a", all: true, projects: [], profile: null, model: null, effort: null, watch: true,
  created_at: at(0), workflow: "operator-v2", qa: false, gds6_url: null, operator: null, pending: 1, unseen: 1,
};
const threads = [{ id: "th-a", title: "대화", status: "open", updated_at: at(3), messages: 2, pending: 1, last: feed[1] }];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    const json = (v) => res.end(JSON.stringify(v));
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    if (url.pathname === "/api/daemon") return json({ version: "fixture", boot_id: "test" });
    if (url.pathname === "/api/sessions") return json({ sessions, llm_configured: true });
    if (url.pathname.endsWith("/capture")) return json({ lines: ["Session snapshot"] });
    if (/^\/api\/sessions\/[^/]+\/meta$/.test(url.pathname)) {
      const name = decodeURIComponent(url.pathname.split("/")[3]);
      return json({ session: sessions.find((s) => s.name === name) || { name } });
    }
    if (url.pathname === "/api/chat/rooms") return json({ machine: "pcA", rooms: [room()] });
    if (url.pathname === "/api/chat/rooms/m/messages") {
      const after = url.searchParams.get("after");
      return json({ ...room(), messages: after == null ? messages : messages.slice(Number(after)) });
    }
    if (url.pathname === "/api/observer") {
      return json({ enabled: false, scope: "all", sessions: [
        { name: "s101", status: "busy", running: true, meshes: [], summary: "작업 중", events: [] }] });
    }
    if (url.pathname === "/api/operators") return json({ operators: [operator] });
    if (url.pathname === "/api/operators/op1") {
      if (req.method !== "GET") return json(operator);
      return json({ ...operator, threads, thread: "th-a", feed, sessions: [], gates: [] });
    }
    if (url.pathname === "/api/operators/op1/seen") return json(operator);
    if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles|projects)$/.test(url.pathname)) return json([]);
    return json({});
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

const shown = (page, sel) => page.evaluate((s) => {
  const e = document.querySelector(s);
  if (!e) return null;
  const r = e.getBoundingClientRect();
  return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== "hidden";
}, sel);
const goto = async (page, hash) => {
  await page.evaluate((h) => { location.hash = h; }, hash);
  await page.waitForTimeout(350);
};

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true, executablePath: process.env.CLAUNCH_CHROMIUM || undefined }));
  const origin = `http://127.0.0.1:${server.address().port}`;
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      window.addEventListener("DOMContentLoaded", () => {
        const style = document.createElement("style");
        style.textContent = "*, *::before, *::after { animation: none !important; transition: none !important; }"
          + " #notices { display: none !important; }";
        document.head.appendChild(style);
      });
    });
    await page.goto(origin + "/#/");
    await page.waitForSelector("#fab-dock .chat-fab", { state: "attached" });
    await page.waitForSelector("#fab-dock .operator-fab", { state: "attached" });
    await page.waitForTimeout(300);

    // The dock is in the page and not on screen: home, and a session page
    // with its input bar.
    assert.equal(await shown(page, "#fab-dock"), false, "no dock on home at 390px");
    await goto(page, "#/s/s101");
    await page.evaluate(() => document.getElementById("term-input").classList.remove("hidden"));
    assert.equal(await shown(page, "#fab-dock"), false, "no dock on a session page at 390px");
    await page.evaluate(() => document.getElementById("term-input").classList.add("hidden"));

    // Chat: 더보기 lists it, and the pick opens the Chat page.
    await goto(page, "#/");
    await page.click('#mobile-tabs a[data-page="menu"]');
    await page.waitForSelector('#menu-list a[data-page="chat"]');
    assert.equal(await page.getAttribute('#menu-list a[data-page="chat"]', "href"), "#/chat");
    await page.click('#menu-list a[data-page="chat"]');
    await page.waitForSelector("body.chat-page");
    assert.equal(await page.evaluate(() => document.body.dataset.page), "chat");
    await page.waitForSelector("#chat-view .chat-room-pick");
    assert.equal(await shown(page, "#chat-view .chat-room-pick"), true, "the Chat page shows its room");
    assert.equal(await shown(page, "#fab-dock"), false);

    // Operator: the Observer tab, then the top bar's Operator button.
    await page.click('#mobile-tabs a[data-page="observer"]');
    await page.waitForSelector("body.observer-active");
    assert.equal(await shown(page, "#observer-mobile-operator"), true, "the top bar carries Operator");
    if (await page.getAttribute("#observer-mobile-operator", "aria-pressed") !== "true") {
      await page.click("#observer-mobile-operator");
    }
    assert.equal(await page.getAttribute("#observer-mobile-operator", "aria-pressed"), "true");
    await page.waitForSelector("#observer-operators .op-tab");
    assert.equal(await shown(page, "#observer-dock"), true, "the Operator conversation is open");
    assert.equal(await shown(page, "#observer-operators .op-tab"), true);
    assert.match(await page.evaluate(() => document.getElementById("observer-operators").textContent), /ops-a/);
    assert.equal(await shown(page, "#fab-dock"), false);

    // Alt+O is unchanged: it opens the Operator dialog on a phone too.
    await goto(page, "#/");
    await page.keyboard.press("Alt+o");
    await page.waitForSelector(".opfab-modal[open]");
    await page.keyboard.press("Escape");
    await page.waitForSelector(".opfab-modal[open]", { state: "detached" });

    // 820px, the tablet end of the mobile layout: no dock, and the rail's
    // grid is the page list.
    await page.setViewportSize({ width: 820, height: 1180 });
    await goto(page, "#/");
    await page.waitForTimeout(300);
    assert.equal(await shown(page, "#fab-dock"), false, "no dock at 820px");
    assert.equal(await shown(page, "#mobile-tabs"), false);
    assert.equal(await shown(page, '#rail-nav a[data-page="chat"]'), true, "the grid lists Chat at 820px");
    await page.click('#rail-nav a[data-page="chat"]');
    await page.waitForSelector("body.chat-page");
    assert.equal(await shown(page, "#chat-view .chat-room-pick"), true);
    await goto(page, "#/");
    await page.waitForTimeout(300);
    await page.click('#rail-nav a[data-page="observer"]');
    await page.waitForSelector("body.observer-active");
    assert.equal(await shown(page, "#observer-mobile-operator"), true, "the top bar carries Operator at 820px");
    assert.equal(await shown(page, "#observer-dock"), true, "the Operator conversation stays open");

    // The desktop keeps the dock, both segments in it.
    await goto(page, "#/");
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.waitForTimeout(200);
    assert.equal(await shown(page, "#fab-dock"), true, "the dock is on screen at 1280px");
    assert.equal(await shown(page, "#fab-dock .chat-fab"), true);
    assert.equal(await shown(page, "#fab-dock .operator-fab"), true);

    assert.deepEqual(errors, []);
    console.log("mobilefab ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
