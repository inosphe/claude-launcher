/* The work board (#/work, workboard-page.js, claunch-7oy1d) in a real
   browser, against a fixture GET /api/workboard.

   It checks:
     1. rows are the epics in the board's order: a pinned row first, with its
        issue link, pin mark, decision badge and progress bar;
     2. each row draws a horizontal time-flow canvas: an epic root node at the
        left, event nodes in chronological columns (newest right), flow bands
        by related work, and relation edges (root -> issue -> session -> its
        plan/decision, session spawn parent -> child);
     3. a decision waiting on the user on a pinned row is marked "hot" and
        repeated in the attention strip above the rows;
     4. clicking a decision node opens the detail panel with its options and
        deadline; clicking a session node opens the panel with the
        `type for this session` input, and Enter sends the line to
        POST /api/sessions/<name>/keys;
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
  interested: true, options: [], closes_at: null, ...over,
});

const ROW = {
  id: "c-1", kind: "epic", issue_id: "c-1",
  issue: { id: "c-1", title: "분산 테스트 워커", status: "in_progress", priority: 1,
           issue_type: "epic", assignee: "s1", updated_at: now - 60, board: "claunch" },
  title: "분산 테스트 워커", project: "claunch", pinned: true, needs_user: 2, parked: 0,
  live: 2, busy: 1, sessions: 2, ended: 0,
  progress: { total: 2, done: 1, current: 1, percent: 50 },
  last_activity_at: now - 30,
  issue_edges: [{ from: "c-2", to: "c-1", type: "parent-child" }],
  events: [
    ev({ id: "issue:c-2", kind: "issue", kind_label: "일감", session: "s1-a",
         title: "워커 프로토콜", detail: "c-2 · s1-a", href: "#/beads/c-2",
         issue_id: "c-2", parent_issue: "c-1", status: "in_progress", priority: 2,
         assignee: "s1-a", at: now - 500 }),
    ev({ id: "session:s1", kind: "session", kind_label: "세션", session: "s1",
         title: "s1", detail: "분산 테스트 워커를 구현하자", href: "#/s/s1",
         issues: ["c-2"], pinned: true, state: "busy", status: "busy", live: true,
         role: "worker", input: true, at: now - 400 }),
    ev({ id: "session:s1-a", kind: "session", kind_label: "세션", session: "s1-a",
         title: "s1-a", detail: "리뷰", href: "#/s/s1-a", parent: "s1",
         issues: [], state: "idle", status: "idle", live: true, input: true,
         at: now - 300 }),
    ev({ id: "plan:s1", kind: "plan", kind_label: "plan", session: "s1",
         title: "구현 계획", detail: "1/3 단계", href: "#/s/s1",
         steps: 3, done: 1, waiting: 0, at: now - 250 }),
    ev({ id: "gate:g", kind: "gate", kind_label: "런 게이트", session: "s1-a",
         title: "coding-approval", detail: "코딩을 시작할까?", href: "#/s/s1-a",
         needs_user: true, options: ["approve", "reject"], closes_at: now + 240,
         at: now - 200 }),
    ev({ id: "nudge:n", kind: "nudge", kind_label: "nudge", session: "s1",
         title: "nudge: improv", detail: "결정해 주세요", href: "#/s/s1",
         needs_user: true, at: now - 150 }),
    ev({ id: "thread:th-abcdef", kind: "thread", kind_label: "스레드", session: "s1",
         title: "논의", detail: "주제", href: "#/threads/tree/th-abcdef",
         issues: ["c-2"], open_asks: 1, thread: "th-abcdef", at: now - 120 }),
    ev({ id: "message:msg-1", kind: "message", kind_label: "메시지", session: "s1",
         title: "s1 → s2", detail: "hello", mesh: "dev", msg_type: "say",
         sessions: ["s1"], at: now - 90 }),
    ev({ id: "pin:s1:c-1", kind: "pin", kind_label: "pin", session: "s1",
         title: "s1", detail: "컨트리뷰트", href: "#/s/s1", pinned: true,
         pin_issue: "c-1", note: "컨트리뷰트", at: now - 60 }),
  ],
};

const BOARD = {
  generated_at: now, project: null, projects: ["claunch", "gds6"],
  sources: { gates: "ok", beads: "ok" },
  counts: { rows: 2, pinned_rows: 1, needs_user: 2, parked: 1, events: 10,
            live_sessions: 2, busy_sessions: 1, interested_waiting: 2 },
  attention: [
    { row_id: "c-1", row_title: "분산 테스트 워커", row_issue: "c-1",
      event_id: "gate:g", kind: "gate", kind_label: "런 게이트",
      title: "coding-approval", session: "s1-a", at: now - 200, href: "#/s/s1-a",
      urgent: false },
    { row_id: "c-1", row_title: "분산 테스트 워커", row_issue: "c-1",
      event_id: "nudge:n", kind: "nudge", kind_label: "nudge",
      title: "nudge: improv", session: "s1", at: now - 150, href: "#/s/s1",
      urgent: false },
  ],
  rows: [
    ROW,
    {
      id: "session:s9", kind: "session", issue_id: null, issue: null, title: "끝난 일",
      project: "gds6", pinned: false, needs_user: 0, parked: 1, live: 0, busy: 0,
      sessions: 1, ended: 1, progress: { total: 0, done: 0, current: 0, percent: 0 },
      last_activity_at: now - 86400, issue_edges: [],
      events: [
        ev({ id: "session:s9", kind: "session", kind_label: "세션", issue: null,
             session: "s9", title: "s9", href: "#/s/s9", live: false,
             category: "hold", state: "hold", interested: false, input: true }),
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

    // 2. the time-flow canvas: root node, chronological columns, bands, edges
    const nodes = await first.locator(".wb-node").evaluateAll(els => els.map(e => ({
      key: e.dataset.node, band: e.dataset.band, left: parseFloat(e.style.left),
    })));
    const byKey = Object.fromEntries(nodes.map(n => [n.key, n]));
    assert.ok(byKey["epic:c-1"], "the epic root node is drawn");
    assert.ok(byKey["session:s1-a"] && byKey["gate:g"] && byKey["pin:s1:c-1"]);
    assert.equal(nodes[0].key, "epic:c-1");
    assert.equal(byKey["epic:c-1"].left, Math.min(...nodes.map(n => n.left)));
    assert.ok(byKey["pin:s1:c-1"].left > byKey["gate:g"].left);
    assert.ok(byKey["gate:g"].left > byKey["session:s1"].left);
    // bands by flow: the session lineage holds its issue, sessions and attachments
    assert.equal(byKey["epic:c-1"].band, "band:c-1");
    for (const k of ["issue:c-2", "session:s1", "session:s1-a", "gate:g", "nudge:n",
                     "plan:s1", "thread:th-abcdef", "message:msg-1", "pin:s1:c-1"]) {
      assert.equal(byKey[k].band, "band:session:s1", k);
    }
    const bandKeys = await first.locator(".wb-band").evaluateAll(els => els.map(e => e.dataset.band));
    assert.deepEqual(bandKeys, ["band:c-1", "band:session:s1"]);
    const edgeClasses = await first.locator("svg.wb-edges path.wb-edge")
      .evaluateAll(els => els.map(e => e.getAttribute("class")));
    // the default view draws the band time spines and the entry connector only
    for (const want of ["e-flow", "e-entry"]) {
      assert.ok(edgeClasses.some(c => c.includes(want)), want);
    }
    for (const gone of ["e-parent", "e-works", "e-spawn", "e-attach"]) {
      assert.ok(!edgeClasses.some(c => c.includes(gone)), `exact edge ${gone} is not drawn by default`);
    }
    // edges are rounded orthogonal grid paths (no bezier curves)
    const edgeDs = await first.locator("svg.wb-edges path.wb-edge")
      .evaluateAll(els => els.map(e => e.getAttribute("d")));
    assert.ok(edgeDs.every(d => !/C/.test(d)), "no cubic curves in edge paths");

    // a canvas opens at its right edge (the newest end of the time axis), and
    // drag-panning scrolls it horizontally with the pointer
    const flowBox = await first.locator(".wb-flow").boundingBox();
    assert.ok(flowBox && flowBox.width > 200);
    const flowPos = await first.locator(".wb-flow").evaluate(e => ({
      left: e.scrollLeft, max: e.scrollWidth - e.clientWidth,
    }));
    assert.ok(flowPos.max > 0, "the fixture canvas is wider than the viewport");
    assert.ok(flowPos.left >= flowPos.max - 2,
      `the first view opens at the newest end (${flowPos.left}/${flowPos.max})`);
    const scrollBefore = flowPos.left;
    await page.mouse.move(flowBox.x + 300, flowBox.y + 40);
    await page.mouse.down();
    await page.mouse.move(flowBox.x + 700, flowBox.y + 40, { steps: 8 });
    await page.mouse.up();
    const scrollAfter = await first.locator(".wb-flow").evaluate(e => e.scrollLeft);
    assert.ok(scrollAfter < scrollBefore, `drag panned the canvas (${scrollBefore} -> ${scrollAfter})`);

    // 3. interested decisions are hot and repeated in the attention strip
    const gateNode = first.locator('.wb-node[data-node="gate:g"]');
    assert.match(await gateNode.getAttribute("class"), /\bhot\b/);
    assert.match(await gateNode.textContent(), /관심 · 결정/);
    const attention = page.locator("#work-view .wb-attention-item");
    assert.equal(await attention.count(), 2);
    assert.match(await attention.first().textContent(), /coding-approval/);

    // 4a. clicking a decision node opens the detail panel with options and deadline
    await gateNode.click();
    assert.ok(await first.locator("svg.wb-edges path.wb-edge.sel").count() > 0,
      "the selected node's exact relations are drawn");
    const detail = first.locator(".wb-detail");
    assert.match(await detail.locator(".wb-options").textContent(), /approve \/ reject/);
    assert.match(await detail.locator(".wb-deadline").textContent(), /후 마감$/);
    assert.match(await detail.locator(".wb-ev").getAttribute("class"), /\bhot\b/);

    // 4b. clicking a session node shows the input; Enter sends to /keys
    await first.locator('.wb-node[data-node="session:s1"]').click();
    const input = first.locator('.wb-detail .wb-input[data-session="s1"]');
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
    assert.ok(await second.locator('.wb-node[data-node="session:s9"]').count());
    assert.deepEqual(
      await second.locator(".wb-band").evaluateAll(els => els.map(e => e.dataset.band)),
      ["band:session:s9"]);
    assert.match(await second.locator(".wb-detail-hint").textContent(), /노드를 누르면/);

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
