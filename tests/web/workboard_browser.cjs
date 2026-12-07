/* The work board (#/work, workboard-page.js, claunch-29dda) in a real
   browser, against a fixture GET /api/workboard and /api/beads/issues.

   It checks:
     1. the queue lists the open decisions in the board's order, each with the
        chain from its tree's root to the session that waits;
     2. a tree card lists its live sessions indented under the root and folds
        the ended ones behind 「종료된 세션 N개 보기」; the toggle shows them;
     3. issue titles arrive from /api/beads/issues after the board is drawn;
     4. the resting trees and the parked decisions are folded sections;
     5. the old addresses #/timeline and #/context open the work board;
     6. no page errors.
   CLAUNCH_WORKBOARD_SHOT=<file> also writes a screenshot of the page. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html" };
const now = Math.floor(Date.now() / 1000);

const node = (name, depth, over = {}) => ({
  name, depth, parent: null, category: "running", status: "idle", live: true,
  project: "claunch", issue: null, task_line: "", role: null, created_at: now - 3600,
  last_activity_at: now - 120, held_at: null, needs: 0, parked: 0, parent_waits: 0,
  child_count: 0, ...over });

const BOARD = {
  generated_at: now, project: null, projects: ["claunch", "gds6"], sources: { gates: "ok" },
  counts: { needs: 2, parked: 1, active_trees: 1, resting_trees: 1, live_sessions: 3,
            busy_sessions: 1, dropped_decisions: 0 },
  needs: [
    { key: "spawn:x", kind: "spawn", kind_label: "생성 승인", session: "s1", root: "s1",
      title: "자식 세션 생성 (worker)", detail: "일감 c-2", opened_at: now - 900,
      closes_at: now + 240, urgent: false, options: [] },
    { key: "gate:g", kind: "gate", kind_label: "런 게이트", session: "s1-a", root: "s1",
      title: "coding-approval", detail: "코딩을 시작할까?", opened_at: now - 60,
      closes_at: null, urgent: false, options: ["approve", "reject"] },
  ],
  trees: [{
    root: "s1", project: "claunch", issue: "c-1", task_line: "분산 테스트 워커를 구현하자",
    active: true, sessions: 4, live: 3, busy: 1, ended: 1, needs: 2, parked: 0,
    oldest_need_at: now - 900, last_activity_at: now - 30,
    nodes: [
      node("s1", 0, { issue: "c-1", needs: 1 }),
      node("s1-a", 1, { parent: "s1", status: "busy", issue: "c-2", needs: 1, role: "worker" }),
      node("s1-a-1", 2, { parent: "s1-a", task_line: "리뷰어", parent_waits: 1 }),
      node("s1-b", 1, { parent: "s1", category: "hold", live: false, issue: "c-3" }),
    ],
  }],
  resting: [{
    root: "s9", project: "gds6", issue: null, task_line: "끝난 일", active: false, sessions: 1,
    live: 0, busy: 0, ended: 1, needs: 0, parked: 1, oldest_need_at: null,
    last_activity_at: now - 86400,
    nodes: [node("s9", 0, { category: "hold", live: false, parked: 1 })],
  }],
  parked: [{ key: "gate:r", kind: "gate", kind_label: "런 게이트", session: "s9", root: "s9",
             title: "settle/release-decision/ask-pose", detail: "", opened_at: now - 86400,
             closes_at: null, urgent: false, options: ["end", "hold"] }],
};
const ISSUES = { "c-1": "분산 테스트 워커", "c-2": "워커 프로토콜", "c-3": "정리" };

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  const errors = [];
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    page.on("pageerror", (e) => errors.push(String(e)));
    let boardReads = 0;
    const issueAsks = [];
    // A GET may come alone or folded into /api/batch (app.js api()); both
    // are answered from here.
    const answer = (raw) => {
      const url = new URL(raw, "http://wb.test");
      if (url.pathname === "/api/workboard") { boardReads += 1; return BOARD; }
      if (url.pathname === "/api/beads/issues") {
        const ids = (url.searchParams.get("ids") || "").split(",").filter(Boolean);
        issueAsks.push(ids);
        return { available: true, missing: [], unread: [],
          issues: ids.filter(i => ISSUES[i]).map(i => ({ id: i, title: ISSUES[i], status: "open" })) };
      }
      return undefined;
    };
    await page.route("http://wb.test/**", async (route) => {
      const url = new URL(route.request().url());
      const direct = answer(url.pathname + url.search);
      if (direct !== undefined) return route.fulfill({ json: direct });
      if (url.pathname === "/api/batch") {
        const wanted = JSON.parse(route.request().postData() || "{}").paths || [];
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
    await page.waitForSelector("#work-view .wb-tree", { timeout: HARNESS_TIMEOUT });

    // 1. the queue, in order, each with its chain
    const rows = page.locator("#work-view .wb-decision");
    const titles = await page.$$eval("#work-view > section.wb-section:first-of-type .wb-decision-title",
      els => els.map(e => e.textContent));
    assert.deepEqual(titles, ["자식 세션 생성 (worker)", "coding-approval"]);
    const chain = await rows.nth(1).locator(".wb-decision-where a.wb-session").allTextContents();
    assert.deepEqual(chain, ["s1", "s1-a"]);
    assert.match(await rows.nth(0).locator(".wb-deadline").textContent(), /후 마감$/);
    assert.equal(await page.locator('#work-view a.wb-target[href="#/s/s1-a"]').count(), 1);

    // 2. live sessions indented, the ended one folded
    const names = () => page.$$eval("#work-view .wb-tree .wb-node a.wb-session", els => els.map(e => e.textContent));
    assert.deepEqual(await names(), ["s1-a", "s1-a-1"]);
    const fold = page.locator("#work-view .wb-tree button.wb-fold");
    assert.equal(await fold.textContent(), "종료된 세션 1개 보기");
    const pad = await page.$$eval("#work-view .wb-tree .wb-node", els => els.map(e => e.style.paddingLeft));
    assert.deepEqual(pad, ["6px", "24px"]);
    await fold.click();
    assert.deepEqual(await names(), ["s1-a", "s1-a-1", "s1-b"]);

    // 3. issue titles arrive
    await page.waitForFunction(() => [...document.querySelectorAll("#work-view .wb-issue-title")]
      .some(e => e.textContent === "워커 프로토콜"), null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual(issueAsks[0].slice().sort(), ["c-1", "c-2", "c-3"]);

    // 4. folded sections
    const folded = await page.$$eval("#work-view details.wb-section", els => els.map(e => [
      e.querySelector(".wb-section-title").textContent, e.open]));
    assert.deepEqual(folded, [["쉬는 트리", false], ["정리 대기 결정", false]]);

    if (process.env.CLAUNCH_WORKBOARD_SHOT) {
      await page.screenshot({ path: process.env.CLAUNCH_WORKBOARD_SHOT, fullPage: true });
    }

    // 5. the old addresses
    for (const old of ["#/timeline", "#/context"]) {
      await page.evaluate(() => { location.hash = "#/"; });
      await page.waitForFunction(() => document.getElementById("work-view").classList.contains("hidden"));
      await page.evaluate((h) => { location.hash = h; }, old);
      await page.waitForFunction(() => !document.getElementById("work-view").classList.contains("hidden"),
        null, { timeout: HARNESS_TIMEOUT });
      await page.waitForSelector("#work-view .wb-tree", { timeout: HARNESS_TIMEOUT });
    }
    assert.ok(boardReads >= 1, "the board was read");

    assert.deepEqual(errors, [], "no page errors");
    console.log("workboard_browser: ok");
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
