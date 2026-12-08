/* A preset's declared inputs and preflight in the Fleet launch form
   (fleet-page.js, claunch-85vet), in a real browser against a fixture
   daemon that answers /api/fleet/inputs and /api/fleet/preflight the way
   fleet_api does for the built-in milestone preset:
     1. with no workspace the epic select says to pick one, the required
        input is marked and Fleet 시작 is disabled; there is no candidate
        test field (claunch-dwwyx: the test is the epic's);
     2. picking the workspace lists the board's milestone epics; picking one
        shows the epic's own values read-only (candidate test, planner
        connection, branches), expands with the epic alone, and the
        preflight panel is all green;
     3. the epic emptied is marked 필수 입력 and blocks the button;
     4. an epic whose planner server does not answer turns that check red
        and blocks the button; its candidate test that cannot run is a
        warning row (claunch-2qae0). An epic that records no test shows
        「기록 없음」, the warning row says which line of the epic to fix, and
        the launch can start;
     5. a launch the daemon refuses on its own preflight draws the red rows
        it answered and nothing starts; once green, the launch sends the
        epic with an empty task;
     6. a proposal made before the rename (``inputs.spec``) naming an epic
        the board no longer lists keeps the value selectable under the epic
        field and shows the epic check red. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const SHAPE = [
  { handle: "sched", id: "sched", kind: "coordinator", depth: 0, workflow: "milestone-scheduler-v2", issue: "none" },
  { handle: "w1", id: "w1", kind: "worker", depth: 1, parent: "sched", workflow: "milestone-worker-v2", issue: "pending" },
];
const GROUPS = [
  { id: "sched", label: "스케줄러", kind: "coordinator", depth: 0, count: 1 },
  { id: "w", label: "워커", kind: "worker", depth: 1, count: 1 },
];
const SPEC = "마일스톤 에픽";
const CHECKS = [
  { id: "epic", label: "workspace 보드에서 마일스톤 에픽이 1개 찾아진다", check: "epic" },
  { id: "planner-command", label: "planner.command 를 실행할 수 있다", check: "which" },
  { id: "planner-server", label: "planner.server 가 planner 토큰으로 응답한다(JSON)", check: "planner" },
  { id: "candidate-test", label: "워커가 병합 후보 시험 명령을 실행할 수 있다", check: "candidate-test", severity: "warning" },
];
const INPUTS = [
  { key: "project", kind: "choice", label: "Project" },
  { key: "inputs.epic", input: "epic", as: "spec", label: SPEC, kind: "choice", required: true, candidates: "milestone-epics", help: "고른 workspace 보드의 마일스톤 에픽" },
  { key: "task", kind: "text", label: "루트의 오프닝 태스크", required: false },
];
const PRESET = {
  name: "milestone", title: "마일스톤", source: "builtin", errors: [], yaml: "fleet: 1\n",
  groups: GROUPS, shape: SHAPE, params: {}, inputs: INPUTS, preflight: CHECKS,
};
// The board of workspace "ws": three milestone epics. sz-r2's planner server
// does not answer and its test cannot run; sz-r3 records no test.
const EPICS = {
  "sz-r1": { issue: "b-1", label: "sz-r1 — 쉘터 R1", test: "./gradlew test", server: true },
  "sz-r2": { issue: "b-2", label: "sz-r2 — 쉘터 R2", test: "missing-cmd", server: false },
  "sz-r3": { issue: "b-3", label: "sz-r3 — 쉘터 R3", test: "", server: true },
};
const RUNNABLE = new Set(["./gradlew test"]);
const SHOWN = [["candidate_test", "병합 후보 시험 명령"], ["command", "planner 명령"], ["server", "planner 서버"],
  ["repo", "코드 저장소"], ["base_branch", "시작 브랜치"], ["integration_branch", "통합 브랜치"]];
const summary = (e) => SHOWN.map(([key, label]) => ({ key, label,
  value: key === "candidate_test" ? e.test : key === "base_branch" ? "main" : key === "integration_branch" ? `m/${e.issue}` : `${key}-of-${e.issue}` }));
let refuseNextLaunch = false;
const proposals = {
  "fp-old": { id: "fp-old", session: "s1", preset: "milestone", status: "pending", reason: "다음 마일스톤",
    launch: { task: "", workspace: "ws", inputs: { spec: "sz-old" } } },
};
const posts = [];

function measure(launch, { serverDown = false } = {}) {
  const inputs = launch.inputs || {};
  const epic = EPICS[inputs.epic];
  const test = epic ? epic.test : "";
  const row = (c, ok, detail) => ({ id: c.id, label: c.label, check: c.check, severity: c.severity || "error", ok, detail });
  const checks = CHECKS.map((c) => {
    if (c.id === "epic") return epic ? row(c, true, `${epic.issue} ${epic.label}`) : row(c, false, `no milestone epic for spec ${inputs.epic}`);
    if (!epic) return row(c, false, "no value for planner.x (no milestone epic)");
    if (c.id === "planner-server") return epic.server && !serverDown ? row(c, true, "HTTP 200 JSON (planner 토큰: stored)") : row(c, false, "연결 불가: http://127.0.0.1:9/w/ws/api/milestone-progress: Connection refused");
    if (c.id === "candidate-test") return RUNNABLE.has(test) ? row(c, true, "/repo/gradlew")
      : !test ? row(c, false, `no value for planner.candidate_test — 시험 명령은 에픽 본문 「## 계획 도구 연결」 블록의 candidate_test 줄이다. claunch milestone planner --spec ${inputs.epic} --set candidate_test='<명령>'`)
      : row(c, false, `${test}: not found on PATH`);
    return row(c, true, "ok");
  });
  // A failed warning row does not block (fleet_preflight.blocking).
  return { checks, ok: checks.every((c) => c.ok || c.severity === "warning"), board_dir: "/w/ws", board_error: "" };
}

const json = (res, body, status = 200) => {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(body));
};
const PAGE = `<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/style.css"></head><body>
<div id="fleet-view"></div>
<script>window.api = (p, o) => fetch(p, o); window.confirm = () => true;</script>
<script src="/static/fleet-page.js"></script>
<script>FleetPage.open("launch");</script></body></html>`;

const server = http.createServer((req, res) => {
  const p = new URL(req.url, "http://fixture").pathname;
  let data = "";
  req.on("data", (c) => { data += c; });
  req.on("end", () => {
    const body = data ? JSON.parse(data) : undefined;
    if (req.method === "POST") posts.push({ p, body });
    if (p === "/") { res.setHeader("Content-Type", "text/html"); return res.end(PAGE); }
    if (p === "/api/fleet/presets") return json(res, { presets: [PRESET], default: "milestone", max_count: 12 });
    if (p === "/api/profiles") return json(res, { profiles: ["sr"] });
    if (p === "/api/projects") return json(res, { projects: [] });
    if (p === "/api/workspaces") return json(res, { workspaces: [{ name: "ws" }] });
    if (p === "/api/mesh") return json(res, { meshes: [] });
    if (p === "/api/fleet/check") return json(res, { errors: [], groups: GROUPS, shape: SHAPE });
    if (p === "/api/fleet/inputs") {
      const rows = INPUTS.filter((r) => r.input).map((r) => ({ ...r }));
      for (const r of rows) {
        if (!r.candidates) continue;
        r.error = body.workspace ? "" : "choose the registered workspace the board and sessions use";
        r.choices = body.workspace ? Object.entries(EPICS).map(([value, e]) => ({
          value, issue: e.issue, label: e.label, defaults: {}, summary: summary(e) })) : [];
      }
      return json(res, { inputs: rows, workspace: body.workspace, board_dir: "/w/ws", board_error: "" });
    }
    if (p === "/api/fleet/expand") {
      const inputs = body.launch.inputs || {};
      if (!body.launch.task && !inputs.epic) return json(res, { error: "inputs.epic: 마일스톤 에픽 is required" }, 400);
      return json(res, { yaml: "spec: 1\n", name: "fleet-milestone-1", prefix: "", mesh: "spec-fleet-milestone-1",
        mesh_mode: "new", board_dir: "/w/ws", board_error: "", agents: SHAPE, preview: { tasks: [] }, lines: ["spawn sched"] });
    }
    if (p === "/api/fleet/preflight") return json(res, measure(body.launch));
    if (p === "/api/fleet/launch") {
      const pf = measure(body.launch, { serverDown: refuseNextLaunch });
      refuseNextLaunch = false;
      if (!pf.ok) return json(res, { error: "preflight failed: planner.server 가 planner 토큰으로 응답한다(JSON)", preflight_error: true, preflight: pf.checks }, 400);
      return json(res, { ok: true, name: "fleet-milestone-1", prefix: "", mesh: "spec-fleet-milestone-1",
        log: [{ do: "spawn", what: "sched", result: "created", detail: "s-sched" }] });
    }
    const m = p.match(/^\/api\/fleet\/proposals\/(fp-[a-z]+)$/);
    if (m && proposals[m[1]]) return json(res, { proposal: proposals[m[1]] });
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
    const view = page.locator("#fleet-view");
    const labelled = (l, scope = view) => scope.locator(`[aria-label="${l}"]`);
    const startDisabled = (scope = "#fleet-view") => page.evaluate((sel) => {
      const b = [...document.querySelectorAll(`${sel} button`)].find((n) => n.textContent === "Fleet 시작");
      return b ? b.disabled : null;
    }, scope);
    const waitStart = (want, scope = "#fleet-view") => page.waitForFunction(([sel, w]) => {
      const b = [...document.querySelectorAll(`${sel} button`)].find((n) => n.textContent === "Fleet 시작");
      return b && b.disabled === !w;
    }, [scope, want], { timeout: HARNESS_TIMEOUT });
    // check id -> "true" | "false" for every row the panel draws.
    const marks = (scope = "#fleet-view") => page.evaluate((sel) => Object.fromEntries(
      [...document.querySelectorAll(`${sel} .fl-pf-row`)].map((n) => [n.getAttribute("aria-label"), n.dataset.ok])), scope);
    const waitPanel = (pred, scope = "#fleet-view") => page.waitForFunction(([sel, src]) => {
      const rows = [...document.querySelectorAll(`${sel} .fl-pf-row`)];
      if (!rows.length || rows.some((n) => n.dataset.ok === "")) return false;
      const m = Object.fromEntries(rows.map((n) => [n.getAttribute("aria-label").replace(/^점검 /, ""), n.dataset.ok === "true"]));
      return new Function("m", `return ${src}`)(m);
    }, [scope, pred], { timeout: HARNESS_TIMEOUT });
    const fieldOf = (l, scope = "#fleet-view") => page.evaluate(([sel, label]) =>
      document.querySelector(`${sel} [aria-label="${label}"]`).closest(".fl-field").className, [scope, l]);

    const shown = (scope = "#fleet-view") => page.evaluate((sel) => Object.fromEntries(
      [...document.querySelectorAll(`${sel} .fl-epic-summary dd`)].map((n) => [n.dataset.key, n.textContent])), scope);
    const waitShown = (key, want, scope = "#fleet-view") => page.waitForFunction(([sel, k, w]) =>
      document.querySelector(`${sel} .fl-epic-summary dd[data-key="${k}"]`)?.textContent === w, [scope, key, want], { timeout: HARNESS_TIMEOUT });

    // 1. no workspace: the input is marked, nothing can start, no test field
    await labelled(SPEC).waitFor({ timeout: HARNESS_TIMEOUT });
    await page.waitForFunction((l) => {
      const s = document.querySelector(`#fleet-view [aria-label="${l}"]`);
      return s && s.options[0].textContent === "workspace를 먼저 고른다";
    }, SPEC, { timeout: HARNESS_TIMEOUT });
    assert.match(await fieldOf(SPEC), /fl-missing/);
    assert.equal(await labelled("병합 후보 시험 명령").count(), 0, "no candidate test field");
    assert.equal(await view.locator(".fl-epic-summary").count(), 0, "nothing to show before a pick");
    assert.match(await view.innerText(), /필수 입력/);
    assert.notEqual(await startDisabled(), false, "nothing to start without a workspace");
    assert.ok(!posts.some((x) => x.p === "/api/fleet/expand"), "no expansion without the required inputs");

    // 2. the workspace's epics are the candidates; a pick shows the epic's values
    await labelled("workspace").selectOption("ws");
    await page.waitForFunction((l) => document.querySelector(`#fleet-view [aria-label="${l}"]`)?.options.length === 4, SPEC, { timeout: HARNESS_TIMEOUT });
    const options = await labelled(SPEC).evaluate((s) => [...s.options].map((o) => o.textContent));
    assert.deepEqual(options, ["선택…", "sz-r1 — 쉘터 R1", "sz-r2 — 쉘터 R2", "sz-r3 — 쉘터 R3"]);
    assert.equal(posts.filter((x) => x.p === "/api/fleet/inputs" && x.body.workspace === "ws").length, 1);
    await labelled(SPEC).selectOption("sz-r1");
    await waitShown("candidate_test", "./gradlew test");
    assert.deepEqual(await shown(), Object.fromEntries(summary(EPICS["sz-r1"]).map((r) => [r.key, r.value])));
    const box = view.locator(".fl-epic-summary");
    assert.match(await box.innerText(), /에픽에서 읽은 값/);
    assert.match(await box.innerText(), /b-1 · 바꾸려면 보드의 에픽을 고친다/);
    assert.equal(await box.locator("input, textarea, select").count(), 0, "the epic's values are read-only");
    await waitPanel("Object.values(m).every(Boolean)");
    assert.equal(Object.keys(await marks()).length, CHECKS.length);
    await waitStart(true);
    const expanded = posts.filter((x) => x.p === "/api/fleet/expand").pop();
    assert.deepEqual(expanded.body.launch.inputs, { epic: "sz-r1" });
    assert.equal(expanded.body.launch.task, "");

    // 3. the epic emptied blocks the launch
    await labelled(SPEC).selectOption("");
    await page.waitForFunction(() => /필수 입력/.test(document.querySelector("#fleet-view").innerText), null, { timeout: HARNESS_TIMEOUT });
    assert.match(await fieldOf(SPEC), /fl-missing/);
    assert.equal(await view.locator(".fl-epic-summary").count(), 0);
    assert.notEqual(await startDisabled(), false, "an empty required input blocks the launch");

    // 4. an epic whose test cannot run, and one that records none
    await labelled(SPEC).selectOption("sz-r2");
    await waitShown("candidate_test", "missing-cmd");
    await waitPanel(`!m["${CHECKS[2].label}"] && !m["${CHECKS[3].label}"] && m["${CHECKS[0].label}"]`);
    assert.match(await view.innerText(), /missing-cmd: not found on PATH/);
    assert.equal(await startDisabled(), true, "a red check blocks the launch");
    await labelled(SPEC).selectOption("sz-r3");
    await waitShown("candidate_test", "기록 없음");
    assert.match(await view.locator('.fl-epic-summary dd[data-key="candidate_test"]').getAttribute("class"), /fl-epic-empty/);
    await waitPanel(`!m["${CHECKS[3].label}"] && m["${CHECKS[2].label}"]`);
    assert.match(await view.innerText(), /claunch milestone planner --spec sz-r3 --set candidate_test=/);
    const warnRow = view.locator(`.fl-pf-row[aria-label="점검 ${CHECKS[3].label}"]`);
    assert.equal(await warnRow.getAttribute("data-severity"), "warning");
    assert.match(await warnRow.getAttribute("class"), /fl-pf-warn/);
    assert.equal(await warnRow.locator(".fl-pf-mark").textContent(), "!");
    assert.match(await view.locator(".fl-pf-head").innerText(), /경고 1건 — 시작할 수 있다/);
    await waitStart(true);

    // 5. the daemon refuses on its own preflight, then a green launch sends the epic
    await labelled(SPEC).selectOption("sz-r1");
    await waitPanel("Object.values(m).every(Boolean)");
    await waitStart(true);
    refuseNextLaunch = true;
    await view.getByRole("button", { name: "Fleet 시작" }).click();
    await page.waitForFunction(() => /preflight failed/.test(document.querySelector("#fleet-view").innerText), null, { timeout: HARNESS_TIMEOUT });
    const refused = await marks();
    assert.equal(refused[`점검 ${CHECKS[2].label}`], "false", "the refusal's red row is drawn");
    assert.equal(await startDisabled(), true, "nothing starts after a refusal");
    assert.doesNotMatch(await view.innerText(), /시작한 fleet/);
    await labelled(SPEC).selectOption("sz-r3");
    await waitPanel(`!m["${CHECKS[3].label}"]`);
    await labelled(SPEC).selectOption("sz-r1");
    await waitPanel("Object.values(m).every(Boolean)");
    await waitStart(true);
    await view.getByRole("button", { name: "Fleet 시작" }).click();
    await view.getByText("시작한 fleet").waitFor({ timeout: HARNESS_TIMEOUT });
    const launches = posts.filter((x) => x.p === "/api/fleet/launch");
    assert.equal(launches.length, 2);
    assert.deepEqual(launches[1].body.launch.inputs, { epic: "sz-r1" });
    assert.equal(launches[1].body.launch.task, "");

    // 6. a proposal made before the rename, naming an epic the board no longer lists
    await page.evaluate(() => FleetPage.openProposal("fp-old"));
    const dialog = page.locator('[role="dialog"]');
    await dialog.waitFor({ state: "visible", timeout: HARNESS_TIMEOUT });
    await page.waitForFunction((l) => document.querySelector(`[role="dialog"] [aria-label="${l}"]`)?.options.length === 5, SPEC, { timeout: HARNESS_TIMEOUT });
    assert.equal(await labelled(SPEC, dialog).inputValue(), "sz-old");
    assert.match(await labelled(SPEC, dialog).evaluate((s) => s.options[s.selectedIndex].textContent), /보드 후보에 없음/);
    await waitPanel(`!m["${CHECKS[0].label}"]`, '[role="dialog"]');
    assert.match(await dialog.innerText(), /no milestone epic for spec sz-old/);
    assert.equal(await startDisabled('[role="dialog"]'), true);
    const pf = posts.filter((x) => x.p === "/api/fleet/preflight").pop();
    assert.deepEqual(pf.body.launch.inputs, { epic: "sz-old" }, "the old spec value is sent as the epic");

    assert.deepEqual(errors, [], "no page errors");
    console.log("fleetpreflight ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
