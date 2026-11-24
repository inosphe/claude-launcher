/* The 「한 판 확인」 card of the Fleet status (fleet-page.js, claunch-f92qg),
   in a real browser against a fixture daemon answering the status route the
   way daemon/fleet_status does, with ``human_steps``:
     1. the card draws the request record: integration branch and HEAD,
        master HEAD, closed scopes, the build not run, the landing mode and
        its effect, the check items; the approve button names its effect and
        a build-not-run warning stands beside it;
     2. approving asks twice when the build was not run (the second ask names
        the missing build); a cancelled first ask posts nothing; the press
        sends the HEADs the card shows;
     3. a 409 for moved HEADs shows the new HEADs and 「다시 확인해 주세요」;
        after a redraw at the new HEADs, the press approves and the card says
        「승인됨 · 병합 대기」;
     4. 「문제 있음」 with no text posts nothing; with text it posts the text;
     5. the result states: a request made at an older integration HEAD (no
        approve button, the build line marked as the old HEAD's), 병합됨
        <sha>, LAND FAILED <why> and 승인 기록 없음, none drawn as a success
        it is not (no approve button after landing, the failed merge is an
        error line).
   Set FLEETHUMANSTEP_NO_SECOND_ASK=1 to make the fixture's build passed and
   watch step 2 go red (the second ask is then absent). */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const H1 = "1".repeat(40), M1 = "a".repeat(40), M2 = "b".repeat(40), LANDED = "c".repeat(40);
const BUILD = process.env.FLEETHUMANSTEP_NO_SECOND_ASK
  ? { state: "passed", line: `passed @ ${H1}` }
  : { state: "not-run", line: "build not run (the epic records no build_command)" };

const step = (over = {}) => ({
  kind: "milestone-check", id: "milestone-check:chk", launch: "fl-m1", spec: "shelter-M1",
  epic: "E1", milestone: "M1", check: "chk", title: "한 판 확인", check_status: "open",
  items: ["첫 판을 끝까지 한다", "저장·불러오기"],
  integration_branch: "milestone/shelter-M1", base_branch: "master",
  requested_head: H1, integration_head: H1, master_head: M1, heads_error: "",
  landing_mode: "local", effect: "로컬 master 에 --no-ff 병합(push 하지 않는다)",
  build: BUILD, scopes: { closed: ["s1", "s2"], split: [], open: [], total: 2 },
  approval: null, approvals: 0, stale: false, result: { landed: "", failed: "" },
  problems: [], state: "awaiting", error: "", ...over,
});
const APPROVAL = { id: `ca-${H1.slice(0, 12)}-${M2.slice(0, 12)}`, integration_head: H1, master_head: M2,
  by: "user (dashboard login)", build: BUILD.line, mode: "local" };

let current = step();
let approveAnswers = [];
const posts = [];
const LAUNCHES = [{ id: "fl-m1", at: "2026-11-18T06:00:00Z", preset: "milestone",
  inputs: { spec: "shelter-M1" }, mesh: "spec-m1", sessions: ["sched"], ok: true }];
const status = () => ({
  launch: { id: "fl-m1", at: LAUNCHES[0].at, preset: "milestone", mesh: "spec-m1", workspace: "w" },
  preset_found: true, at: "2026-11-18T06:10:00Z", milestone: null, planner: null,
  sessions: [], actions: [], human_steps: [current],
});
const json = (res, body, code = 200) => {
  res.statusCode = code;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(body));
};
const PAGE = `<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/style.css"></head><body>
<div id="fleet-view"></div>
<script>window.api = (p, o) => fetch(p, o); window.__answers = [];
window.__asked = []; window.confirm = (q) => { window.__asked.push(q); return window.__answers.length ? window.__answers.shift() : false; };</script>
<script src="/static/fleet-page.js"></script>
<script>FleetPage.open("status");</script></body></html>`;

const server = http.createServer((req, res) => {
  const p = new URL(req.url, "http://fixture").pathname;
  let data = "";
  req.on("data", (c) => { data += c; });
  req.on("end", () => {
    if (req.method !== "GET") posts.push({ p, body: data ? JSON.parse(data) : undefined });
    if (p === "/") { res.setHeader("Content-Type", "text/html"); return res.end(PAGE); }
    if (p === "/api/fleet/presets") return json(res, { presets: [], default: "", max_count: 12 });
    if (p === "/api/fleet/launches") return json(res, { launches: LAUNCHES });
    if (p === "/api/fleet/launches/fl-m1/status") return json(res, status());
    if (p === "/api/fleet/launches/fl-m1/human-steps/chk/approve") {
      const a = approveAnswers.shift();
      return a ? a(res) : json(res, { error: "unexpected approve" }, 500);
    }
    if (p === "/api/fleet/launches/fl-m1/human-steps/chk/problem")
      return json(res, { ok: true, scope: "E1.9", check: "chk" });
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
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(origin + "/");
    const view = page.locator("#fleet-view");
    const card = view.locator('[aria-label="사람 단계 chk"]');
    const text = () => card.innerText();
    const waitText = (re) => page.waitForFunction((src) => new RegExp(src).test(
      document.querySelector('#fleet-view [aria-label="사람 단계 chk"]')?.innerText || ""), re.source, { timeout: HARNESS_TIMEOUT });

    // 1. the record
    await card.waitFor({ timeout: HARNESS_TIMEOUT });
    const t1 = await text();
    assert.match(t1, /확인 대기/);
    assert.match(t1, /milestone\/shelter-M1 @ 111111111111/);
    assert.match(t1, /master @ aaaaaaaaaaaa/);
    assert.match(t1, /닫힘 2\/2/);
    assert.match(t1, /local — 로컬 master 에 --no-ff 병합/);
    assert.match(t1, /첫 판을 끝까지 한다/);
    const approve = card.locator('[aria-label="확인 완료 승인"]');
    assert.equal(await approve.innerText(), "확인 완료 · 로컬 master 반영 승인");
    if (BUILD.state !== "passed") {
      assert.match(t1, /빌드\s*실행 안 됨 — build not run/);
      assert.match(t1, /⚠ 엔진 빌드가 돌지 않았다/);
    }

    // 2. a cancelled first ask posts nothing
    await approve.click();
    await page.waitForFunction(() => window.__asked.length === 1, null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual(posts, [], "a cancelled confirmation posts nothing");

    // 3. moved heads: the 409 names the new heads
    approveAnswers.push((res) => {
      current = step({ master_head: M2 });
      json(res, { error: "master HEAD 가 확인한 뒤 움직였다 — 다시 확인해 주세요", stale: true,
        current: { integration_head: H1, master_head: M2 } }, 409);
    });
    await page.evaluate(() => { window.__answers = [true, true]; window.__asked = []; });
    await approve.click();
    await waitText(/HEAD 가 움직였다 — 통합 111111111111 · master bbbbbbbbbbbb\. 다시 확인해 주세요/);
    const asked = await page.evaluate(() => window.__asked);
    assert.equal(asked.length, 2, "a build not run asks a second time");
    assert.match(asked[0], /이 HEAD 에서 확인을 마쳤고 반영을 승인할까/);
    assert.match(asked[1], /빌드 없이 승인할까/);
    assert.deepEqual(posts[0], { p: "/api/fleet/launches/fl-m1/human-steps/chk/approve",
      body: { head: H1, master: M1, build_not_run_ok: true } }, "the press sends the HEADs the card showed");
    assert.match(await text(), /master @ bbbbbbbbbbbb/, "the card redrew at the new master");

    // ... and at the new heads it approves
    approveAnswers.push((res) => {
      current = step({ master_head: M2, approval: APPROVAL, approvals: 1, state: "approved" });
      json(res, { ok: true, approval: APPROVAL.id, again: false, check: "chk" });
    });
    await page.evaluate(() => { window.__answers = [true, true]; });
    await card.locator('[aria-label="확인 완료 승인"]').click();
    await waitText(/승인됨 · 병합 대기 — 승인 ca-111111111111-bbbbbbbbbbbb, user \(dashboard login\)/);
    assert.deepEqual(posts[1].body, { head: H1, master: M2, build_not_run_ok: true });
    assert.equal(await card.locator('[aria-label="확인 완료 승인"]').count(), 0, "an approved check offers no second approval");

    // 4. 문제 있음
    await card.locator('[aria-label="문제 있음"]').click();
    await waitText(/문제 내용을 적는다/);
    assert.equal(posts.length, 2, "no text, no post");
    await card.locator('[aria-label="문제 내용"]').fill("2판에서 멈춘다");
    await page.evaluate(() => { window.__answers = [true]; });
    await card.locator('[aria-label="문제 있음"]').click();
    await waitText(/후속 범위 E1\.9 를 만들었다/);
    assert.deepEqual(posts[2], { p: "/api/fleet/launches/fl-m1/human-steps/chk/problem", body: { text: "2판에서 멈춘다" } });

    // 5. the results
    const redraw = async (over, re) => {
      current = step(over);
      await view.locator(".fl-refresh").click();
      await waitText(re);
    };
    await redraw({ state: "not-requested", request_stale: true, requested_head: H1, integration_head: "2".repeat(40),
      build: { state: "stale", line: `passed @ ${H1}` } },
      /확인 요청 뒤 통합 HEAD 가 222222222222 로 움직였다 — 새 HEAD 의 빌드와 확인 요청을 기다린다/);
    assert.match(await text(), /요청 HEAD 의 결과\(지금 HEAD 의 것이 아니다\) — passed @ 1111/);
    assert.equal(await card.locator('[aria-label="확인 완료 승인"]').count(), 0,
      "an old HEAD's request offers no approval at the new HEAD");
    await redraw({ approval: APPROVAL, state: "land-failed", result: { landed: "", failed: "git merge: conflict in b.txt" } },
      /LAND FAILED \(승인 ca-111111111111-bbbbbbbbbbbb\): git merge: conflict in b\.txt/);
    assert.equal(await card.locator(".fl-hs-result").count(), 0, "a failed merge is not drawn as a result");
    assert.equal(await card.locator(".wt-error").count(), 1);
    await redraw({ approval: APPROVAL, state: "landed", check_status: "closed", result: { landed: LANDED, failed: "" } },
      new RegExp(`병합됨 ${LANDED}`));
    assert.equal(await card.locator("button").count(), 0, "nothing to press after landing");
    await redraw({ state: "closed-unapproved", check_status: "closed" }, /승인 기록 없이 닫혔다 — 병합하지 않았다/);
    assert.match(await text(), /승인 기록 없음/);
    assert.equal(await card.locator('[aria-label="확인 완료 승인"]').count(), 1, "a closed check can still be approved");

    assert.equal(posts.length, 3);
    assert.deepEqual(errors, [], "no page errors");
    console.log("fleethumanstep ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
