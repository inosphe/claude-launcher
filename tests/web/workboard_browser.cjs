/* The work board (#/work, workboard-page.js, claunch-7oy1d) in a real
   browser, against a fixture GET /api/workboard.

   It checks:
     1. rows are the matrix's epics in the board's order: a pinned row first,
        with its issue link, pin mark, decision badge and progress bar;
     2. the right side has the seven fixed columns and each event lands in
        its column (decisions, sessions, plan, child issues, threads,
        messages, pins);
     3. decision events are highlighted and carry their options and deadline;
     4. a session event carries the `type for this session` input, and Enter
        sends the line to POST /api/sessions/<name>/keys;
     5. a session tree without an issue is a row of its own;
     6. the old addresses #/timeline and #/context open the work board;
     7. no page errors.
   CLAUNCH_WORKBOARD_SHOT=<file> also writes a screenshot of the page. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html" };
const now = Math.floor(Date.now() / 1000);

const ev = (over) => ({
  id: "", kind: "", kind_label: "", issue: "c-1", session: null, title: "", detail: "",
  at: now - 60, href: null, needs_user: false, urgent: false, pinned: false, parked: false,
  options: [], closes_at: null, ...over,
});

const ROW = {
  id: "c-1", kind: "epic", issue_id: "c-1",
  issue: { id: "c-1", title: "분산 테스트 워커", status: "in_progress", priority: 1,
           issue_type: "epic", assignee: "s1", updated_at: now - 60, board: "claunch" },
  title: "분산 테스트 워커", project: "claunch", pinned: true, needs_user: 2, parked: 0,
  live: 2, busy: 1, sessions: 2, ended: 0,
  progress: { total: 2, done: 1, current: 1, percent: 50 },
  last_activity_at: now - 30,
  events: [
    ev({ id: "gate:g", kind: "gate", kind_label: "런 게이트", session: "s1-a",
         title: "coding-approval", detail: "코딩을 시작할까?", href: "#/s/s1-a",
         needs_user: true, options: ["approve", "reject"], closes_at: now + 240 }),
    ev({ id: "nudge:n", kind: "nudge", kind_label: "nudge", session: "s1",
         title: "nudge: improv", detail: "결정해 주세요", href: "#/s/s1", needs_user: true }),
    ev({ id: "session:s1", kind: "session", kind_label: "세션", session: "s1",
         title: "s1", detail: "분산 테스트 워커를 구현하자", href: "#/s/s1",
         pinned: true, state: "busy", status: "busy", live: true, role: "worker",
         input: true }),
    ev({ id: "session:s1-a", kind: "session", kind_label: "세션", session: "s1-a",
         title: "s1-a", detail: "리뷰", href: "#/s/s1-a",
         state: "idle", status: "idle", live: true, input: true }),
    ev({ id: "plan:s1", kind: "plan", kind_label: "plan", session: "s1",
         title: "구현 계획", detail: "1/3 단계 · 대기 1", href: "#/s/s1",
         needs_user: true, steps: 3, done: 1, waiting: 1 }),
    ev({ id: "issue:c-2", kind: "issue", kind_label: "일감", session: "s1-a",
         title: "워커 프로토콜", detail: "c-2 · s1-a", href: "#/beads/c-2",
         issue_id: "c-2", status: "in_progress", priority: 2, assignee: "s1-a" }),
    ev({ id: "thread:th-abcdef", kind: "thread", kind_label: "스레드", session: "s1",
         title: "논의", detail: "주제", href: "#/threads/tree/th-abcdef",
         open_asks: 1, thread: "th-abcdef" }),
    ev({ id: "message:msg-1", kind: "message", kind_label: "메시지", session: "s1",
         title: "s1 → s2", detail: "hello", mesh: "dev", msg_type: "say" }),
    ev({ id: "pin:s1:c-1", kind: "pin", kind_label: "pin", session: "s1",
         title: "s1", detail: "컨트리뷰트", href: "#/s/s1", pinned: true }),
  ],
};

const BOARD = {
  generated_at: now, project: null, projects: ["claunch", "gds6"],
  sources: { gates: "ok", beads: "ok" },
  counts: { rows: 2, pinned_rows: 1, needs_user: 2, parked: 1, events: 9,
            live_sessions: 2, busy_sessions: 1 },
  rows: [
    ROW,
    {
      id: "session:s9", kind: "session", issue_id: null, issue: null, title: "끝난 일",
      project: "gds6", pinned: false, needs_user: 0, parked: 1, live: 0, busy: 0,
      sessions: 1, ended: 1, progress: { total: 0, done: 0, current: 0, percent: 0 },
      last_activity_at: now - 86400,
      events: [
        ev({ id: "session:s9", kind: "session", kind_label: "세션", issue: null,
             session: "s9", title: "s9", href: "#/s/s9", live: false,
             category: "hold", state: "hold", input: true }),
      ],
    },
  ],
};

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  const errors = [];
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    page.on("pageerror", (e) => errors.push(String(e)));
    let boardReads = 0;
    const sent = [];
    const answer = (raw) => {
      const url = new URL(raw, "http://wb.test");
      if (url.pathname === "/api/workboard") { boardReads += 1; return BOARD; }
      return undefined;
    };
    await page.route("http://wb.test/**", async (route) => {
      const url = new URL(route.request().url());
      const req = route.request();
      if (req.method() === "POST" && /^\/api\/sessions\/[^/]+\/keys$/.test(url.pathname)) {
        const body = JSON.parse(req.postData() || "{}");
        sent.push({ path: url.pathname, body });
        return route.fulfill({ json: { ok: true } });
      }
      const direct = answer(url.pathname + url.search);
      if (direct !== undefined) return route.fulfill({ json: direct });
      if (url.pathname === "/api/batch") {
        const wanted = JSON.parse(req.postData() || "{}").paths || [];
        const answers = {};
        for (const p of wanted) {
          const got = answer(p);
          if (got !== undefined) answers[p] = got;
        }
        return route.fulfill({ json: { answers } });
      }
      if (url.pathname.startsWith("/api/")) return route.fulfill({ json: {} });
      const file = url.pathname === "/" ? "index.html" : url.pathname.replace("/static/", "");
      const body = fs.readFileSync(path.join(root, file));
      return route.fulfill({ body, contentType: TYPES[path.extname(file)] || "application/octet-stream" });
    });

    await page.goto("http://wb.test/#/work");
    await page.waitForSelector("#work-view .wb-row", { timeout: HARNESS_TIMEOUT });

    // 1. rows in order, the pinned epic first with its mark and progress
    const ids = await page.$$eval("#work-view .wb-row", els => els.map(e => e.dataset.issue));
    assert.deepEqual(ids, ["c-1", "session:s9"]);
    const first = page.locator("#work-view .wb-row").first();
    assert.match(await first.getAttribute("class"), /pinned/);
    assert.match(await first.getAttribute("class"), /has-needs/);
    assert.equal(await first.locator("a.wb-issue-id").getAttribute("href"), "#/beads/c-1");
    assert.equal(await first.locator(".wb-pin-mark").textContent(), "pin");
    assert.equal(await first.locator(".wb-epic-head .wb-badge.needs").textContent(), "결정 2");
    assert.equal(await first.locator(".wb-progress-text").textContent(), "하위 일감 1/2 · 진행 1");
    assert.equal(await first.locator(".wb-bar-fill").evaluate(e => e.style.width), "50%");

    // 2. the seven fixed columns, each carrying its kind
    const cols = await first.locator(".wb-cell").evaluateAll(els => els.map(e => e.dataset.col));
    assert.deepEqual(cols, ["decisions", "sessions", "plan", "issues", "threads", "messages", "pins"]);
    const cellIds = async (col) => first.locator(`.wb-cell[data-col="${col}"] .wb-ev`)
      .evaluateAll(els => els.map(e => e.dataset.event));
    assert.deepEqual(await cellIds("decisions"), ["gate:g", "nudge:n"]);
    assert.deepEqual(await cellIds("sessions"), ["session:s1", "session:s1-a"]);
    assert.deepEqual(await cellIds("plan"), ["plan:s1"]);
    assert.deepEqual(await cellIds("issues"), ["issue:c-2"]);
    assert.deepEqual(await cellIds("threads"), ["thread:th-abcdef"]);
    assert.deepEqual(await cellIds("messages"), ["message:msg-1"]);
    assert.deepEqual(await cellIds("pins"), ["pin:s1:c-1"]);

    // 3. a decision event is highlighted and carries options and deadline
    const gate = first.locator('.wb-ev[data-event="gate:g"]');
    assert.match(await gate.getAttribute("class"), /\bneeds\b/);
    assert.match(await gate.locator(".wb-options").textContent(), /approve \/ reject/);
    assert.match(await gate.locator(".wb-deadline").textContent(), /후 마감$/);
    assert.match(await first.locator('.wb-ev[data-event="pin:s1:c-1"]').getAttribute("class"), /\bpinned\b/);

    // 4. the session's input sends through POST /api/sessions/<name>/keys
    const input = first.locator('.wb-input[data-session="s1"]');
    await input.waitFor({ timeout: HARNESS_TIMEOUT });
    assert.match(await input.getAttribute("placeholder"), /^type for this session/);
    await input.fill("리뷰를 시작해 주세요");
    await input.press("Enter");
    await page.waitForFunction(() =>
      [...document.querySelectorAll("#work-view .wb-input-note")]
        .some(e => e.textContent === "sent"), null, { timeout: HARNESS_TIMEOUT });
    assert.equal(sent.length, 1);
    assert.equal(sent[0].path, "/api/sessions/s1/keys");
    assert.deepEqual(sent[0].body.keys, ["리뷰를 시작해 주세요", "Enter"]);
    assert.ok(sent[0].body.force === true && sent[0].body.input_id);

    // 5. a session tree without an issue is its own row
    const second = page.locator("#work-view .wb-row").nth(1);
    assert.equal(await second.locator("a.wb-session.wb-root").textContent(), "s9");
    assert.equal(await second.locator('a.wb-session.wb-root').getAttribute("href"), "#/s/s9");
    assert.equal(await second.locator(".wb-cell.col-decisions .wb-empty-cell").textContent(), "—");
    assert.match(await second.locator('.wb-ev[data-event="session:s9"]').getAttribute("class"), /\bparked\b/);

    if (process.env.CLAUNCH_WORKBOARD_SHOT) {
      await page.screenshot({ path: process.env.CLAUNCH_WORKBOARD_SHOT, fullPage: true });
    }

    // 6. the old addresses
    for (const old of ["#/timeline", "#/context"]) {
      await page.evaluate(() => { location.hash = "#/"; });
      await page.waitForFunction(() => document.getElementById("work-view").classList.contains("hidden"));
      await page.evaluate((h) => { location.hash = h; }, old);
      await page.waitForFunction(() => !document.getElementById("work-view").classList.contains("hidden"),
        null, { timeout: HARNESS_TIMEOUT });
      await page.waitForSelector("#work-view .wb-row", { timeout: HARNESS_TIMEOUT });
    }
    assert.ok(boardReads >= 1, "the board was read");

    assert.deepEqual(errors, [], "no page errors");
    console.log("workboard_browser: ok");
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
