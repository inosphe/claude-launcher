/* The timeline page in a real browser (th-b8af04, claunch-ue1q6): the lanes
   are sessions in spawn order, the bands are category nodes, the panel's
   cflow gate buttons answer, the cursor is kept in localStorage, and an
   interaction hands the keyboard back to the canvas.

   Serves the real /timeline/ page and its assets against a fixture view, so
   what is measured is the page's own code -- not a copy of it:
     1. the 묶음 select defaults to 세션 위상 · 카테고리 and the bands are the
        category paths, the catch-all 미분류 last;
     2. inside a band a child session's lane sits under the session that
        spawned it, indented (the lane rows carry the spawn order);
     3. an open `ask` gate draws one button per option, a press opens the
        confirm box, and 보내기 posts /api/timeline/cmd/gate.answer -- the
        report that the panel's gate buttons do nothing;
     4. the selected decision is stored in localStorage and comes back after
        a reload, with its lane highlighted;
     5. changing a control returns focus to the canvas, so ArrowRight still
        walks the decisions. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const now = new Date("2026-11-12T01:00:00Z");
const at = (minAgo) => new Date(now.getTime() - minAgo * 60000).toISOString();
const iso = (minAgo) => at(minAgo).replace(".000Z", "Z");

const lane = (id, depth, parent, extra = {}) => ({
  id, depth, parent, sessions: [id.slice("session:".length)], open: 0, project: "p",
  kind: "session", ref: id.slice("session:".length), title: `${id} task`, status: "running", ...extra,
});

const VIEW = {
  now: iso(0), from: iso(24 * 60), hours: 24, version: 7, staticHash: "fixture",
  bands: [
    { name: "cflow-v2 / gates", categorized: true, open: 1,
      lanes: [lane("session:lead", 0, null), lane("session:w1", 1, "session:lead", { open: 1 }),
              lane("session:w3", 1, "session:lead")] },
    { name: "미분류", categorized: false, open: 0,
      lanes: [lane("session:w2", 0, null)] },
  ],
  decisions: [
    { key: "gate:lead:r1:ask:ask2-x", kind: "decision", source: "gate", session: "lead",
      t: iso(90), t_close: null, state: "open", closer: null, title: "settle/closure-choice",
      body: "게이트 질문", body_more: false, lane: "session:lead", tier: 1, words: ["blocking"],
      tier_rule: null,
      payload: { gate_kind: "ask", cwd: "/w", scope: "lead@main", workflow: "improv-worker-v2",
        item: "ask2-x", run_id: "r1",
        card: { kind: "ask", instance: "settle/closure-choice.call/ask-pose@351",
          label: "settle/closure-choice", recommended: "approve",
          options: [{ name: "approve", description: "진행" },
                    { name: "decline", description: "거절" },
                    { name: "reframe", description: "질문을 다시" }] } } },
    { key: "qa:q1", kind: "decision", source: "qa", session: "w1", t: iso(120), t_close: null,
      state: "open", closer: null, title: "설계 확인", body: "질문", body_more: false,
      lane: "session:w1", tier: 1, words: ["blocking"], tier_rule: null,
      payload: { id: "q1", options: [{ label: "예" }, { label: "아니오" }] } },
    { key: "tmsg:th-x:1", kind: "decision", source: "thread", session: "w3", t: iso(200),
      t_close: iso(190), state: "user", closer: "사용자가 처리", title: "보고", body: "읽을 글",
      body_more: false, lane: "session:w3", tier: 2, words: ["deferrable"], tier_rule: null,
      payload: { thread: "th-x", thread_title: "보고" } },
    { key: "tmsg:th-y:2", kind: "decision", source: "thread", session: "w2", t: iso(210),
      t_close: null, state: "open", closer: null, title: "보고", body: "읽을 글",
      body_more: false, lane: "session:w2", tier: 2, words: ["deferrable"], tier_rule: null,
      payload: { thread: "th-y", thread_title: "보고" } },
  ],
  events: [],
  segments: [], edges: [],
  sessions: {
    lead: { status: "running", category: "running", project: "p", issue: "x-1", role: "leader",
            task: "lead task", parent: null },
    w1: { status: "running", category: "running", project: "p", issue: "x-2", role: "worker",
          task: "w1 task", parent: "lead" },
    w2: { status: "running", category: "running", project: "p", issue: null, role: "worker",
          task: "w2 task", parent: null },
    w3: { status: "idle", category: "hold", project: "p", issue: "x-3", role: "worker",
          task: "w3 task", parent: "lead" },
  },
  hidden: null, collectors: {}, dashboard: "../", static: "fixture", boot: "fixture",
};

const posts = [];
const TYPES = { ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                ".html": "text/html; charset=utf-8" };
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj, status = 200) => {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify(obj));
  };
  if (p.startsWith("/api/")) {
    if (req.method === "POST") {
      let body = "";
      req.on("data", (c) => { body += c; });
      req.on("end", () => {
        posts.push([p, body]);
        json({ ok: true, command: p.split("/").pop(), seq: posts.length, daemon_path: "/x",
               response: { ok: true } });
      });
      return;
    }
    if (p === "/api/timeline/view") return json(VIEW);
    if (p === "/api/timeline/version") return json({ version: VIEW.version, static: "fixture", boot: "fixture" });
    if (p === "/api/timeline/commands") return json({ commands: [] });
    if (p.startsWith("/api/timeline/event/")) {
      const key = decodeURIComponent(p.slice("/api/timeline/event/".length));
      const d = VIEW.decisions.find((x) => x.key === key);
      return d ? json(d) : json({ error: "no such event" }, 404);
    }
    if (/^\/api\/timeline\/session\/[^/]+\/context$/.test(p))
      return json({ session: "x", task: "", briefing: null });
    if (/^\/api\/timeline\/session\/[^/]+$/.test(p)) return json({ session: "x", events: [], doc: {} });
    if (p.startsWith("/api/timeline/thread/")) return json({ messages: [] });
    return json({ error: "not in the fixture" }, 404);
  }
  // "/" is the dashboard: the page warms a hidden frame of it 1.5s after boot
  // (ensureWarm), so the fixture answers it with a stand-in document
  if (p === "/") {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
    res.end("<!doctype html><html><head><meta charset=utf-8></head><body>dashboard stub</body></html>");
    return;
  }
  const file = p === "/timeline" || p === "/timeline/" ? path.join(root, "timeline", "index.html")
    : p.startsWith("/static/") ? path.join(root, p.slice("/static/".length)) : null;
  if (!file || !fs.existsSync(file)) { res.writeHead(404); res.end("not found"); return; }
  res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream",
                       "Cache-Control": "no-store" });
  res.end(fs.readFileSync(file));
});

const cursorStore = (page) => page.evaluate(() => localStorage.getItem("claunch.timeline.cursor"));
const laneIds = (page) => page.$$eval(".lane-id", (els) => els.map((e) => e.textContent));

(async () => {
  const port = await safeListen(server);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const missing = [];
  page.on("response", (r) => { if (r.status() === 404) missing.push(r.url()); });
  page.on("console", (m) => { if (m.type() === "error" && !/404/.test(m.text())) errors.push(m.text()); });
  try {
    await page.goto(`http://127.0.0.1:${port}/timeline/`, { waitUntil: "networkidle" });
    await page.waitForSelector(".lane-row");

    // 1. the default grouping and the band names
    assert.equal(await page.$eval("#group", (e) => e.value), "session");
    const bands = await page.$$eval(".band-text", (els) => els.map((e) => e.textContent));
    assert.deepEqual(bands, ["cflow-v2 / gates", "미분류"], `bands: ${JSON.stringify(bands)}`);

    // 2. the spawn tree orders the lanes inside the band
    assert.deepEqual(await laneIds(page),
      ["lead", "w1", "w3", "w2"], "a child session sits under the session that spawned it");
    const indents = await page.$$eval(".lane-row", (rows) => rows.map((r) => r.querySelectorAll(".lane-tree").length));
    assert.deepEqual(indents, [0, 1, 1, 0], "the children are drawn indented");

    // 3. the panel's gate buttons answer
    await page.evaluate(() => {
      document.querySelector('.hit[data-dec="gate:lead:r1:ask:ask2-x"]')
        .dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    });
    const opts = await page.$$eval("#detail .opt[data-opt]", (els) => els.map((e) => e.dataset.opt));
    assert.deepEqual(opts, ["approve", "decline", "reframe"]);
    await page.evaluate(() => {
      document.querySelector('#detail .opt[data-opt="approve"]')
        .dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    });
    await page.waitForSelector("#confirm .confirm");
    assert.match(await page.$eval("#confirm", (e) => e.textContent), /응답: approve/);
    await page.evaluate(() => {
      document.querySelector("#c-go").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await page.waitForFunction(() => /전송됨/.test((document.querySelector("#result") || {}).textContent || ""));
    const gatePost = posts.find(([p]) => p === "/api/timeline/cmd/gate.answer");
    assert.ok(gatePost, "the press posted gate.answer");
    assert.deepEqual(JSON.parse(gatePost[1]),
      { key: "gate:lead:r1:ask:ask2-x", option: "approve", reason: "" });

    // 4. the cursor is stored and comes back, on a highlighted lane
    await page.evaluate(() => {
      document.querySelector('.hit[data-dec="qa:q1"]')
        .dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    });
    await page.waitForTimeout(150);
    const stored = JSON.parse(await cursorStore(page));
    assert.equal(stored.key, "qa:q1");
    assert.equal(stored.lane, "session:w1");
    assert.ok(await page.$eval(".lane-sel .lane-id", (e) => e.textContent === "w1"),
      "the selected decision's lane is highlighted");
    assert.ok(await page.$(".sel-halo, .cursor-halo"), "the selected point carries a halo");

    await page.reload({ waitUntil: "networkidle" });
    await page.waitForSelector(".lane-row");
    await page.waitForTimeout(300);
    const title = await page.$eval("#detail .title", (e) => e.textContent);
    assert.match(title, /설계 확인/, `the panel came back on the stored decision: ${title}`);
    assert.deepEqual(JSON.parse(await cursorStore(page)).key, "qa:q1");

    // 5. a control hands the keyboard back to the canvas
    await page.selectOption("#group", "pm");
    await page.waitForTimeout(500);
    assert.equal(await page.evaluate(() => document.activeElement.id), "canvas",
      "the select gives focus back");
    const before = await page.$eval("#cursor-pos", (e) => e.textContent);
    await page.keyboard.press("ArrowRight");
    await page.waitForTimeout(200);
    const after = await page.$eval("#cursor-pos", (e) => e.textContent);
    assert.notEqual(after, before, "ArrowRight still walks the decisions");

    assert.deepEqual(missing.filter((u) => !/favicon/.test(u)), [], "no fixture path is missing");
    assert.deepEqual(errors, []);
    console.log("ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
