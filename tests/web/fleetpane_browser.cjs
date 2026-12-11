/* The session's Fleet pane (fleet-pane.js, claunch-zjbjs), on the shipped
   index.html and app.js in Chromium against a fixture daemon that answers
   /api/fleet/members and /api/fleet/launches/<id>/status the way
   daemon/fleet_status.py does for a milestone fleet (scheduler s-sched,
   workers s-w1 and s-w2):
     1. a session no milestone launch named has no ⚑ fleet button;
     2. the scheduler and a worker have it; pressing it opens the pane with
        the #/fleet status tab's blocks (범위 현황, 계획 도구 패널, 세션,
        동작) -- the same renderer, so the same labels;
     3. on a worker the scopes milestone.state assigns it go first and are
        marked, under a line that names them; another worker's scope is not
        marked; on the scheduler nothing is marked -- set
        FLEETPANE_NO_MINE=1 to drop the assignment and watch step 3 go red;
     4. the actions keep their confirmation: a cancelled one posts nothing,
        an accepted one posts to the action route; a closed one is a
        disabled button with its reason;
     5. no public address: the decision shows, no link; nothing leaves the
        fixture and the only write is the accepted action. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const MINE = !process.env.FLEETPANE_NO_MINE;

const sessions = ["s-sched", "s-w1", "s-w2", "s-plain"].map((name) => ({
  name, status: "running", cwd: "/repo", harness: "claude", profile: "default",
  parent: name === "s-plain" || name === "s-sched" ? "" : "s-sched" }));
const MEMBERS = {
  "s-sched": { launch: "fl-r2", preset: "milestone", role: "scheduler", root: "s-sched", at: "t" },
  "s-w1": { launch: "fl-r2", preset: "milestone", role: "worker", root: "s-sched", at: "t" },
  "s-w2": { launch: "fl-r2", preset: "milestone", role: "worker", root: "s-sched", at: "t" },
};
const ROWS = [
  { id: "sz-371.1", title: "가방 슬롯", state: "decision", worker: "s-w2", branch: "w2/sz-371.1",
    base_sha: "a304b14a87b2cb82234aabd28feca88200b5786d", design: "", held: false, reconcile: false,
    failures: { counted: 0 }, threads: [] },
  { id: "sz-371.2", title: "체력 바", state: "active", worker: "s-w1", branch: "w1/sz-371.2", base_sha: "",
    design: "run.b2", held: false, reconcile: false, failures: { counted: 0 }, threads: [] },
  { id: "sz-371.3", title: "인벤토리 정렬", state: "waiting", worker: "", branch: "", base_sha: "",
    design: "", held: false, reconcile: false, failures: { counted: 0 }, threads: [] },
];
const assignments = { "s-w2": ["sz-371.1"] };
if (MINE) assignments["s-w1"] = ["sz-371.2"];
const STATUS = {
  launch: { id: "fl-r2", at: "2026-11-15T06:00:00Z", preset: "milestone", mesh: "spec-r2", workspace: "shelter-zero",
    sessions: ["s-sched", "s-w1", "s-w2"] },
  preset_found: true, at: "2026-11-15T07:58:00Z",
  milestone: { spec: "sz-371", error: "", epic: "sz-371", integration_branch: "milestone/sz-371", base_branch: "main",
    rows: ROWS, state: { next: "sz-371.3", assignments } },
  planner: { kind: "gds6", reachable: true, error: "", public: false, workspace: "shelter-zero",
    runs: [{ scope: "sz-371.1", frame: "sz-371.1", run: "run.70914f0d8e64", stage: "design", phase: "reviewing",
      status: "proposing", questions: 5, decision: true, error: "", link: "" }] },
  sessions: [
    { session: "s-sched", status: "idle", root: true, known: true, runs: [{ current: ["깨어날 사건 대기"] }] },
    { session: "s-w1", status: "busy", root: false, known: true, runs: [{ current: ["구현"] }] },
  ],
  actions: [
    { id: "wake", label: "스케줄러 깨우기", help: "woke 보고", available: true, why: "", node: "woke@87" },
    { id: "stop", label: "스케줄러 정지", help: "wake.stop 선택", available: false,
      why: "열린 선택 wake.stop 이 없다", node: "" },
  ],
};

const posts = [];
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  let body = "";
  req.on("data", (c) => { body += c; });
  req.on("end", () => {
    if (p.startsWith("/api/")) {
      res.setHeader("Content-Type", "application/json");
      if (p.startsWith("/api/fleet/") && req.method !== "GET") posts.push(`${req.method} ${p}`);
      if (p === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
      let data = {};
      if (p === "/api/daemon") data = { version: "fixture", boot_id: "test" };
      if (p === "/api/sessions") data = { sessions };
      if (p.endsWith("/capture")) data = { lines: [] };
      if (p.endsWith("/transcript")) data = { records: [], more: false };
      if (p === "/api/fleet/members") data = { members: MEMBERS };
      if (p === "/api/fleet/launches/fl-r2/status") data = STATUS;
      if (p === "/api/fleet/launches/fl-r2/actions/wake" && req.method === "POST")
        data = { ok: true, status: "running" };
      return res.end(JSON.stringify(data));
    }
    const file = path.join(root, p === "/" ? "index.html" : p.replace(/^\/static\//, ""));
    try {
      res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
        : file.endsWith(".css") ? "text/css" : "text/html");
      res.end(fs.readFileSync(file));
    } catch { res.statusCode = 404; res.end(); }
  });
});

(async () => {
  await safeListen(server);
  const origin = `http://127.0.0.1:${server.address().port}`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    // Wide enough that the pane buttons stay on the row (toolbar.js peels
    // them into the overflow menu as the column narrows).
    const page = await browser.newPage({ viewport: { width: 2600, height: 1000 } });
    // The pane buttons are the sources of the header's one pane list
    // (claunch-u7mcb.6) and never on the bar: a pane opens from that list.
    const openFromList = async (id) => {
      await page.locator("#term-panesbtn").click();
      await page.locator(`#pane-menu .pane-menu-item[data-pane="${id}"]`).click();
    };
    const errors = [], foreign = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("request", (r) => { if (!r.url().startsWith(origin)) foreign.push(`${r.method()} ${r.url()}`); });
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture");
      window.__answer = false; window.__asked = [];
      window.confirm = (q) => { window.__asked.push(q); return window.__answer; };
    });
    const btnHidden = () => page.locator("#term-fleetbtn").evaluate((n) => n.classList.contains("hidden"));
    const go = async (name) => {
      await page.evaluate((n) => { location.hash = `#/s/${n}`; }, name);
      await page.waitForFunction((n) => location.hash === `#/s/${n}` &&
        !document.getElementById("term-header").classList.contains("hidden"), name);
    };
    const pane = page.locator("#term-wf .fleet-pane-host");
    const inPane = (label) => pane.locator(`[aria-label="${label}"]`);

    // 1. a session no milestone launch named: no button
    await page.goto(`${origin}/#/s/s-plain`);
    await page.waitForFunction(() => !document.getElementById("term-header").classList.contains("hidden"));
    await page.waitForFunction(() => window.FleetPane && FleetPane.memberOf("s-w1"));
    assert.ok(await btnHidden(), "a session outside every milestone fleet has no ⚑ fleet button");

    // 2. a worker: the button, the pane, the status tab's blocks
    await go("s-w1");
    await page.waitForFunction(() => !document.getElementById("term-fleetbtn").classList.contains("hidden"));
    await openFromList("term-fleetbtn");
    await inPane("범위 sz-371.2").waitFor({ timeout: HARNESS_TIMEOUT });
    assert.equal(await page.locator("#term-fleetbtn").getAttribute("aria-pressed"), "true");
    for (const label of ["범위 현황", "계획 도구 패널", "세션", "동작"])
      assert.equal(await inPane(label).count(), 1, `the pane draws ${label} as the status tab does`);
    assert.match(await pane.locator(".fl-pane-role").innerText(), /s-w1 · 워커 · fl-r2/);
    // The frame is the one every pane has: ⤢ enlarges, × closes.
    assert.equal(await page.locator("#term-wf .split-frame-max").count(), 1, "the pane enlarges like the others");

    // 3. the worker's own scope first and marked
    const mineLine = inPane("내 범위");
    assert.match(await mineLine.innerText(), /s-w1 이 맡은 범위: sz-371\.2/);
    const order = await pane.locator("tr.fl-scope").evaluateAll((rs) => rs.map((r) => r.getAttribute("aria-label")));
    assert.deepEqual(order, ["범위 sz-371.2", "범위 sz-371.1", "범위 sz-371.3"], "the worker's scope goes first");
    assert.equal(await inPane("범위 sz-371.2").getAttribute("data-mine"), "true");
    assert.equal(await inPane("범위 sz-371.1").getAttribute("data-mine"), null, "another worker's scope is not marked");

    // 4. actions: the confirmation stays
    assert.equal(await inPane("동작 stop").isDisabled(), true, "a closed choice is a disabled button");
    assert.match(await inPane("동작").innerText(), /열린 선택 wake\.stop 이 없다/);
    await inPane("동작 wake").click();
    await page.waitForFunction(() => window.__asked.length === 1, null, { timeout: HARNESS_TIMEOUT });
    assert.match((await page.evaluate(() => window.__asked))[0], /스케줄러 깨우기/);
    assert.deepEqual(posts, [], "a cancelled confirmation posts nothing");
    await page.evaluate(() => { window.__answer = true; });
    await inPane("동작 wake").click();
    await page.waitForFunction(() => /스케줄러 깨우기: 반영됨/.test(
      document.querySelector("#term-wf .fleet-pane-host").innerText), null, { timeout: HARNESS_TIMEOUT });
    assert.deepEqual(posts, ["POST /api/fleet/launches/fl-r2/actions/wake"]);

    // 5. no public address: the decision, no link
    const prun = inPane("설계 sz-371.1");
    assert.match(await prun.innerText(), /결정 대기.*공개 주소 미설정/s);
    assert.equal(await prun.locator("a").count(), 0, "no link without a public address");
    assert.doesNotMatch(await pane.innerHTML(), /token/i);

    // the scheduler: the pane, nothing marked as its own
    await go("s-sched");
    await page.waitForFunction(() => !document.getElementById("term-fleetbtn").classList.contains("hidden"));
    if ((await page.locator("#term-fleetbtn").getAttribute("aria-pressed")) !== "true")
      await openFromList("term-fleetbtn");
    await page.waitForFunction(() => /s-sched · 스케줄러/.test(
      document.querySelector("#term-wf .fleet-pane-host .fl-pane-role")?.innerText || ""), null, { timeout: HARNESS_TIMEOUT });
    await inPane("범위 sz-371.1").waitFor({ timeout: HARNESS_TIMEOUT });
    assert.equal(await inPane("내 범위").count(), 0, "the scheduler has no scopes of its own");
    assert.equal(await pane.locator("tr.fl-mine").count(), 0);

    // and back to the plain session: the button goes again
    await go("s-plain");
    await page.waitForFunction(() => document.getElementById("term-fleetbtn").classList.contains("hidden"));

    assert.deepEqual(foreign, [], "no request outside the daemon");
    assert.deepEqual(posts, ["POST /api/fleet/launches/fl-r2/actions/wake"], "the only write is the accepted action");
    assert.deepEqual(errors, [], "no page errors");
    console.log("fleetpane ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
