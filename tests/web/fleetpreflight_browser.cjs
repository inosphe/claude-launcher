/* A preset's declared inputs and preflight in the Fleet launch form
   (fleet-page.js, claunch-85vet), in a real browser against a fixture
   daemon that answers /api/fleet/inputs and /api/fleet/preflight the way
   fleet_api does for the built-in milestone preset:
     1. with no workspace the spec select says to pick one, the required
        inputs are marked and Fleet 시작 is disabled;
     2. picking the workspace lists the board's milestone epics as the spec's
        candidates; picking one fills the candidate test from its planner,
        expands with the inputs, and the preflight panel is all green;
     3. a required input emptied is marked 필수 입력 and blocks the button;
     4. a candidate test the machine cannot run turns its check red and
        blocks the button; a value the person typed is not overwritten by
        the next pick, whose own red check (a planner server that does not
        answer) shows as well;
     5. a launch the daemon refuses on its own preflight draws the red rows
        it answered and nothing starts; once green, the launch sends the
        inputs with an empty task;
     6. a proposal naming a spec the board no longer lists keeps the value
        selectable and shows the epic check red. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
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
const SPEC = "마일스톤 명세", TEST = "병합 후보 시험 명령";
const CHECKS = [
  { id: "epic", label: "workspace 보드에서 마일스톤 에픽이 1개 찾아진다", check: "epic" },
  { id: "planner-command", label: "planner.command 를 실행할 수 있다", check: "which" },
  { id: "planner-server", label: "planner.server 가 응답한다", check: "http" },
  { id: "planner-repo", label: "planner.repo 가 있다", check: "path" },
  { id: "candidate-test", label: "워커가 병합 후보 시험 명령을 실행할 수 있다", check: "which" },
];
const INPUTS = [
  { key: "project", kind: "choice", label: "Project" },
  { key: "inputs.spec", input: "spec", label: SPEC, kind: "choice", required: true, candidates: "milestone-epics", help: "고른 workspace 보드의 마일스톤 에픽" },
  { key: "inputs.candidate_test", input: "candidate_test", label: TEST, kind: "text", required: true,
    default: { from: "planner", key: "candidate_test" }, help: "명세 planner 의 candidate_test" },
  { key: "task", kind: "text", label: "루트의 오프닝 태스크", required: false },
];
const PRESET = {
  name: "milestone", title: "마일스톤", source: "builtin", errors: [], yaml: "fleet: 1\n",
  groups: GROUPS, shape: SHAPE, params: {}, inputs: INPUTS, preflight: CHECKS,
};
// The board of workspace "ws": two milestone epics. sz-r2's planner server
// does not answer.
const EPICS = {
  "sz-r1": { issue: "b-1", label: "sz-r1 — 쉘터 R1", test: "./gradlew test", server: true },
  "sz-r2": { issue: "b-2", label: "sz-r2 — 쉘터 R2", test: "./gradlew check", server: false },
};
const RUNNABLE = new Set(["./gradlew test", "./gradlew check"]);
let refuseNextLaunch = false;
const proposals = {
  "fp-old": { id: "fp-old", session: "s1", preset: "milestone", status: "pending", reason: "다음 마일스톤",
    launch: { task: "", workspace: "ws", inputs: { spec: "sz-old", candidate_test: "./gradlew test" } } },
};
const posts = [];

function measure(launch, { serverDown = false } = {}) {
  const inputs = launch.inputs || {};
  const epic = EPICS[inputs.spec];
  const test = inputs.candidate_test || "";
  const row = (c, ok, detail) => ({ id: c.id, label: c.label, check: c.check, ok, detail });
  const checks = CHECKS.map((c) => {
    if (c.id === "epic") return epic ? row(c, true, `${epic.issue} ${epic.label}`) : row(c, false, `no milestone epic for spec ${inputs.spec}`);
    if (!epic) return row(c, false, "no value for planner.x (no milestone epic)");
    if (c.id === "planner-server") return epic.server && !serverDown ? row(c, true, "HTTP 200") : row(c, false, "http://127.0.0.1:9/: Connection refused");
    if (c.id === "candidate-test") return RUNNABLE.has(test) ? row(c, true, "/repo/gradlew") : row(c, false, `${test}: not found on PATH`);
    return row(c, true, "ok");
  });
  return { checks, ok: checks.every((c) => c.ok), board_dir: "/w/ws", board_error: "" };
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
          value, issue: e.issue, label: e.label, defaults: { candidate_test: e.test } })) : [];
      }
      return json(res, { inputs: rows, workspace: body.workspace, board_dir: "/w/ws", board_error: "" });
    }
    if (p === "/api/fleet/expand") {
      const inputs = body.launch.inputs || {};
      if (!body.launch.task && (!inputs.spec || !inputs.candidate_test)) return json(res, { error: "inputs.spec: 마일스톤 명세 is required" }, 400);
      return json(res, { yaml: "spec: 1\n", name: "fleet-milestone-1", prefix: "", mesh: "spec-fleet-milestone-1",
        mesh_mode: "new", board_dir: "/w/ws", board_error: "", agents: SHAPE, preview: { tasks: [] }, lines: ["spawn sched"] });
    }
    if (p === "/api/fleet/preflight") return json(res, measure(body.launch));
    if (p === "/api/fleet/launch") {
      const pf = measure(body.launch, { serverDown: refuseNextLaunch });
      refuseNextLaunch = false;
      if (!pf.ok) return json(res, { error: "preflight failed: planner.server 가 응답한다", preflight_error: true, preflight: pf.checks }, 400);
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
  const browser = await chromium.launch({ headless: true });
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
    }, [scope, want], { timeout: 5000 });
    // check id -> "true" | "false" for every row the panel draws.
    const marks = (scope = "#fleet-view") => page.evaluate((sel) => Object.fromEntries(
      [...document.querySelectorAll(`${sel} .fl-pf-row`)].map((n) => [n.getAttribute("aria-label"), n.dataset.ok])), scope);
    const waitPanel = (pred, scope = "#fleet-view") => page.waitForFunction(([sel, src]) => {
      const rows = [...document.querySelectorAll(`${sel} .fl-pf-row`)];
      if (!rows.length || rows.some((n) => n.dataset.ok === "")) return false;
      const m = Object.fromEntries(rows.map((n) => [n.getAttribute("aria-label").replace(/^점검 /, ""), n.dataset.ok === "true"]));
      return new Function("m", `return ${src}`)(m);
    }, [scope, pred], { timeout: 5000 });
    const fieldOf = (l, scope = "#fleet-view") => page.evaluate(([sel, label]) =>
      document.querySelector(`${sel} [aria-label="${label}"]`).closest(".fl-field").className, [scope, l]);

    // 1. no workspace: the inputs are marked, nothing can start
    await labelled(SPEC).waitFor({ timeout: 5000 });
    await page.waitForFunction((l) => {
      const s = document.querySelector(`#fleet-view [aria-label="${l}"]`);
      return s && s.options[0].textContent === "workspace를 먼저 고른다";
    }, SPEC, { timeout: 5000 });
    assert.match(await fieldOf(SPEC), /fl-missing/);
    assert.match(await fieldOf(TEST), /fl-missing/);
    assert.match(await view.innerText(), /필수 입력/);
    assert.notEqual(await startDisabled(), false, "nothing to start without a workspace");
    assert.ok(!posts.some((x) => x.p === "/api/fleet/expand"), "no expansion without the required inputs");

    // 2. the workspace's epics are the candidates; a pick fills its planner's test
    await labelled("workspace").selectOption("ws");
    await page.waitForFunction((l) => document.querySelector(`#fleet-view [aria-label="${l}"]`)?.options.length === 3, SPEC, { timeout: 5000 });
    const options = await labelled(SPEC).evaluate((s) => [...s.options].map((o) => o.textContent));
    assert.deepEqual(options, ["선택…", "sz-r1 — 쉘터 R1", "sz-r2 — 쉘터 R2"]);
    assert.equal(posts.filter((x) => x.p === "/api/fleet/inputs" && x.body.workspace === "ws").length, 1);
    await labelled(SPEC).selectOption("sz-r1");
    assert.equal(await labelled(TEST).inputValue(), "./gradlew test", "the planner's candidate_test fills the field");
    await waitPanel("Object.values(m).every(Boolean)");
    assert.equal(Object.keys(await marks()).length, CHECKS.length);
    await waitStart(true);
    const expanded = posts.filter((x) => x.p === "/api/fleet/expand").pop();
    assert.deepEqual(expanded.body.launch.inputs, { spec: "sz-r1", candidate_test: "./gradlew test" });
    assert.equal(expanded.body.launch.task, "");

    // 3. a required input emptied blocks the launch
    await labelled(TEST).fill("");
    await page.waitForFunction(() => /필수 입력/.test(document.querySelector("#fleet-view").innerText), null, { timeout: 5000 });
    assert.match(await fieldOf(TEST), /fl-missing/);
    assert.notEqual(await startDisabled(), false, "an empty required input blocks the launch");

    // 4. a test the machine cannot run is red; a typed value survives the next pick
    await labelled(TEST).fill("missing-cmd");
    await waitPanel(`!m["${CHECKS[4].label}"] && m["${CHECKS[0].label}"]`);
    assert.match(await view.innerText(), /missing-cmd: not found on PATH/);
    assert.equal(await startDisabled(), true, "a red check blocks the launch");
    await labelled(SPEC).selectOption("sz-r2");
    assert.equal(await labelled(TEST).inputValue(), "missing-cmd", "a typed value is not overwritten by a pick");
    await waitPanel(`!m["${CHECKS[2].label}"] && !m["${CHECKS[4].label}"]`);
    await labelled(TEST).fill("./gradlew check");
    await waitPanel(`!m["${CHECKS[2].label}"] && m["${CHECKS[4].label}"]`);
    assert.equal(await startDisabled(), true, "the planner server is still down");

    // 5. the daemon refuses on its own preflight, then a green launch sends the inputs
    await labelled(SPEC).selectOption("sz-r1");
    await waitPanel("Object.values(m).every(Boolean)");
    assert.equal(await labelled(TEST).inputValue(), "./gradlew check", "a typed value is not overwritten by a pick");
    await waitStart(true);
    refuseNextLaunch = true;
    await view.getByRole("button", { name: "Fleet 시작" }).click();
    await page.waitForFunction(() => /preflight failed/.test(document.querySelector("#fleet-view").innerText), null, { timeout: 5000 });
    const refused = await marks();
    assert.equal(refused[`점검 ${CHECKS[2].label}`], "false", "the refusal's red row is drawn");
    assert.equal(await startDisabled(), true, "nothing starts after a refusal");
    assert.doesNotMatch(await view.innerText(), /시작한 fleet/);
    await labelled(TEST).fill("./gradlew test");
    await waitPanel("Object.values(m).every(Boolean)");
    await waitStart(true);
    await view.getByRole("button", { name: "Fleet 시작" }).click();
    await view.getByText("시작한 fleet").waitFor({ timeout: 5000 });
    const launches = posts.filter((x) => x.p === "/api/fleet/launch");
    assert.equal(launches.length, 2);
    assert.deepEqual(launches[1].body.launch.inputs, { spec: "sz-r1", candidate_test: "./gradlew test" });
    assert.equal(launches[1].body.launch.task, "");

    // 6. a proposal naming a spec the board no longer lists
    await page.evaluate(() => FleetPage.openProposal("fp-old"));
    const dialog = page.locator('[role="dialog"]');
    await dialog.waitFor({ state: "visible", timeout: 5000 });
    await page.waitForFunction((l) => document.querySelector(`[role="dialog"] [aria-label="${l}"]`)?.options.length === 4, SPEC, { timeout: 5000 });
    assert.equal(await labelled(SPEC, dialog).inputValue(), "sz-old");
    assert.match(await labelled(SPEC, dialog).evaluate((s) => s.options[s.selectedIndex].textContent), /보드 후보에 없음/);
    await waitPanel(`!m["${CHECKS[0].label}"]`, '[role="dialog"]');
    assert.match(await dialog.innerText(), /no milestone epic for spec sz-old/);
    assert.equal(await startDisabled('[role="dialog"]'), true);

    assert.deepEqual(errors, [], "no page errors");
    console.log("fleetpreflight ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
