/* The milestone's progress bar, its blocker line and 「누를 것」 on the Fleet
   status (fleet-page.js progressBlock / pressBlock, claunch-t9sda), in a
   real browser against a fixture daemon answering the status route the way
   daemon/fleet_status does with ``progress``, in the dark and the light
   theme (theme.js):
     1. four cells in order 설계·구현·착지·확인, each with its count and the
        unit it counts (claunch-qy01e) and its title tooltip, a bar
        filled to that share and a link to its source (gds6's readiness under
        the public address in a new tab, the board's epic, the check card);
     2. the blocker line names the turn and links to where it is decided;
     3. 「누를 것 N건」 sits above the head and lists the play check awaiting a
        person and the page's waiting spawn / kill / gate records of this
        launch's sessions only; an item goes to its card (the check card on
        this screen is scrolled to and marked; a gate item calls gateGoTo)
        and nothing is posted;
     4. gds6 not answering empties only its two cells, which say
        「gds6 응답 없음」; a refused token says 「gds6 인증 거절」; the board's
        two cells keep their counts;
     5. nothing held: 「막힌 것 없음」 and 「누를 것 없음」;
     6. in both themes the cell counts and the turn chip are readable on
        their cell (contrast >= 3), and the light page is light.
   Set FLEETPROGRESS_ALL_SESSIONS=1 to stub a gate of a foreign session
   under this launch's name and watch step 3 go red. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const PUBLIC = "https://gds6.example";
const READY = `${PUBLIC}/w/w/plane/#/frames/saved?items=rules&milestone=M1`;
const H1 = "1".repeat(40), M1 = "a".repeat(40);

const cell = (key, label, done, total, over = {}) => ({ key, label, done, total, state: "ok", note: "",
  link: "", sub: "", ...over });
const OK_CELLS = [
  cell("design", "설계", 7, 10, { link: READY, sub: "남음 3 · 제외 1" }),
  cell("implementation", "구현", 1, 3, { link: READY, sub: "규칙 구현 3/8 · master 밖 1",
    unit: "전달 실행", title: "구현: gds6 frame마다 생기는 전달 실행 가운데 끝난 것 / 전체 전달 실행" }),
  cell("landing", "착지", 1, 6, { link: "#/beads/E", unit: "보드 범위", title: "착지: 보드의 범위 이슈",
    sub: "gds6 범위 1/4 · 직접 작업 0/1 · 그 밖 0/1 · 진행 2 · 다른 milestone으로 이동 1(제외) · 에픽 E" }),
  cell("confirm", "확인", 0, 2, { link: "#fl-hstep-chk", note: "확인 대기" }),
];
const down = (why, error) => [
  cell("design", "설계", null, null, { state: "down", note: why, sub: error }),
  cell("implementation", "구현", null, null, { state: "down", note: why, sub: error }),
  OK_CELLS[2], OK_CELLS[3],
];
const BLOCKER = { code: "decision_wait", turn: "human", stage: "implementation",
  message: "전달 실행이 사람의 답을 기다린다", link: `${PUBLIC}/w/w/plane/#/frames/f1?tab=delivery`, who: "" };
const progress = (cells, blocker = BLOCKER, gds6 = { state: "ok", error: "", computed_at: "t", cached: false }) =>
  ({ milestone: "M1", gds6, cells, blocker });

const STEP = { kind: "milestone-check", id: "milestone-check:chk", launch: "fl-m1", spec: "shelter-M1",
  epic: "E", milestone: "M1", check: "chk", title: "한 판 확인", check_status: "open", items: ["첫 판"],
  integration_branch: "milestone/shelter-M1", base_branch: "master", requested_head: H1, integration_head: H1,
  master_head: M1, heads_error: "", landing_mode: "local", effect: "로컬 master 에 --no-ff 병합",
  build: { state: "passed", line: `passed @ ${H1}` }, scopes: { closed: ["s1"], split: [], open: [], total: 1 },
  approval: null, approvals: 0, stale: false, result: { landed: "", failed: "" }, problems: [],
  state: "awaiting", error: "" };
const MILESTONE = { spec: "shelter-M1", error: "", epic: "E", integration_branch: "milestone/shelter-M1",
  base_branch: "master", rows: [{ id: "s1", title: "첫 범위", state: "merged", worker: "w1", branch: "w1/s1",
    base_sha: "", design: "", held: false, reconcile: false, failures: { counted: 0 }, threads: [] }],
  state: { next: "confirm", assignments: {} } };
const LAUNCHES = [{ id: "fl-m1", at: "2026-11-18T06:00:00Z", preset: "milestone",
  inputs: { spec: "shelter-M1" }, mesh: "spec-m1", sessions: ["sched", "w1"], ok: true }];

let current = { progress: progress(OK_CELLS), steps: [STEP] };
const status = () => ({
  launch: { id: "fl-m1", at: LAUNCHES[0].at, preset: "milestone", mesh: "spec-m1", workspace: "w",
    sessions: ["sched", "w1"] },
  preset_found: true, at: "2026-11-18T06:10:00Z", milestone: MILESTONE, planner: null,
  sessions: [{ session: "sched", status: "idle", root: true, known: true, runs: [] }],
  actions: [], human_steps: current.steps, progress: current.progress,
});
const FOREIGN = process.env.FLEETPROGRESS_ALL_SESSIONS ? "w1" : "elsewhere";
const GATES = {
  spawn: [{ id: "sp1", session: "sched", target: "w2" }],
  kill: [{ id: "k1", session: "boss", target: "w1" }, { id: "k2", session: "boss", target: "nobody" }],
  ask: [{ id: "a1", session: "w1", kind: "loop_limit", label: "리뷰 루프" },
    { id: "a2", session: FOREIGN === "w1" ? "w1" : "elsewhere", kind: "ask", label: "남의 것" }],
};

const json = (res, body, code = 200) => {
  res.statusCode = code;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(body));
};
const PAGE = `<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/style.css"><script src="/static/theme.js"></script></head><body>
<div id="fleet-view"></div>
<script>window.api = (p, o) => fetch(p, o); window.__gates = ${JSON.stringify(GATES)};
window.FleetGates = () => window.__gates; window.__goto = [];
window.gateGoTo = (type, id) => window.__goto.push([type, id]);</script>
<script src="/static/fleet-page.js"></script>
<script>FleetPage.open("status");</script></body></html>`;

const posts = [];
const server = http.createServer((req, res) => {
  const p = new URL(req.url, "http://fixture").pathname;
  if (req.method !== "GET") posts.push(p);
  if (p === "/") { res.setHeader("Content-Type", "text/html"); return res.end(PAGE); }
  if (p === "/api/fleet/presets") return json(res, { presets: [], default: "", max_count: 12 });
  if (p === "/api/fleet/launches") return json(res, { launches: LAUNCHES });
  if (p === "/api/fleet/launches/fl-m1/status") return json(res, status());
  if (p.startsWith("/static/")) {
    try {
      const rel = p.replace(/^\/static\//, "");
      res.setHeader("Content-Type", rel.endsWith(".css") ? "text/css" : "application/javascript");
      return res.end(fs.readFileSync(path.join(root, rel)));
    } catch { res.statusCode = 404; return res.end(); }
  }
  return json(res, { error: `unexpected ${req.method} ${p}` }, 404);
});

/* WCAG contrast of an element's text on the nearest opaque background. */
const contrastOf = (page, selector) => page.evaluate((sel) => {
  const el = document.querySelector(sel);
  const rgb = (s) => {  // rgb(a) in 0..255, or color-mix's color(srgb r g b / a) in 0..1
    const m = s.replace(/^color\(srgb/, "").match(/[\d.]+/g).map(Number);
    const k = s.startsWith("color(") ? 255 : 1;
    return { c: m.slice(0, 3).map((v) => v * k), a: m.length > 3 ? m[3] : 1 };
  };
  const lum = ([r, g, b]) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  let bg = null;
  for (let n = el; n && !bg; n = n.parentElement) {
    const b = rgb(getComputedStyle(n).backgroundColor);
    if (b.a >= 0.99) bg = b.c;
  }
  bg = bg || [255, 255, 255];
  const fg = rgb(getComputedStyle(el).color).c;
  const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
  return { ratio: (a + 0.05) / (b + 0.05), bgLum: lum(bg), fg: getComputedStyle(el).color, bg: String(bg) };
}, selector);

(async () => {
  await safeListen(server);
  const origin = `http://127.0.0.1:${server.address().port}`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    for (const theme of ["dark", "light"]) {
      current = { progress: progress(OK_CELLS), steps: [STEP] };
      const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
      await ctx.addInitScript((t) => { try { localStorage.setItem("claunch.theme", t); } catch {} }, theme);
      const page = await ctx.newPage();
      const errors = [];
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.goto(origin + "/");
      const view = page.locator("#fleet-view");
      const bar = view.locator('[aria-label="마일스톤 진행률"]');
      await bar.waitFor({ timeout: HARNESS_TIMEOUT });
      assert.equal(await page.evaluate(() => document.documentElement.dataset.theme || "dark"), theme,
        `${theme}: the page is in the ${theme} theme`);
      const redraw = async (next, wait) => {
        current = next;
        await view.locator(".fl-refresh").click();
        await page.waitForFunction(wait.fn, wait.arg, { timeout: HARNESS_TIMEOUT });
      };

      // 1. the four cells
      const cells = await bar.locator(".fl-pg-cell").evaluateAll((els) => els.map((c) => ({
        key: c.dataset.key, state: c.dataset.state, label: c.querySelector("strong").textContent,
        count: c.querySelector(".fl-pg-count").textContent,
        href: c.querySelector("a.fl-pg-count")?.getAttribute("href") || "",
        target: c.querySelector("a.fl-pg-count")?.target || "",
        width: c.querySelector(".fl-pg-fill").style.width,
        now: c.querySelector('[role="progressbar"]').getAttribute("aria-valuenow"),
        sub: c.querySelector(".fl-pg-sub")?.textContent || "", title: c.title })));
      assert.deepEqual(cells.map((c) => c.label), ["설계", "구현", "착지", "확인"]);
      // claunch-qy01e: the unit follows the count; a cell without one keeps the bare count.
      assert.deepEqual(cells.map((c) => c.count), ["7/10", "1/3 전달 실행", "1/6 보드 범위", "0/2"]);
      assert.deepEqual(cells.map((c) => c.title), ["", OK_CELLS[1].title, OK_CELLS[2].title, ""],
        "the title is the cell's own tooltip; none without one");
      assert.match(cells[2].sub, /^gds6 범위 1\/4 · 직접 작업 0\/1 · 그 밖 0\/1 · 진행 2 · 다른 milestone으로 이동 1\(제외\)/);
      assert.deepEqual(cells.map((c) => c.width), ["70%", "33%", "17%", "0%"]);
      assert.equal(cells[0].now, "70");
      assert.deepEqual(cells.map((c) => c.href), [READY, READY, "#/beads/E", "#fl-hstep-chk"]);
      assert.equal(cells[0].target, "_blank", "gds6 opens in a new tab");
      assert.equal(cells[2].target, "", "the board stays in this page");
      assert.match(cells[1].sub, /규칙 구현 3\/8 · master 밖 1/);
      assert.match(cells[3].sub, /확인 대기/);

      // 2. the blocker line
      const why = view.locator('[aria-label="막힌 이유"]');
      assert.equal(await why.getAttribute("data-code"), "decision_wait");
      assert.match(await why.innerText(), /사람 차례\s+전달 실행이 사람의 답을 기다린다/);
      assert.equal(await why.locator("a").getAttribute("href"), BLOCKER.link);
      assert.equal(await why.evaluate((e) => e.classList.contains("fl-turn-human")), true);

      // 3. 누를 것
      const press = view.locator('[aria-label="누를 것"]');
      const order = await view.evaluate((v) => {
        const kids = Array.from(v.querySelectorAll(".fl-press, .fl-refresh, .fl-progress"));
        return kids.map((k) => k.className.split(" ").find((c) => ["fl-press", "fl-refresh", "fl-progress"].includes(c)));
      });
      assert.deepEqual(order, ["fl-press", "fl-refresh", "fl-progress"], "누를 것 is at the top of the window");
      assert.equal(await press.locator("h3").innerText(), "누를 것 4건");
      const items = await press.locator(".fl-press-item").evaluateAll((els) =>
        els.map((li) => `${li.dataset.kind}:${li.dataset.id}`));
      assert.deepEqual(items, ["check:chk", "spawn:sp1", "kill:k1", "ask:a1"],
        "this launch's sessions only: a kill aimed at another session and another session's gate are left out");
      assert.match(await press.locator('[data-id="a1"]').innerText(), /런 게이트 — 연장: 리뷰 루프/);
      await press.locator('[data-id="chk"] .fl-press-go').click();
      await page.waitForFunction(() => document.getElementById("fl-hstep-chk")?.classList.contains("fl-flash"),
        null, { timeout: HARNESS_TIMEOUT });
      await press.locator('[data-id="a1"] .fl-press-go').click();
      await press.locator('[data-id="k1"] .fl-press-go').click();
      assert.deepEqual(await page.evaluate(() => window.__goto), [["ask", "a1"], ["kill", "k1"]]);
      // the confirm cell's link goes to the same card
      await page.evaluate(() => document.getElementById("fl-hstep-chk").classList.remove("fl-flash"));
      await bar.locator('[data-key="confirm"] a').click();
      assert.equal(await page.evaluate(() => document.getElementById("fl-hstep-chk").classList.contains("fl-flash")), true);
      assert.equal(await page.evaluate(() => location.hash), "", "the card link does not navigate");

      // 6. readable in this theme
      for (const sel of ['#fleet-view [data-key="design"] .fl-pg-count', '#fleet-view [data-key="landing"] .fl-pg-count',
        "#fleet-view .fl-turn-chip", "#fleet-view .fl-press-go"]) {
        const c = await contrastOf(page, sel);
        assert.ok(c.ratio >= 3, `${theme}: ${sel} contrast ${c.ratio.toFixed(2)} < 3 (${c.fg} on ${c.bg})`);
        if (theme === "light") assert.ok(c.bgLum > 0.5, `${theme}: ${sel} sits on a light surface (${c.bgLum.toFixed(2)})`);
        else assert.ok(c.bgLum < 0.2, `${theme}: ${sel} sits on a dark surface (${c.bgLum.toFixed(2)})`);
      }

      // 4. gds6 down: no answer, then a refused token
      const cellText = (key) => ({ fn: ([k, re]) => new RegExp(re).test(
        document.querySelector(`#fleet-view [data-key="${k}"]`)?.innerText || ""), arg: [key, ""] });
      const wantCell = (key, re) => { const w = cellText(key); w.arg = [key, re.source]; return w; };
      await redraw({ progress: progress(down("gds6 응답 없음", "connection refused"), BLOCKER,
        { state: "unreachable", error: "connection refused", computed_at: "", cached: false }), steps: [STEP] },
        wantCell("design", /gds6 응답 없음/));
      for (const key of ["design", "implementation"]) {
        const c = bar.locator(`[data-key="${key}"]`);
        assert.equal(await c.getAttribute("data-state"), "down");
        assert.match(await c.innerText(), /gds6 응답 없음[\s\S]*connection refused/);
        assert.equal(await c.locator(".fl-pg-fill").evaluate((f) => f.style.width), "0%");
        assert.equal(await c.locator("a").count(), 0, "a cell gds6 did not answer has no link");
      }
      assert.equal(await bar.locator('[data-key="landing"] .fl-pg-count').innerText(), "1/6 보드 범위", "the board's cells stay");
      const downC = await contrastOf(page, '#fleet-view [data-key="design"] .fl-pg-count');
      assert.ok(downC.ratio >= 3, `${theme}: the down note contrast ${downC.ratio.toFixed(2)} < 3`);
      await redraw({ progress: progress(down("gds6 인증 거절", "HTTP 401"), BLOCKER,
        { state: "auth", error: "HTTP 401", computed_at: "", cached: false }), steps: [STEP] },
        wantCell("implementation", /gds6 인증 거절/));
      assert.doesNotMatch(await bar.innerText(), /응답 없음/, "a 401 is not drawn as no answer");

      // 5. nothing held
      await page.evaluate(() => { window.__gates = {}; });
      await redraw({ progress: progress(OK_CELLS.map((c) => c.key === "confirm"
        ? { ...c, done: 2, note: "병합됨" } : c), null), steps: [] },
        { fn: () => /막힌 것 없음/.test(document.querySelector('#fleet-view [aria-label="막힌 이유"]')?.innerText || ""), arg: null });
      assert.equal(await press.locator("h3").innerText(), "누를 것 없음");
      assert.equal(await press.getAttribute("data-count"), "0");

      assert.deepEqual(posts, [], "the progress and 누를 것 post nothing");
      assert.deepEqual(errors, [], `${theme}: no page errors`);
      await ctx.close();
      console.log(`fleetprogress ${theme} ok`);
    }
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
