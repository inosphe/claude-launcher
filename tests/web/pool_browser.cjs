/* The Window page's test worker pool section and the pool settings card
   (claunch-i5bqz.6, docs/test-worker-pool.md).

   Drives the shipped page (boot stripped, the page's timers off) against a
   fixture registry, the way a fake worker fills the daemon's: a pending
   registration, an approved worker with a policy that refuses work, an
   approved worker that does not allow remote edits, and one running lease.
   Checks, with the daemon's answers recorded:
     1. the list: names, platform key, reported transport (or "unknown"), the
        refusal reason and the "no input-idle signal" tag, budget use, the
        running lease's requester and short SHA;
     2. a worker that disallows remote editing has no edit button;
     3. approve and revoke post to the daemon and the list follows its answer;
     4. a registration request raises one notice, once, and the notice goes
        when the request is answered;
     5. the policy form: typed values and the focus survive a redraw (a poll that
        replaces the pool section), only the changed
        fields are sent, a request with no change sends nothing, the pending
        change, the worker's refusal reasons and the last change's origin are
        shown from what the worker reported;
     6. a pool number field with focus holds only the pool section: a change in
        another section is drawn meanwhile, and leaving the field draws the held
        section at once (claunch-i5bqz.16);
     7. the settings card (also on the Settings page) writes one field per
        change and Reset sends null. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const NOW = Date.now();
const iso = (agoSeconds) => new Date(NOW - agoSeconds * 1000).toISOString().replace(/\.\d+Z$/, "Z");
const CONFIG = {
  mode: "workstation", min_idle_seconds: 300, min_free_memory_mb: 4096, min_free_cpu_pct: 70,
  cpu_count: null, cpu_multiplier: 1, budget: { total: 4, sweep_width: 4, targeted_width: 2 },
};
const registry = {
  workers: [
    { worker_id: "w-p1", name: "build-win", status: "pending", platform_key: "windows-py3.12",
      version: "0.1", workspaces: ["claunch"], created_at: iso(30), liveness: "never", leases: [] },
    { worker_id: "w-a1", name: "lin-wsl", status: "approved", platform_key: "linux-wsl-py3.12",
      version: "0.1", transport: "relay", liveness: "online", last_heartbeat_at: iso(7),
      budget: { total: 4, sweep_width: 4, targeted_width: 2 },
      budget_use: { total: 1, sweep: 1, targeted: 0 }, remote_edit: true,
      policy_state: { mode: "workstation", eligible: false, input_idle_signal: false,
        reasons: ["idle 42s < min_idle_seconds 300"] },
      config: JSON.parse(JSON.stringify(CONFIG)), last_change: { by: "local", at: iso(600) },
      leases: ["l-1"] },
    { worker_id: "w-a2", name: "mac-lock", status: "approved", platform_key: "macos-py3.12",
      version: "0.1", transport: null, liveness: "online", last_heartbeat_at: iso(3),
      budget: { total: 2, sweep_width: 2, targeted_width: 1 },
      budget_use: { total: 0, sweep: 0, targeted: 0 }, remote_edit: false,
      policy_state: { mode: "dedicated", eligible: true, reasons: [] },
      config: { ...JSON.parse(JSON.stringify(CONFIG)), mode: "dedicated" }, leases: [] },
  ],
  leases: [
    { lease_id: "l-1", worker_id: "w-a1", state: "active", phase: "testing", issued_at: iso(95),
      job: { kind: "sweep", workspace: "claunch", commit: "abcdef0123456789", origin: { session: "s9" } } },
  ],
  setting: { values: { enabled: true, heartbeat: 15, lease_timeout: 60, worker_timeout: 60 },
    defaults: { enabled: true, heartbeat: 15, lease_timeout: 60, worker_timeout: 60 },
    limits: { heartbeat: [1, 3600], lease_timeout: [1, 86400], worker_timeout: [1, 86400] } },
};
const windowState = { holders: [] };
const calls = [];
const worker = (id) => registry.workers.find((w) => w.worker_id === id);

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (!url.pathname.startsWith("/api/")) {
    const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
    try {
      res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
        : file.endsWith(".css") ? "text/css" : "text/html");
      let body = fs.readFileSync(file);
      if (file.endsWith("app.js")) body = String(body).replace(/^boot\(\);$/m, '');
      return res.end(body);
    } catch { res.statusCode = 404; return res.end(); }
  }
  let raw = "";
  req.on("data", (c) => { raw += c; });
  req.on("end", () => {
    res.setHeader("Content-Type", "application/json");
    const body = raw ? JSON.parse(raw) : null;
    const send = (data, status = 200) => { res.statusCode = status; res.end(JSON.stringify(data)); };
    const p = url.pathname;
    let m;
    if (p === "/api/batch" || p === "/api/window/remote" || p === "/api/delayed-sweep"
        || p === "/api/window/history") return send({}, 404);
    if (p === "/api/daemon") return send({ version: "fixture", boot_id: "pool" });
    if (p === "/api/sessions") return send({ sessions: [] });
    if (p === "/api/window") return send({ holders: windowState.holders, queue: [], caps: { targeted: 2, sweep: 1 }, cores: 8 });
    if (p === "/api/window/borrows") return send({ runs: [] });
    if (p === "/api/pool/workers") return send({ workers: registry.workers, settings: { enabled: true } });
    if (p === "/api/pool/leases") return send({ jobs: [], leases: registry.leases });
    if (p === "/api/pool-setting" && req.method === "GET") return send(registry.setting);
    if (p === "/api/pool-setting" && req.method === "PUT") {
      calls.push(["setting", body]);
      for (const [k, v] of Object.entries(body)) {
        registry.setting.values[k] = v === null ? registry.setting.defaults[k] : v;
      }
      return send(registry.setting);
    }
    if ((m = p.match(/^\/api\/pool\/workers\/([^/]+)\/(approve|reject|revoke|config)$/))) {
      const rec = worker(m[1]);
      calls.push([m[2], m[1], body]);
      if (m[2] === "approve") Object.assign(rec, { status: "approved", liveness: "never" });
      if (m[2] === "revoke") rec.status = "revoked";
      if (m[2] === "reject") rec.status = "rejected";
      if (m[2] === "config") {
        rec.config_change = { change_id: "c-1", status: "pending", set: body.set, requested_at: iso(2) };
        return send({ change_id: "c-1", status: "pending" }, 202);
      }
      return send({ worker: rec });
    }
    return send({});
  });
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("dialog", (d) => d.accept());
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      window.setInterval = () => 0;
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.evaluate(() => {
      window.__notices = [];
      notify = (title, sub, opts) => { window.__notices.push({ title, sub, key: opts && opts.key }); return null; };
    });
    const T = (key, vars) => page.evaluate(([k, v]) => tx(k, v), [key, vars]);
    const refresh = async () => {
      await page.evaluate(async () => { await refreshWindow(); });
    };
    const row = (id) => page.locator(`.pool-worker[data-worker="${id}"]`);

    await page.evaluate(() => openWindowPage());
    await page.waitForSelector(".window-pool .pool-worker");

    /* 1. the list */
    const names = await page.$$eval(".window-pool .pool-name", (n) => n.map((x) => x.textContent));
    assert.deepEqual(names, ["build-win", "lin-wsl", "mac-lock"], "registration requests come first");
    const lin = await row("w-a1").innerText();
    assert.ok(lin.includes("linux-wsl-py3.12"), "the platform key is shown");
    assert.ok(lin.includes("RELAY"), "the transport the worker reported is shown");
    assert.ok(lin.includes("idle 42s < min_idle_seconds 300"), "the reason the policy refuses is shown");
    assert.ok(lin.includes(await T("pool.policy.no-idle-signal")), "no input-idle signal is shown");
    assert.ok(lin.includes("1/4"), "the budget use is shown against the budget");
    assert.ok((await row("w-a2").innerText()).includes(await T("pool.transport.unknown")),
      "a worker that never reported its route shows it as unknown");
    const lease = await page.locator(".window-pool .pool-lease").innerText();
    assert.ok(lease.includes("s9") && lease.includes("abcdef01") && lease.includes("lin-wsl"),
      "the lease names its requester, short SHA and worker");

    /* 2. no remote edit */
    assert.equal(await row("w-a2").locator('[data-pool-action="edit"]').count(), 0,
      "a worker that disallows remote edits has no edit button");
    assert.equal(await row("w-a1").locator('[data-pool-action="edit"]').count(), 1);

    /* 4. the notice, once */
    await page.evaluate(async () => { await refreshPoolRegistrations(); await refreshPoolRegistrations(); });
    let notices = await page.evaluate(() => window.__notices);
    assert.equal(notices.length, 1, "one notice for one request");
    assert.equal(notices[0].key, "pool-w-p1");
    assert.ok(notices[0].sub.includes("build-win"), "the notice names the worker");

    /* 3. approve */
    await row("w-p1").locator('[data-pool-action="approve"]').click();
    await page.waitForSelector('.pool-worker[data-worker="w-p1"].approved');
    assert.deepEqual(calls.filter((c) => c[0] === "approve").map((c) => c[1]), ["w-p1"]);
    await page.evaluate(async () => { await refreshPoolRegistrations(); });
    notices = await page.evaluate(() => window.__notices);
    assert.equal(notices.length, 1, "an answered request raises no second notice");

    /* 5. the policy form */
    await row("w-a1").locator('[data-pool-action="edit"]').click();
    await page.waitForSelector('[data-pool="w-a1|mode"]');
    await page.selectOption('[data-pool="w-a1|mode"]', "dedicated");
    await page.fill('[data-pool="w-a1|min_free_cpu_pct"]', "50");
    // The heartbeat stamps are under a minute old, so the page's clock part is
    // per second: a second later the poll replaces the whole pool section.
    await page.waitForTimeout(1100);
    await refresh();
    assert.equal(await page.inputValue('[data-pool="w-a1|min_free_cpu_pct"]'), "50", "a typed value survives a redraw");
    assert.equal(await page.evaluate(() => document.activeElement && document.activeElement.dataset.pool),
      "w-a1|min_free_cpu_pct", "the field being typed in keeps focus across the redraw");
    assert.equal(await page.inputValue('[data-pool="w-a1|mode"]'), "dedicated");
    await row("w-a1").locator('[data-pool-action="request"]').click();
    await page.waitForFunction(() => !document.querySelector('[data-pool="w-a1|mode"]'));
    const config = calls.filter((c) => c[0] === "config");
    assert.equal(config.length, 1);
    assert.deepEqual(config[0][2], { set: { mode: "dedicated", min_free_cpu_pct: 50 } },
      "only the changed fields are sent");
    assert.equal(await row("w-a1").locator(".pool-change-pending").count(), 1, "the pending request is shown");
    // The worker answered: refused.
    const rec = worker("w-a1");
    rec.config_change = null;
    rec.config_change_last = { status: "rejected", answered_at: iso(1),
      reasons: [{ code: "out_of_range", field: "min_free_cpu_pct", detail: "120 > 100" }] };
    rec.last_change = { by: "yusanghyun-d06", at: iso(5) };
    await refresh();
    const change = await row("w-a1").locator(".pool-change").innerText();
    assert.ok(change.includes("out_of_range") && change.includes("120 > 100"), "the refusal reason is shown");
    assert.ok(change.includes("yusanghyun-d06"), "the last change's origin is shown");
    // A request with no change sends nothing.
    await row("w-a1").locator('[data-pool-action="edit"]').click();
    await page.waitForSelector('[data-pool="w-a1|mode"]');
    await row("w-a1").locator('[data-pool-action="request"]').click();
    await page.waitForSelector(".window-pool .wf-warning");
    assert.equal(calls.filter((c) => c[0] === "config").length, 1, "no change: nothing is sent");
    // A cleared field that cannot be empty is an error, not "no change".
    const noChange = await T("pool.error.no-change");
    await page.fill('[data-pool="w-a1|min_idle_seconds"]', "");
    await row("w-a1").locator('[data-pool-action="request"]').click();
    await page.waitForFunction((t) => {
      const w = document.querySelector(".window-pool .wf-warning");
      return w && w.innerText !== t;
    }, noChange);
    assert.equal(calls.filter((c) => c[0] === "config").length, 1, "an empty required field sends nothing");
    await page.locator('.pool-form-foot .wf-btn.clear').click();

    /* 3. revoke */
    await row("w-a1").locator('[data-pool-action="revoke"]').click();
    await page.waitForSelector('.pool-worker[data-worker="w-a1"].revoked');
    assert.deepEqual(calls.filter((c) => c[0] === "revoke").map((c) => c[1]), ["w-a1"]);

    /* 6. the settings card */
    await page.fill("#pool-setting-heartbeat", "30");
    await page.waitForTimeout(1100);
    await refresh();
    assert.equal(await page.inputValue("#pool-setting-heartbeat"), "30", "a typed settings value survives a redraw");
    assert.equal(await page.evaluate(() => document.activeElement && document.activeElement.id),
      "pool-setting-heartbeat", "the settings field being typed in keeps focus across the redraw");
    assert.deepEqual(calls.filter((c) => c[0] === "setting"), [], "a poll while typing saves nothing");
    // What the pool registry says meanwhile waits for the field to be left;
    // the rest of the page keeps drawing.
    worker("w-a2").name = "mac-renamed";
    assert.ok(!(await page.locator("#window-view").innerText()).includes("kept-focus-grant"), "no grant is held yet");
    windowState.holders = [{ grant_id: "g-1", cls: "targeted", label: "kept-focus-grant", started: NOW / 1000 }];
    await refresh();
    assert.ok(!(await page.locator(".window-pool").innerText()).includes("mac-renamed"),
      "a poll while a pool number field has focus leaves the pool section as it is");
    assert.equal(await page.inputValue("#pool-setting-heartbeat"), "30", "the typed value is kept");
    assert.equal(await page.evaluate(() => document.activeElement && document.activeElement.id),
      "pool-setting-heartbeat", "the focus stays in the field");
    assert.ok((await page.locator("#window-view").innerText()).includes("kept-focus-grant"),
      "a change in another section is drawn while the pool field keeps focus");
    assert.equal(await page.evaluate(() => document.activeElement && document.activeElement.id),
      "pool-setting-heartbeat", "that draw did not move the focus");
    await page.press("#pool-setting-heartbeat", "Tab");
    // No poll in between: leaving the field draws the held section.
    await page.waitForFunction(() => document.querySelector(".window-pool").innerText.includes("mac-renamed"));
    await page.waitForFunction(() => document.querySelector("#pool-setting-heartbeat").value === "30");
    await page.locator("#pool-setting-enabled").uncheck();
    await page.waitForFunction(() => !document.querySelector("#pool-setting-enabled").checked);
    await page.locator(".pool-settings .sweep-batch-field").first().locator(".wf-btn").click();
    await page.waitForFunction(() => document.querySelector("#pool-setting-enabled").checked);
    assert.deepEqual(calls.filter((c) => c[0] === "setting").map((c) => c[1]),
      [{ heartbeat: 30 }, { enabled: false }, { enabled: null }], "one field per change, Reset sends null");
    const onSettings = await page.evaluate(() => !!poolSettingCard().querySelector("#pool-setting-worker_timeout"));
    assert.ok(onSettings, "the same card is built for the Settings page");

    assert.deepEqual(errors, [], "no page error");
    console.log("pool_browser ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => { console.error(err); process.exit(1); });
