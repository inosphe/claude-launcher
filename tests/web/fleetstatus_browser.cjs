/* The Fleet status tab (fleet-page.js, claunch-n5fvj), in a real browser
   against a fixture daemon answering /api/fleet/launches and
   /api/fleet/launches/<id>/status the way daemon/fleet_status does for a
   milestone fleet like R2 (sz-371.1 waiting on a gds6 decision):
     1. the launch record list draws and the first record's status opens:
        the scope table marks sz-371.1 결정 대기 with its worker and branch,
        the banner names it with a link that opens its decision (the design
        run's delivery screen, claunch-qssy1.3) and a 「행으로」 button that
        scrolls to its row, the per-worker assignments show;
     2. the planner panel shows the design run, stage and question count,
        emphasises the decision and links the delivery screen at the public
        (relay) address -- set FLEETSTATUS_NO_DECISION=1 to turn the
        fixture's decision off and watch this step go red;
     3. a second record whose planner is unreachable shows 닿지 않음 in the
        panel while the scope table, sessions and actions still draw; a
        planner with no public address says 공개 주소 미설정 and gives no link,
        in the panel and in the banner;
     4. an action asks for a confirmation: a cancelled one posts nothing, an
        accepted one posts to the action route; an action whose task is
        closed is a disabled button with its reason;
     5. the page sends nothing anywhere but the fixture daemon (no request
        reaches the planner or the relay), and no write at all except the
        accepted action. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const PUBLIC = "https://relay.example/t/gds6";
const LINK = `${PUBLIC}/w/shelter-zero/plane/#/frames/sz-371.1?tab=delivery`;
const DECISION = !process.env.FLEETSTATUS_NO_DECISION;
const HOLD_REASON = "partial result d5eecec3: person-owned registrations left (AllComponents.h 3 components). Asking user who makes them";

const LAUNCHES = [
  { id: "fl-r2", at: "2026-11-15T06:00:00Z", preset: "milestone", inputs: { spec: "sz-371" },
    mesh: "spec-r2", sessions: ["s7333", "s7333-a"], ok: true },
  { id: "fl-down", at: "2026-11-14T06:00:00Z", preset: "milestone", inputs: { spec: "sz-370" },
    mesh: "spec-r1", sessions: ["s7000"], ok: true },
];
const ROWS = [
  { id: "sz-371.1", title: "가방 슬롯", state: DECISION ? "decision" : "active", worker: "s7333-a",
    branch: "w1/sz-371.1", base_sha: "a304b14a87b2cb82234aabd28feca88200b5786d", design: "",
    held: false, reconcile: false, failures: { counted: 0 }, threads: [] },
  { id: "sz-371.2", title: "체력 바", state: "candidate", worker: "s7333-b", branch: "w2/sz-371.2", base_sha: "",
    design: "run.b2", held: true, hold_reason: HOLD_REASON, hold_by: "s7333", reconcile: false,
    failures: { counted: 0 },
    threads: [{ id: "th-613e9f", title: "sz-371.2 부분 결과 — 등록 두 곳을 누가 하나", session: "s7333", updated_at: "t" }] },
];
const milestone = (spec) => ({ spec, error: "", epic: "sz-371", integration_branch: "milestone/sz-371",
  base_branch: "main", rows: ROWS, state: { next: "sz-371.2", assignments: { "s7333-a": ["sz-371.1"] } } });
const SESSIONS = [
  { session: "s7333", status: "idle", root: true, known: true, runs: [{ current: ["깨어날 사건 대기"] }] },
  { session: "s7333-a", status: "busy", root: false, known: true, runs: [{ current: ["gds6 설계 시작·대기"] }] },
];
const ACTIONS = [
  { id: "wake", label: "스케줄러 깨우기", help: "woke 보고", available: true, why: "", node: "woke@87" },
  { id: "stop", label: "스케줄러 정지", help: "wake.stop 선택", available: false,
    why: "열린 선택 wake.stop 이 없다", node: "" },
];
const STATUS = {
  "fl-r2": {
    launch: { id: "fl-r2", at: LAUNCHES[0].at, preset: "milestone", mesh: "spec-r2", workspace: "shelter-zero" },
    preset_found: true, at: "2026-11-15T07:58:00Z", milestone: milestone("sz-371"),
    planner: { kind: "gds6", reachable: true, error: "", public: true, workspace: "shelter-zero",
      runs: [{ scope: "sz-371.1", frame: "sz-371.1", run: "run.70914f0d8e64", stage: "design",
        phase: DECISION ? "reviewing" : "designing", status: "proposing", questions: DECISION ? 5 : 0,
        decision: DECISION, error: "", link: LINK }] },
    sessions: SESSIONS, actions: ACTIONS,
  },
  "fl-down": {
    launch: { id: "fl-down", at: LAUNCHES[1].at, preset: "milestone", mesh: "spec-r1", workspace: "shelter-zero" },
    preset_found: true, at: "2026-11-15T07:58:00Z", milestone: milestone("sz-370"),
    planner: { kind: "gds6", reachable: false, error: "Connection refused", public: false, runs: [] },
    sessions: SESSIONS, actions: ACTIONS,
  },
};
// fl-nopub: reachable, decision, but no public address configured.
STATUS["fl-nopub"] = JSON.parse(JSON.stringify(STATUS["fl-r2"]));
STATUS["fl-nopub"].launch.id = "fl-nopub";
STATUS["fl-nopub"].planner.public = false;
STATUS["fl-nopub"].planner.runs[0].link = "";
LAUNCHES.push({ ...LAUNCHES[0], id: "fl-nopub", at: "2026-11-13T06:00:00Z" });

const posts = [];
const json = (res, body, status = 200) => {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(body));
};
const PAGE = `<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/style.css"></head><body>
<div id="fleet-view"></div>
<script>window.api = (p, o) => fetch(p, o); window.__answer = false;
window.__asked = []; window.confirm = (q) => { window.__asked.push(q); return window.__answer; };
window.__opened = []; window.claunchOpenThread = (s, t) => { window.__opened.push([s, t]); };</script>
<script src="/static/fleet-page.js"></script>
<script>FleetPage.open("status");</script></body></html>`;

const server = http.createServer((req, res) => {
  const p = new URL(req.url, "http://fixture").pathname;
  let data = "";
  req.on("data", (c) => { data += c; });
  req.on("end", () => {
    if (req.method !== "GET") posts.push({ method: req.method, p, body: data ? JSON.parse(data) : undefined });
    if (p === "/") { res.setHeader("Content-Type", "text/html"); return res.end(PAGE); }
    if (p === "/api/fleet/presets") return json(res, { presets: [], default: "", max_count: 12 });
    if (p === "/api/fleet/launches") return json(res, { launches: LAUNCHES });
    let m = p.match(/^\/api\/fleet\/launches\/([a-z0-9-]+)\/status$/);
    if (m && STATUS[m[1]]) return json(res, STATUS[m[1]]);
    m = p.match(/^\/api\/fleet\/launches\/([a-z0-9-]+)\/actions\/(\w+)$/);
    if (m && req.method === "POST") return json(res, { ok: true, status: { status: "running" } });
    if (p.startsWith("/static/")) {
      try {
        const rel = p.replace(/^\/static\//, "");
        res.setHeader("Content-Type", rel.endsWith(".css") ? "text/css" : "application/javascript");
        return res.end(fs.readFileSync(path.join(root, rel)));
      } catch { res.statusCode = 404; return res.end(); }
    }
    return json(res, { error: `unexpected ${req.method} ${p}` }, 404);
  });
});

(async () => {
  await safeListen(server);
  const origin = `http://127.0.0.1:${server.address().port}`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
    const errors = [], foreign = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("request", (r) => { if (!r.url().startsWith(origin)) foreign.push(`${r.method()} ${r.url()}`); });
    await page.goto(origin + "/");
    const view = page.locator("#fleet-view");
    const labelled = (l) => view.locator(`[aria-label="${l}"]`);

    // 1. the records and the first one's scope table
    await labelled("실행 기록 fl-r2").waitFor({ timeout: HARNESS_TIMEOUT });
    await labelled("범위 sz-371.1").waitFor({ timeout: HARNESS_TIMEOUT });
    const scope = labelled("범위 sz-371.1");
    assert.equal(await scope.getAttribute("data-state"), "decision", "sz-371.1 is a decision wait");
    const scopeText = await scope.innerText();
    assert.match(scopeText, /결정 대기/);
    assert.match(scopeText, /s7333-a/);
    assert.match(scopeText, /w1\/sz-371\.1/);
    assert.match(scopeText, /a304b14a87b2/);
    assert.equal(await labelled("범위 sz-371.2").getAttribute("data-state"), "candidate");
    // a held scope: the hold reason as written and the scheduler's thread on it
    const note = labelled("범위 sz-371.2 보류와 스레드");
    assert.ok((await note.locator(".fl-hold-reason").innerText()).includes(`보류 사유: ${HOLD_REASON}`), "the hold reason as written");
    const thread = note.locator("a.fl-thread-link");
    assert.equal(await thread.getAttribute("data-thread"), "th-613e9f");
    assert.equal(await thread.getAttribute("href"), "#/s/s7333");
    await thread.click();
    assert.deepEqual(await page.evaluate(() => window.__opened), [["s7333", "th-613e9f"]]);
    assert.equal(await labelled("범위 sz-371.1 보류와 스레드").count(), 0, "nothing to note on an unheld scope with no thread");
    assert.match(await view.locator(".fl-st-alert").innerText(), /결정 대기 1건 — sz-371\.1/);
    // claunch-qssy1.3: the banner opens the decision and reaches the row
    const open = labelled("범위 sz-371.1 결정 열기");
    assert.equal(await open.getAttribute("href"), LINK, "the banner reuses the design run's link");
    assert.equal(await open.getAttribute("target"), "_blank");
    await labelled("범위 sz-371.1 행으로").click();
    await page.waitForFunction(() => {
      const tr = document.querySelector('#fleet-view tr[data-scope="sz-371.1"]');
      if (!tr) return false;
      const r = tr.getBoundingClientRect();
      return r.top >= 0 && r.bottom <= window.innerHeight;
    }, null, { timeout: HARNESS_TIMEOUT });
    assert.match(await labelled("범위 현황").innerText(), /배정: s7333-a → sz-371\.1/);
    assert.match(await labelled("세션 s7333-a").innerText(), /gds6 설계 시작·대기/);

    // 2. the planner panel: run, stage, questions, the decision and its relay link
    const panel = labelled("계획 도구 패널");
    assert.equal(await panel.getAttribute("data-reachable"), "true");
    const prun = labelled("설계 sz-371.1");
    assert.equal(await prun.getAttribute("data-decision"), "true", "the design run waits on a decision");
    assert.match(await prun.innerText(), /run\.70914f0d8e64 · design 단계 · reviewing · 질문 5개/);
    const link = prun.locator("a.fl-decision-link");
    assert.equal(await link.getAttribute("href"), LINK);
    assert.equal(await link.getAttribute("target"), "_blank");
    assert.match(await link.getAttribute("rel"), /noopener/);
    assert.equal(await panel.locator(".fl-public-unset").count(), 0);
    assert.doesNotMatch(await panel.innerHTML(), /127\.0\.0\.1:8888|token/i);

    // 4. actions: a cancelled confirm posts nothing; an accepted one posts
    const stop = labelled("동작 stop");
    assert.equal(await stop.isDisabled(), true, "a closed choice is a disabled button");
    assert.match(await labelled("동작").innerText(), /열린 선택 wake\.stop 이 없다/);
    await labelled("동작 wake").click();
    await page.waitForFunction(() => window.__asked.length === 1, null, { timeout: HARNESS_TIMEOUT });
    assert.match((await page.evaluate(() => window.__asked))[0], /스케줄러 깨우기/);
    assert.deepEqual(posts, [], "a cancelled confirmation posts nothing");
    await page.evaluate(() => { window.__answer = true; });
    await labelled("동작 wake").click();
    await page.waitForFunction(() => /스케줄러 깨우기: 반영됨/.test(document.querySelector("#fleet-view").innerText), null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual(posts.map((x) => `${x.method} ${x.p}`), ["POST /api/fleet/launches/fl-r2/actions/wake"]);

    // 3. an unreachable planner: 닿지 않음, the rest still draws
    await labelled("실행 기록 fl-down").click();
    await page.waitForFunction(() => document.querySelector('#fleet-view [aria-label="계획 도구 패널"]')?.dataset.reachable === "false", null, { timeout: HARNESS_TIMEOUT });
    assert.match(await labelled("계획 도구 패널").innerText(), /닿지 않음 — Connection refused/);
    assert.match(await view.innerText(), /sz-370/);
    assert.equal(await labelled("범위 sz-371.1").count(), 1, "the scope table still draws");
    assert.equal(await labelled("세션 s7333").count(), 1, "the sessions still draw");
    assert.equal(await labelled("동작 wake").count(), 1, "the actions still draw");

    // 3b. no public address: the decision shows, no link
    await labelled("실행 기록 fl-nopub").click();
    await page.waitForFunction(() => document.querySelector("#fleet-view .fl-public-unset"), null, { timeout: HARNESS_TIMEOUT });
    const nopub = labelled("설계 sz-371.1");
    assert.equal(await nopub.locator("a").count(), 0, "no link without a public address");
    assert.match(await nopub.innerText(), /결정 대기.*공개 주소 미설정/s);
    const nopubWait = labelled("결정 대기 sz-371.1");
    assert.equal(await nopubWait.locator("a").count(), 0, "no banner link without a public address");
    assert.match(await nopubWait.innerText(), /공개 주소 미설정/);

    // 5. nothing left the fixture; the only write was the accepted action
    assert.deepEqual(foreign, [], "no request outside the daemon");
    assert.equal(posts.length, 1);
    assert.deepEqual(errors, [], "no page errors");
    console.log("fleetstatus ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
