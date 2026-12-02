/* The plan pane's invariant and stance sections (claunch-sq0g4.2) in
   Chromium: plan-pane.js and style.css as shipped, on a blank page whose
   request answers like the daemon's user routes (POST /node/{id}/decide,
   POST /stance/{axis}). Real clicks and real layout:
     1. a plan with a waiting judgment item, an item under revision, an agreed
        and an excluded one and three stance axes draws both sections, the
        waiting ones in the undecided colour, the excluded one struck through;
     2. every ruling and level button is on screen and clickable;
     3. a revise with no note posts nothing; with a note it posts and the item
        reads 수정 요청 중;
     4. agree, then 제외로 바꾸기 takes the ruling back;
     5. a stance click posts the axis' rev and the row then reads 사용자 변경.
   Set PLANINV_SHOTS=<dir> to write two screenshots there (a plan with items
   waiting, and the same plan once every item is ruled on). */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const css = fs.readFileSync(path.join(root, "style.css"), "utf8");
const pane = fs.readFileSync(path.join(root, "plan-pane.js"), "utf8");
const shots = process.env.PLANINV_SHOTS || "";

const PAGE = `<!doctype html><html><head><meta charset="utf-8"><style>${css}</style></head>
<body style="margin:0;background:#0f1318;color:#e6edf3;font:14px sans-serif">
<div id="host" style="width:560px;padding:8px"></div>
<script>${pane}</script></body></html>`;

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 620, height: 1500 } });
    await page.setContent(PAGE);
    await page.evaluate(() => {
      const inv = (id, title, cls, extra) => Object.assign({ id, kind: "invariant", title, detail: "", class: cls, rev: 1, result: null }, extra);
      window.posts = [];
      window.plan = {
        session: "s1", revision: 3, title: "plan 패널 UI", goal: "", issue: "claunch-sq0g4.2", steps: [], closure: [],
        invariants: [
          inv("i1", "PR #1977의 API만 쓴다", "obvious", { state: "adopted", detail: "store·API는 고치지 않는다" }),
          inv("i2", "5초 폴이 입력 중인 의견을 지우지 않는다", "judgment", { state: "pending", detail: "s6356 선례" }),
          inv("i3", "구획 없는 plan은 이전과 똑같이 그린다", "judgment", { class_was: "obvious", state: "revision_requested",
            revision_requested: { note: "봉인된 회차도 포함해 주세요", at: "x" } }),
          inv("i4", "본문은 마크다운으로 그린다", "judgment", { state: "agree", result: { ruling: "agree", note: "", by: "user", at: "x" } }),
          inv("i5", "app.js를 고친다", "judgment", { state: "exclude", result: { ruling: "exclude", note: "", by: "user", at: "x" } }),
        ],
        stance: {
          risk: { level: "standard", why: "한 화면 안의 변경", by: "session", rev: 2, at: "x" },
          exploration: { level: "aggressive", why: "하네스가 없는 구간", by: "user", rev: 5, at: "x" },
          refactor: { level: "conservative", why: "diff를 작게", by: "session", rev: 1, at: "x" },
        },
        summary: { steps: 0, done: 0, current: null, closable: false, waiting: 0, blockers: [] },
      };
      // what the store's summary says: a pending judgment item or one under revision waits on the user
      const refresh = () => {
        const held = window.plan.invariants.filter((n) => n.state === "pending" || n.state === "revision_requested");
        window.plan.summary.waiting = held.length;
        window.plan.summary.closable = held.length === 0;
        window.plan.summary.blockers = held.map((n) => ({ id: n.id, kind: "invariant", title: n.title,
          why: n.state === "pending" ? "judgment needed" : "revision requested", who: "user" }));
      };
      const state = (n) => (n.result && n.result.ruling) || (n.revision_requested ? "revision_requested" : n.class === "judgment" ? "pending" : "adopted");
      window.request = async (raw, method = "GET", body) => {
        const url = new URL(raw, "http://t");
        if (method === "POST") window.posts.push({ path: url.pathname, body });
        if (url.pathname === "/api/plan") return { session: "s1", plan: window.plan };
        if (url.pathname === "/api/plan/rounds" || url.pathname === "/api/plan/joint") throw Object.assign(new Error("none"), { status: 404 });
        let m = url.pathname.match(/\/node\/([^/]+)\/decide$/);
        if (m) {
          const n = window.plan.invariants.find((x) => x.id === m[1]);
          if (body.ruling === "revise") { n.result = null; n.revision_requested = { note: body.note, at: "x" }; if (n.class !== "judgment") { n.class_was = n.class; n.class = "judgment"; n.rev += 1; } }
          else { delete n.revision_requested; n.result = { ruling: body.ruling, note: body.note, by: "user", at: "x" }; }
          n.state = state(n); refresh();
          return { node: n };
        }
        m = url.pathname.match(/\/stance\/([^/]+)$/);
        if (m) { const a = window.plan.stance[m[1]]; a.level = body.level; a.by = "user"; a.rev += 1; if (body.note) a.note = body.note; else delete a.note; return { node: a }; }
        throw new Error("unexpected " + raw);
      };
      window.plan.invariants.forEach((n) => { n.state = n.state || state(n); });
      refresh();
      window.PlanPane.mount(document.getElementById("host"), "s1", { request: window.request });
    });
    await page.waitForFunction(() => document.querySelectorAll(".plan-invariant").length === 5, null, { timeout: HARNESS_TIMEOUT });

    const row = (id) => page.locator(".plan-invariant", { has: page.locator(`.plan-id:text-is("${id}")`) });
    const chipOf = async (id) => (await row(id).locator(".plan-inv-state").textContent());
    assert.equal(await chipOf("i2"), "판단 대기");
    assert.equal(await page.locator("h4.plan-section", { hasText: "불변식" }).textContent(), "불변식 (내 판정 대기 2건)");
    assert.match(await page.locator(".plan-open").textContent(), /내 결정 대기 2건/, "the plan's own line counts the waiting invariants");
    // 1. colours and the struck-through excluded statement
    const colour = (sel) => page.locator(sel).first().evaluate((el) => getComputedStyle(el).color);
    assert.equal(await colour(".plan-inv-pending .plan-inv-state"), "rgb(227, 179, 65)", "a waiting item reads as undecided");
    assert.equal(await colour(".plan-inv-agree .plan-inv-state"), "rgb(126, 231, 135)");
    assert.match(await page.locator(".plan-inv-exclude .plan-inv-title").first().evaluate((el) => getComputedStyle(el).textDecorationLine), /line-through/);
    assert.equal(await page.locator(".plan-inv-converted").textContent(), "판단 필요 (자명에서 전환)");
    assert.equal(await page.locator(".plan-stance-user").textContent(), "사용자 변경");
    // 2. every control is on screen
    for (const sel of ["[data-plan-key='inv:i2:agree']", "[data-plan-key='inv:i1:revise']", "[data-plan-key='inv:i4:exclude']", "[data-plan-key='level:risk:aggressive']"]) {
      const box = await page.locator(sel).boundingBox();
      assert.ok(box && box.width > 20 && box.height > 10, `${sel} is drawn`);
    }
    if (shots) await page.screenshot({ path: path.join(shots, "plan-invariants-waiting.png"), fullPage: true });

    // 3. a revise needs a note
    await page.click("[data-plan-key='inv:i2:revise']");
    assert.equal(await page.evaluate(() => window.posts.length), 0);
    assert.match(await row("i2").textContent(), /수정 요청에는 의견이 필요합니다/);
    await page.fill("[data-plan-key='note:i2'] , textarea[data-plan-key='note:i2']", "폴이 아니라 입력 상태를 말해 주세요");
    await page.click("[data-plan-key='inv:i2:revise']");
    await page.waitForFunction(() => window.posts.length === 1, null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual(await page.evaluate(() => window.posts[0]),
      { path: "/api/plan/node/i2/decide", body: { session: "s1", note: "폴이 아니라 입력 상태를 말해 주세요", rev: 1, ruling: "revise" } });
    await page.waitForFunction(() => document.querySelector(".plan-inv-revision_requested"), null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await chipOf("i2"), "수정 요청 중");

    // 4. rule on everything that waits, then take one ruling back
    await page.click("[data-plan-key='inv:i2:agree']");
    await page.waitForFunction(() => document.querySelector(".plan-inv-pending") === null && document.querySelectorAll(".plan-inv-revision_requested").length === 1, null, { timeout: HARNESS_TIMEOUT });
    await page.click("[data-plan-key='inv:i3:agree']");
    await page.waitForFunction(() => document.querySelector(".plan-inv-revision_requested") === null, null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await chipOf("i3"), "동의함");
    await page.click("[data-plan-key='inv:i3:exclude']");
    await page.waitForFunction(() => document.querySelectorAll(".plan-inv-exclude").length === 2, null, { timeout: HARNESS_TIMEOUT });

    // 5. a stance click
    await page.click("[data-plan-key='level:risk:aggressive']");
    await page.waitForFunction(() => window.plan.stance.risk.by === "user", null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual((await page.evaluate(() => window.posts.slice(-1)[0])),
      { path: "/api/plan/stance/risk", body: { session: "s1", note: "", rev: 2, level: "aggressive" } });
    await page.waitForFunction(() => document.querySelectorAll(".plan-stance-user").length === 2, null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.locator("[data-plan-key='level:risk:aggressive']").getAttribute("aria-pressed"), "true");
    // 6. the memo box beside a stance axis (claunch-sq0g4.4): typed text goes
    //    with a level change, and a confirm click with nothing typed sends the stored note back
    await page.fill("textarea[data-plan-key='note:stance:refactor']", "diff를 작게 유지");
    await page.click("[data-plan-key='level:refactor:standard']");
    await page.waitForFunction(() => window.plan.stance.refactor.level === "standard", null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual((await page.evaluate(() => window.posts.slice(-1)[0])),
      { path: "/api/plan/stance/refactor", body: { session: "s1", note: "diff를 작게 유지", rev: 1, level: "standard" } });
    await page.waitForFunction(() => /내 메모: diff를 작게 유지/.test(document.querySelector(".plan-stance-refactor").textContent), null, { timeout: HARNESS_TIMEOUT });
    await page.click("[data-plan-key='level:refactor:standard']");
    await page.waitForFunction(() => window.posts.length && window.posts.slice(-1)[0].path === "/api/plan/stance/refactor" && window.posts.slice(-1)[0].body.rev === 2, null, { timeout: HARNESS_TIMEOUT });
    assert.equal((await page.evaluate(() => window.posts.slice(-1)[0])).body.note, "diff를 작게 유지");
    await page.fill("textarea[data-plan-key='note:stance:risk']", "입력 중인 메모");
    if (shots) await page.screenshot({ path: path.join(shots, "plan-invariants-decided.png"), fullPage: true });
    console.log("ok");
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exit(1); });
