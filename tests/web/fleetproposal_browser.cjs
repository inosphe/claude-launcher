/* A fleet launch proposal opened as a modal (fleet-page.js openProposal,
   claunch-9t953), in a real browser against a fixture daemon:
     1. the modal opens over the page with the agent's values in the launch
        form -- the task, the workspace, the mesh, the counts, a level
        profile -- the reason, and only the proposal's preset;
     2. the person edits the task, and Fleet 시작 launches through
        /api/fleet/launch naming the proposal, with the edited value; the
        modal then says launched and offers no second launch;
     3. 거절 on another proposal posts the decline with the typed reason, and
        the modal shows it declined with no Launch and no Decline;
     4. a proposal already settled opens read-only;
     5. every settlement is announced as a claunch:fleet-proposal event (the
        card and the thread refresh on it). */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const SHAPE = [
  { handle: "coord", id: "coord", kind: "coordinator", depth: 0, workflow: "improv-coordinator-v2", issue: "lane" },
  { handle: "lead1", id: "lead1", kind: "sub-lead", depth: 1, parent: "coord", workflow: "improv-worker-v2", issue: "lane" },
];
const GROUPS = [
  { id: "coord", label: "코디네이터", kind: "coordinator", depth: 0, count: 1 },
  { id: "lead", label: "리드", kind: "sub-lead", depth: 1, count: 2 },
];
const preset = (name) => ({
  name, title: name, source: "builtin", errors: [], yaml: "fleet: 1\n", groups: GROUPS, shape: SHAPE,
  params: { leads: { label: "리드 수", default: 2, min: 1, max: 6 } },
});
const LAUNCH = { task: "로그인 개편\n세부", workspace: "ws", mesh: "claunch", project: "",
  params: { leads: 3 }, profiles: { lead: "ds4" }, default_profile: "sr" };
const proposals = {
  "fp-1": { id: "fp-1", session: "s1", preset: "alpha", status: "pending", reason: "리뷰가 밀림",
    launch: LAUNCH, proposed_at: "2026-11-15T00:00:00+00:00" },
  "fp-2": { id: "fp-2", session: "s2", preset: "alpha", status: "pending", reason: "두 번째",
    launch: { task: "다른 일", workspace: "ws" } },
  "fp-3": { id: "fp-3", session: "s3", preset: "alpha", status: "declined", decline_reason: "이미 함",
    launch: { task: "끝난 일", workspace: "ws" } },
};
const posts = [];

const json = (res, body, status = 200) => {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(body));
};
const PAGE = `<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/style.css"></head><body>
<div id="host">page under the modal</div>
<script>window.api = (p, o) => fetch(p, o);
window.events = []; addEventListener("claunch:fleet-proposal", e => events.push(e.detail));
window.confirm = () => true; window.prompt = () => "지금은 아님";</script>
<script src="/static/fleet-page.js"></script></body></html>`;

const server = http.createServer((req, res) => {
  const u = new URL(req.url, "http://fixture");
  const p = u.pathname;
  let data = "";
  req.on("data", (c) => { data += c; });
  req.on("end", () => {
    const body = data ? JSON.parse(data) : undefined;
    if (req.method === "POST") posts.push({ p, body });
    if (p === "/") { res.setHeader("Content-Type", "text/html"); return res.end(PAGE); }
    if (p === "/api/fleet/presets") return json(res, { presets: [preset("alpha"), preset("beta")], default: "beta", max_count: 12 });
    if (p === "/api/profiles") return json(res, { profiles: ["sr", "ds4"] });
    if (p === "/api/projects") return json(res, { projects: [] });
    if (p === "/api/workspaces") return json(res, { workspaces: [{ name: "ws" }, { name: "other" }] });
    if (p === "/api/mesh") return json(res, { meshes: [{ name: "claunch" }] });
    if (p === "/api/fleet/check") return json(res, { errors: [], groups: GROUPS, shape: SHAPE });
    if (p === "/api/fleet/expand") {
      return json(res, { yaml: "spec: 1\n", name: "fleet-alpha-1", prefix: "", mesh: body.launch.mesh || "spec-x",
        mesh_mode: "attach", board_dir: "/w/ws", board_error: "", agents: SHAPE, preview: { tasks: [] }, lines: ["spawn coord"] });
    }
    const m = p.match(/^\/api\/fleet\/proposals\/(fp-\d)(?:\/(decline))?$/);
    if (m) {
      const rec = proposals[m[1]];
      if (m[2] === "decline") {
        if (rec.status !== "pending") return json(res, { error: "settled", proposal: rec }, 409);
        Object.assign(rec, { status: "declined", decline_reason: body.reason });
        return json(res, { ok: true, proposal: rec });
      }
      return json(res, { proposal: rec });
    }
    if (p === "/api/fleet/launch") {
      const rec = proposals[body.proposal];
      Object.assign(rec, { status: "launched", result: { sessions: ["s-coord", "s-lead1"] } });
      return json(res, { ok: true, name: "fleet-alpha-1", prefix: "", mesh: "claunch", proposal: rec,
        log: [{ do: "spawn", what: "coord", result: "created", detail: "s-coord" }] });
    }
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
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(base);
    const dialog = page.locator('[role="dialog"]');
    const labelled = (l) => dialog.locator(`[aria-label="${l}"]`);

    // 1. prefilled from the proposal
    await page.evaluate(() => FleetPage.openProposal("fp-1"));
    await dialog.waitFor({ state: "visible", timeout: HARNESS_TIMEOUT });
    assert.equal(await dialog.getAttribute("aria-label"), "Fleet 실행 제안 fp-1");
    assert.equal(await labelled("오프닝 태스크").inputValue(), LAUNCH.task);
    assert.equal(await labelled("workspace").inputValue(), "ws");
    assert.equal(await labelled("mesh").inputValue(), "claunch");
    assert.equal(await labelled("리드 수").inputValue(), "3");
    assert.equal(await labelled("lead 레벨 프로필").inputValue(), "ds4");
    assert.equal(await labelled("기본 프로필").inputValue(), "sr");
    assert.match(await dialog.innerText(), /이유: 리뷰가 밀림/);
    assert.match(await dialog.innerText(), /시한 없음/);
    assert.equal(await dialog.locator('[aria-label^="프리셋 "]').count(), 1, "only the proposal's preset");
    assert.equal(await labelled("프리셋 alpha").count(), 1);
    // The modal sits over the page, which is still there under it.
    assert.equal(await page.locator("#host").count(), 1);
    const box = await dialog.boundingBox();
    assert.ok(box.width > 600, `the modal is laid out (${box.width}px)`);

    // 2. edit, launch, launched
    await labelled("오프닝 태스크").fill("로그인 개편 — 사람이 고침");
    const go = dialog.getByRole("button", { name: "Fleet 시작" });
    await page.waitForFunction(() => {
      const b = [...document.querySelectorAll('[role="dialog"] button')].find(n => n.textContent === "Fleet 시작");
      return b && !b.disabled;
    }, null, { timeout: HARNESS_TIMEOUT });
    await go.click();
    await dialog.getByText("실행됨", { exact: false }).first().waitFor({ timeout: HARNESS_TIMEOUT });
    const sent = posts.find((x) => x.p === "/api/fleet/launch");
    assert.equal(sent.body.proposal, "fp-1");
    assert.equal(sent.body.preset, "alpha");
    assert.equal(sent.body.launch.task, "로그인 개편 — 사람이 고침");
    assert.equal(sent.body.launch.params.leads, 3);
    assert.equal(await dialog.getByRole("button", { name: "Fleet 시작" }).count(), 0, "no second launch");
    assert.equal(await dialog.getByRole("button", { name: "거절" }).count(), 0);

    // 3. decline another
    await page.evaluate(() => FleetPage.openProposal("fp-2"));
    await page.waitForFunction(() => document.querySelector('[role="dialog"]')?.getAttribute("aria-label") === "Fleet 실행 제안 fp-2");
    assert.equal(await page.locator(".fl-modal-back").count(), 1, "one modal at a time");
    assert.equal(await labelled("오프닝 태스크").inputValue(), "다른 일");
    await dialog.getByRole("button", { name: "거절" }).click();
    await dialog.getByText("거절됨", { exact: false }).first().waitFor({ timeout: HARNESS_TIMEOUT });
    const declined = posts.find((x) => x.p === "/api/fleet/proposals/fp-2/decline");
    assert.deepEqual(declined.body, { reason: "지금은 아님" });
    assert.equal(await dialog.getByRole("button", { name: "Fleet 시작" }).count(), 0);
    assert.equal(await dialog.getByRole("button", { name: "거절" }).count(), 0);

    // 4. a settled proposal is read-only
    await page.evaluate(() => FleetPage.openProposal("fp-3"));
    await page.waitForFunction(() => document.querySelector('[role="dialog"]')?.getAttribute("aria-label") === "Fleet 실행 제안 fp-3");
    assert.match(await dialog.innerText(), /거절됨: 이미 함/);
    assert.equal(await dialog.getByRole("button", { name: "Fleet 시작" }).count(), 0);
    assert.equal(posts.filter((x) => x.p === "/api/fleet/launch").length, 1, "nothing launched but fp-1");
    await dialog.getByRole("button", { name: "닫기" }).click();
    assert.equal(await page.locator(".fl-modal-back").count(), 0);

    // 5. the settlements were announced
    const events = await page.evaluate(() => window.events.map(e => `${e.id}:${e.status}`));
    assert.deepEqual(events, ["fp-1:launched", "fp-2:declined"]);
    assert.deepEqual(errors, [], "no page errors");
    console.log("fleetproposal ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
