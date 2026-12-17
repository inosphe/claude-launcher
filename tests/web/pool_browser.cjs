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
        change and Reset sends null; the scheduler keys (number, integer, text,
        list, platform) each save in their own type (claunch-i5bqz.15);
     8. the baselines: one row per workspace/platform with its state (requested,
        running, ready, failed), the known-failure and now-passing lists, the
        rerun button (posts once, disabled while the request is in flight and
        while asked), the recovery view of a failed baseline and the reason of
        a failed rerun (claunch-i5bqz.17);
     9. a text field in the settings card keeps its value and focus across a
        redraw while it is being typed in;
    11. the dispatch order card lists the slots in effect and the last placements
        with why each slot was taken or skipped, moves and removes a slot by
        writing the whole order, resets it, and keeps its buttons off the slot
        names at 1280 and 600 px (claunch-i5bqz.24);
    10. a number box holding text that is no number ("1e") is refused with the
        field named, in the settings card and in the policy form, and nothing is
        sent (claunch-i5bqz.17);
    13. a lease shows what it is doing (pytest progress, command, process) and
        its log, which reads on from its end while the lease runs; a worker's
        own log opens from its row; a lease that ends keeps its open panel with
        the worker's last line, and a finished lease's log opens from the
        finished list (claunch-i5bqz.26.1);
    14. the hierarchy (claunch-i5bqz.29): a worker, under it one line per workspace
        with its baseline, under that its leases. A worker that takes no work
        starts open and one that does starts folded to a summary line with its
        running leases; the lines that keep it from taking work show folded too;
        a person's fold survives redraws. The summary at the top counts what
        waits for a person and its items open and scroll to the worker's row.
        Each reason carries one sentence of what to do; a failed baseline has
        the run-again button on the worker's line, a refusal is shown on that
        line, and a pair with no record has a sentence and no button. The
        worker's process start time is shown, or said to be unknown;
    15. a person removes an ended lease record; an active lease has none;
    16. a person removes a worker record (when revoked or offline) and a baseline
        record (when its run is settled); a running or asked-for baseline cannot
        be removed, and a dispatch slot reason is shown in the page's own words
        with the daemon's text on the tooltip (claunch-7h20e). */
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
      workspaces: ["claunch", "other", "third", "gds5"], process_started_at: iso(7200),
      unassignable: [{ code: "policy",
        text: "the worker's policy refuses work now: idle 42s < min_idle_seconds 300" }],
      version: "0.1", transport: "relay", liveness: "online", last_heartbeat_at: iso(7),
      budget: { total: 4, sweep_width: 4, targeted_width: 2 },
      budget_use: { total: 1, sweep: 1, targeted: 0 }, remote_edit: true,
      policy_state: { mode: "workstation", eligible: false, input_idle_signal: false,
        reasons: ["idle 42s < min_idle_seconds 300"] },
      config: JSON.parse(JSON.stringify(CONFIG)), last_change: { by: "local", at: iso(600) },
      leases: ["l-1"] },
    { worker_id: "w-a2", name: "mac-lock", status: "approved", platform_key: "macos-py3.12",
      workspaces: ["claunch"],
      version: "0.1", transport: null, liveness: "online", last_heartbeat_at: iso(3),
      budget: { total: 2, sweep_width: 2, targeted_width: 1 },
      budget_use: { total: 0, sweep: 0, targeted: 0 }, remote_edit: false,
      policy_state: { mode: "dedicated", eligible: true, reasons: [] },
      config: { ...JSON.parse(JSON.stringify(CONFIG)), mode: "dedicated" },
      unassignable: [{ code: "baseline", workspace: "claunch",
        text: "the baseline of claunch on macos-py3.12 failed: invalid peer certificate: UnknownIssuer" }],
      leases: [] },
    // The worker of the user's report: online, nothing wrong with its policy, kept
    // out of assignment by a failed baseline and by a workspace with no record.
    { worker_id: "w-a3", name: "horde-win", status: "approved", platform_key: "windows-py3.14",
      workspaces: ["claunch", "gds6"], process_started_at: iso(300),
      version: "0.1", transport: "relay", liveness: "online", last_heartbeat_at: iso(2),
      budget: { total: 2, sweep_width: 2, targeted_width: 1 },
      budget_use: { total: 0, sweep: 0, targeted: 0 }, remote_edit: true,
      policy_state: { mode: "dedicated", eligible: true, reasons: [] },
      config: { ...JSON.parse(JSON.stringify(CONFIG)), mode: "dedicated" },
      unassignable: [
        { code: "baseline", workspace: "claunch",
          text: "the baseline of claunch on windows-py3.14 failed: stalled in fetching: no phase report or output for 1805s (limit 1800s), 2 attempt(s)" },
        { code: "baseline", workspace: "gds6", text: "no baseline of gds6 on windows-py3.14 yet" }],
      leases: [] },
    // Takes work: its rows start folded to the summary line.
    { worker_id: "w-a4", name: "quiet-lin", status: "approved", platform_key: "linux-py3.12",
      workspaces: ["claunch"], version: "0.1", transport: "lan", liveness: "online", last_heartbeat_at: iso(4),
      budget: { total: 2, sweep_width: 2, targeted_width: 1 },
      budget_use: { total: 1, sweep: 0, targeted: 1 }, remote_edit: true,
      policy_state: { mode: "dedicated", eligible: true, reasons: [] },
      config: { ...JSON.parse(JSON.stringify(CONFIG)), mode: "dedicated" },
      unassignable: [], leases: ["l-q"] },
  ],
  leases: [
    { lease_id: "l-1", worker_id: "w-a1", state: "active", phase: "testing", issued_at: iso(95),
      last_progress_at: iso(7200), last_output_at: iso(4), proc_alive: true, activity_at: iso(2),
      activity: { phase_age: 60, command: "python -m pytest -q tests/test_pool.py", pid: 4242,
        pytest: { percent: 40, total: 300 } },
      job: { kind: "sweep", workspace: "claunch", commit: "abcdef0123456789", origin: { session: "s9" } } },
    { lease_id: "l-q", worker_id: "w-a4", state: "active", phase: "testing", issued_at: iso(50),
      last_progress_at: iso(5),
      job: { kind: "targeted", workspace: "claunch", commit: "1111111122222222", origin: { session: "s3" } } },
  ],
  // (leases continue below)
  // A job no worker took yet (claunch-i5bqz.22): the "run here" path.
  waiting: [
    { job_id: "g9.1", kind: "targeted", workspace: "claunch", commit: "0123456789abcdef",
      origin: { session: "s7" }, offered_at: iso(40) },
  ],
  setting: {
    values: { enabled: true, heartbeat: 15, lease_timeout: 60, lease_limit: 10800, worker_timeout: 60,
      schedule: true, dispatch_order: [], max_attempts: 3, claim_timeout: 900,
      remotes: {}, push_protected: ["master"], push_timeout: 120, require_platform: {},
      stall_timeout: 1800, stall_timeout_testing: 7200, baseline_retry_interval: 300 },
    defaults: { enabled: true, heartbeat: 15, lease_timeout: 60, lease_limit: 10800, worker_timeout: 60,
      schedule: true, dispatch_order: [], max_attempts: 3, claim_timeout: 900,
      remotes: {}, push_protected: ["master"], push_timeout: 120, require_platform: {},
      stall_timeout: 1800, stall_timeout_testing: 7200, baseline_retry_interval: 300 },
    limits: { heartbeat: [1, 3600], lease_timeout: [1, 86400], lease_limit: [60, 604800], worker_timeout: [1, 86400],
      max_attempts: [1, 20], claim_timeout: [1, 86400], push_timeout: [1, 3600],
      stall_timeout: [60, 604800], stall_timeout_testing: [60, 604800], baseline_retry_interval: [1, 86400] },
    kinds: { enabled: "bool", heartbeat: "number", lease_timeout: "number", lease_limit: "number", worker_timeout: "number",
      schedule: "bool", dispatch_order: "order", max_attempts: "int", claim_timeout: "number",
      remotes: "remotes", push_protected: "list", push_timeout: "number", require_platform: "platform",
      stall_timeout: "number", stall_timeout_testing: "number", baseline_retry_interval: "number" },
  },
  // The dispatch order (claunch-i5bqz.24): slots in effect and the last placements.
  dispatch: {
    order: [],
    slots: [
      { slot: "local", name: "local" },
      { slot: "w-a1", name: "lin-wsl", registered: true,
        unassignable: [{ code: "policy", text: "the worker's policy refuses work now: busy hours" }] },
      { slot: "w-gone", name: null, registered: false, unassignable: [] },
    ],
    decisions: [
      { at: NOW / 1000 - 20, grant_id: "g1", cls: "targeted", kind: "targeted", label: "pytest t",
        slot: "w-a1",
        slots: [
          { slot: "local", name: "local", code: "full", taken: false, why: "the local window cannot grant it now" },
          { slot: "w-a3", name: "horde-win", code: "baseline", taken: false,
            why: "the baseline of claunch on windows-py3.14 failed: stalled in fetching" },
          { slot: "w-a1", name: "lin-wsl", code: "free", taken: true, why: "the worker has room" },
          { slot: "w-gone", name: "w-gone", code: "later", taken: false, why: "an earlier slot took it" },
        ] },
    ],
  },
  baselines: [
    { workspace: "claunch", platform: "linux-wsl-py3.12", state: "ready", commit: "1234567890abcdef",
      finished_at: iso(300), failures: [{ nodeid: "tests/test_a.py::test_known", kind: "assertion" }],
      now_passing: [{ nodeid: "tests/test_b.py::test_fixed" }], behind: { tip: "f".repeat(40), commits: 3, seconds: 90 },
      rerun: null },
    { workspace: "claunch", platform: "macos-py3.12", state: "failed", commit: null,
      reason: "invalid peer certificate: UnknownIssuer", failures: [], now_passing: [], behind: null, rerun: null },
    // Running, one attempt, no reason and no next attempt: nothing ended, so no attempt sentence.
    { workspace: "gds5", platform: "linux-wsl-py3.12", state: "running", commit: "abcdef1234567890",
      attempts: 1, reason: null, retry_after: null,
      failures: [], now_passing: [], behind: null, rerun: null },
    // Running on a platform whose only worker is not online: nothing carries it on.
    { workspace: "claunch", platform: "windows-py3.13", state: "running", commit: null,
      attempts: 1, reason: null, retry_after: null,
      failures: [], now_passing: [], behind: null, rerun: null },
    { workspace: "claunch", platform: "windows-py3.14", state: "failed", commit: null,
      reason: "stalled in fetching: no phase report or output for 1805s (limit 1800s), 2 attempt(s)",
      failures: [], now_passing: [], behind: null, rerun: null },
    { workspace: "claunch", platform: "linux-py3.12", state: "ready", commit: "5555555566666666",
      failures: [], now_passing: [], behind: null, rerun: null },
    { workspace: "claunch", platform: "windows-py3.12", state: "failed", commit: null,
      reason: "worker went away", failures: [], now_passing: [], behind: null, rerun: null },
    // The daemon's view() has no "none": a pair never run is the run it was asked for.
    { workspace: "other", platform: "linux-wsl-py3.12", state: "requested", commit: null,
      attempts: 1, retry_after: new Date(NOW + 300000).toISOString().replace(/\.\d+Z$/, "Z"),
      reason: "stalled in fetching: no phase report or output for 1805s (limit 1800s), the worker still beats",
      failures: [], now_passing: [], behind: null, rerun: null },
    { workspace: "third", platform: "linux-wsl-py3.12", state: "ready", commit: "0a1b2c3d4e5f6789",
      failures: [], now_passing: [], behind: null,
      rerun: { state: "failed", requested_at: iso(60), by: "person", reason: "worker lost mid-run" } },
  ],
};
registry.dispatchAll = registry.dispatch.slots.slice();
// The logs the daemon holds (claunch-i5bqz.26.1): a lease's phases and a worker's own.
const logs = {
  lease: { "l-1": { setup: "$ uv sync\nResolved 12 packages\n", testing: "collected 300 items\n....  [ 40%]\n" } },
  worker: { "w-a1": "claunch.worker INFO registered with home-daemon\n" },
};
const LOG_PHASES = ["fetching", "checkout", "setup", "testing", "reporting"];
const chunkOf = (text, offset) => {
  const buf = Buffer.from(text || "");
  const end = buf.length;
  const start = offset === null ? 0 : Math.min(offset, end);
  return { text: buf.subarray(start, end).toString(), start, end, size: end, dropped: 0 };
};
const windowState = { holders: [], queue: [] };
const calls = [];
let rerunHold = null; // {promise, release}: the next rerun answer waits for release()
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
    if (p === "/api/window") return send({ holders: windowState.holders, queue: windowState.queue, caps: { targeted: 2, sweep: 1 }, cores: 8 });
    if (p === "/api/window/borrows") return send({ runs: [] });
    if (p === "/api/pool/workers") return send({ workers: registry.workers, settings: { enabled: true } });
    if (p === "/api/pool/leases") return send({ jobs: registry.waiting, leases: registry.leases });
    if (p === "/api/pool/baselines") return send({ baselines: registry.baselines });
    if ((m = p.match(/^\/api\/pool\/baselines\/([^/]+)\/([^/]+)$/)) && req.method === "DELETE") {
      const ws = decodeURIComponent(m[1]);
      const platform = decodeURIComponent(m[2]);
      calls.push(["baseline-delete", ws, platform]);
      const idx = registry.baselines.findIndex((x) => x.workspace === ws && x.platform === platform);
      if (idx < 0) return send({ error: "unknown_baseline", code: "unknown_baseline" }, 404);
      const b = registry.baselines[idx];
      if (b.state === "running" || b.state === "requested"
          || (b.rerun && (b.rerun.state === "running" || b.rerun.state === "requested"))) {
        return send({ error: "a baseline is running and cannot be removed", code: "baseline_running" }, 409);
      }
      registry.baselines.splice(idx, 1);
      return send({ deleted: true, workspace: ws, platform });
    }
    if ((m = p.match(/^\/api\/pool\/workers\/([^/]+)$/)) && req.method === "DELETE") {
      const wid = decodeURIComponent(m[1]);
      calls.push(["worker-remove", wid]);
      const rec = worker(wid);
      if (!rec) return send({ error: "no such worker", code: "unknown_worker" }, 404);
      if (rec.status === "approved" && rec.liveness === "online") {
        return send({ error: "the worker is online", code: "worker_online" }, 409);
      }
      const active = registry.leases.filter((x) => x.worker_id === wid && x.state === "active");
      if (active.length || (rec.leases || []).length) {
        return send({ error: "the worker has active leases", code: "worker_busy" }, 409);
      }
      registry.workers.splice(registry.workers.indexOf(rec), 1);
      return send({ worker_id: wid, removed: true });
    }
    if ((m = p.match(/^\/api\/pool\/leases\/([^/]+)$/)) && req.method === "DELETE") {
      const lid = decodeURIComponent(m[1]);
      calls.push(["lease-remove", lid]);
      const idx = registry.leases.findIndex((x) => x.lease_id === lid);
      if (idx < 0) return send({ error: "no such lease", code: "unknown_lease" }, 404);
      if (registry.leases[idx].state === "active") {
        return send({ error: "the lease is active and cannot be removed", code: "lease_active" }, 409);
      }
      registry.leases.splice(idx, 1);
      return send({ lease_id: lid, removed: true });
    }
    if (p === "/api/pool/dispatch") return send(registry.dispatch);
    if ((m = p.match(/^\/api\/pool\/leases\/([^/]+)\/log$/)) && req.method === "GET") {
      const lid = decodeURIComponent(m[1]);
      const lease = registry.leases.find((x) => x.lease_id === lid) || {};
      const own = logs.lease[lid] || {};
      const phase = url.searchParams.get("phase");
      const offset = url.searchParams.has("offset") ? Number(url.searchParams.get("offset")) : null;
      calls.push(["lease-log", lid, phase, offset]);
      const phases = LOG_PHASES.filter((x) => x in own).map((x) => ({ phase: x, size: Buffer.byteLength(own[x]), dropped: 0 }));
      const out = { lease_id: lid, state: lease.state, phase: lease.phase, phases };
      if (phase) out.chunk = { phase, ...chunkOf(own[phase], offset) };
      else out.tails = phases.map((x) => ({ phase: x.phase, ...chunkOf(own[x.phase], null) }));
      return send(out);
    }
    if ((m = p.match(/^\/api\/pool\/workers\/([^/]+)\/log$/)) && req.method === "GET") {
      const wid = decodeURIComponent(m[1]);
      const offset = url.searchParams.has("offset") ? Number(url.searchParams.get("offset")) : null;
      calls.push(["worker-log", wid, offset]);
      return send({ worker_id: wid, chunk: chunkOf(logs.worker[wid], offset) });
    }
    if ((m = p.match(/^\/api\/pool\/baselines\/([^/]+)\/([^/]+)\/rerun$/)) && req.method === "POST") {
      calls.push(["rerun", decodeURIComponent(m[1]), decodeURIComponent(m[2])]);
      const b = registry.baselines.find((x) => x.workspace === decodeURIComponent(m[1]) && x.platform === decodeURIComponent(m[2]));
      if (!b) return send({ error: "unknown_baseline" }, 404);
      if (b.refuse) return send({ error: b.refuse, code: "already_running" }, 409);
      const hold = rerunHold;
      rerunHold = null;
      return (hold ? hold.promise : Promise.resolve()).then(() => {
        b.rerun = { state: "requested", requested_at: iso(1), by: "person" };
        send({ rerun: b.rerun }, 202);
      });
    }
    if (p === "/api/pool-setting" && req.method === "GET") return send(registry.setting);
    if (p === "/api/pool-setting" && req.method === "PUT") {
      calls.push(["setting", body]);
      for (const [k, v] of Object.entries(body)) {
        registry.setting.values[k] = v === null ? registry.setting.defaults[k] : v;
        if (k === "dispatch_order") {
          const slots = registry.dispatchAll;
          const ids = v === null ? ["local", "w-a1", "w-gone"] : v;
          registry.dispatch.order = v === null ? [] : v;
          registry.dispatch.slots = ids.map((id) => slots.find((x) => x.slot === id));
        }
      }
      return send(registry.setting);
    }
    // A person stops a lease or a waiting job (claunch-i5bqz.22, docs 4.5a).
    if ((m = p.match(/^\/api\/pool\/leases\/([^/]+)\/(return|skip|reject)$/)) && req.method === "POST") {
      calls.push([m[2], m[1], body]);
      const lease = registry.leases.find((x) => x.lease_id === m[1]);
      const before = lease.state;
      lease.state = m[2] === "return" ? "released" : "cancelled";
      if (m[2] === "return") registry.leases.push({ ...lease, lease_id: "l-1b", state: "active", phase: "fetching", issued_at: iso(1) });
      const owner = worker(lease.worker_id);
      if (owner) {
        owner.leases = m[2] === "return" ? [...(owner.leases || []), "l-1b"]
          : (owner.leases || []).filter((id) => id !== lease.lease_id);
      }
      return send({ action: m[2], lease: { ...lease, audit: { action: m[2], by: "user:fixture", at: iso(1), reason: null } },
        job: { job_id: "x", state: m[2] === "return" ? "queued" : "withdrawn" } });
    }
    if ((m = p.match(/^\/api\/pool\/jobs\/([^/]+)\/skip$/)) && req.method === "POST") {
      calls.push(["job-skip", m[1], body]);
      registry.waiting = registry.waiting.filter((j) => j.job_id !== m[1]);
      return send({ action: "skip", job: { job_id: m[1], state: "withdrawn" } });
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
    const names = await page.$$eval(".window-pool .pool-worker-head .pool-name", (n) => n.map((x) => x.textContent));
    assert.deepEqual(names, ["build-win", "horde-win", "lin-wsl", "mac-lock", "quiet-lin"],
      "registration requests come first");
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

    /* 13. what the lease is doing, and the logs while they run (claunch-i5bqz.26.1) */
    assert.ok(lease.includes(await T("pool.lease.activity.pytest-total", { percent: 40, total: 300 })),
      "the lease shows pytest's progress from the worker's activity");
    assert.ok(lease.includes("python -m pytest -q tests/test_pool.py"), "and the command it runs");
    assert.ok(lease.includes(await T("pool.lease.activity.pid", { pid: 4242 })), "and its process");
    const leasePanel = '[data-pool-log-panel="lease:l-1"] .pool-log-text';
    const panelHas = (sel, text) => page.waitForFunction(([s, t]) => {
      const n = document.querySelector(s);
      return !!n && n.textContent.includes(t);
    }, [sel, text]);
    // After refresh() the page is settled (refreshWindow awaits the log reads,
    // then renders), so what a refresh should show is asserted without a wait:
    // a wait that never ends is a timeout, and a timeout is skipped, not failed
    // (test_web_topology.timeout_skip).
    const shows = async (sel, text, why) => {
      const n = page.locator(sel);
      assert.equal(await n.count(), 1, `${why}: ${sel} is on the page`);
      assert.ok((await n.textContent()).includes(text), `${why}: ${sel} shows ${JSON.stringify(text)}`);
    };
    const button = async (sel, why) => {
      assert.equal(await page.locator(sel).count(), 1, `${why}: ${sel} is on the page`);
      return page.locator(sel);
    };
    await (await button('.window-pool .pool-lease [data-pool-log="lease:l-1"]', "a running lease has a log button")).click();
    await panelHas(leasePanel, "[ 40%]");
    assert.equal(await page.locator('[data-pool-log-panel="lease:l-1"] [data-pool-log-phase]').count(), 2,
      "the panel offers the phases that have output");
    logs.lease["l-1"].testing += "....  [ 80%]\n";
    await refresh();
    await shows(leasePanel, "[ 80%]", "the open log of a running lease reads on at each poll");
    const followed = await page.locator(leasePanel).textContent();
    assert.equal(followed.split("[ 40%]").length - 1, 1, "the log reads on from its end, not again from the start");
    assert.ok(calls.some((c) => c[0] === "lease-log" && c[2] === "testing" && c[3] > 0),
      "a running lease's log is read on from an offset");
    await (await button('[data-pool-log-panel="lease:l-1"] [data-pool-log-phase="setup"]', "the panel has a tab for the setup phase")).click();
    await panelHas(leasePanel, "Resolved 12 packages");
    assert.equal(await row("w-a1").locator('[data-pool-log="worker:w-a1"]').count(), 1, "a worker has a log button");
    await row("w-a1").locator('[data-pool-log="worker:w-a1"]').click();
    await panelHas('[data-pool-log-panel="worker:w-a1"] .pool-log-text', "registered with home-daemon");
    logs.worker["w-a1"] += "claunch.worker WARNING heartbeat failed\n";
    await refresh();
    await shows('[data-pool-log-panel="worker:w-a1"] .pool-log-text', "heartbeat failed",
      "an online worker's open log reads on at each poll");
    await row("w-a1").locator('[data-pool-log="worker:w-a1"]').click();
    await page.waitForFunction(() => !document.querySelector('[data-pool-log-panel="worker:w-a1"]'));
    // A lease ends while its log is open: the panel stays, with what the
    // worker sent last, until a person closes it.
    registry.leases.push({ lease_id: "l-9", worker_id: "w-a1", state: "active", phase: "testing",
      issued_at: iso(300), last_progress_at: iso(3),
      job: { kind: "targeted", workspace: "claunch", commit: "9999999999999999", origin: { session: "s5" } } });
    logs.lease["l-9"] = { testing: "collected 2 items\n.  [ 50%]\n" };
    await refresh();
    await (await button('.window-pool .pool-lease [data-pool-log="lease:l-9"]', "the new lease has a log button")).click();
    const endPanel = '[data-pool-log-panel="lease:l-9"] .pool-log-text';
    await panelHas(endPanel, "[ 50%]");
    logs.lease["l-9"].testing += "F  [100%]\nFAILED tests/test_x.py::test_y - AssertionError\n";
    logs.lease["l-9"].reporting = "[outcome failed, 1 failure]\n";
    Object.assign(registry.leases.find((x) => x.lease_id === "l-9"),
      { state: "done", phase: "reporting", ended_at: iso(1) });
    await refresh();
    assert.equal(await page.locator('.window-pool .pool-ended[data-lease="l-9"] [data-pool-log-panel="lease:l-9"]').count(), 1,
      "a lease that ended keeps its open log panel, now in the finished list");
    await shows(endPanel, "[outcome failed, 1 failure]", "the poll after the lease ended reads what its worker sent last");
    await refresh();
    await shows(endPanel, "[outcome failed, 1 failure]", "and the panel still shows it after another poll");
    await (await button('[data-pool-log-panel="lease:l-9"] [data-pool-log-phase="testing"]', "the finished lease's panel keeps its phase tabs")).click();
    await panelHas(endPanel, "FAILED tests/test_x.py::test_y");
    await page.locator('.window-pool .pool-ended[data-lease="l-9"] [data-pool-log="lease:l-9"]').click();
    await page.waitForFunction(() => !document.querySelector('[data-pool-log-panel="lease:l-9"]'));
    // A lease that ended before the page opened its log: opened from its row.
    registry.leases.push({ lease_id: "l-0", worker_id: "w-a2", state: "expired", phase: "setup",
      issued_at: iso(5000), ended_at: iso(4000), end_reason: "no heartbeat",
      job: { kind: "sweep", workspace: "claunch", commit: "0000000011111111", origin: { session: "s4" } } });
    logs.lease["l-0"] = { setup: "$ uv sync\nerror: network unreachable\n" };
    await refresh();
    assert.ok((await page.locator(".window-pool").innerText()).includes(await T("pool.leases.ended.note", { n: 10 })),
      "the finished list says how many it shows and where older logs are read");
    await (await button('.window-pool .pool-ended[data-lease="l-0"] [data-pool-log="lease:l-0"]',
      "a lease that ended before the page opened its log has a log button in the finished list")).click();
    await panelHas('[data-pool-log-panel="lease:l-0"] .pool-log-text', "network unreachable");

    /* 15. a person removes an ended lease record; an active lease has no remove button */
    assert.equal(await page.locator(".window-pool .pool-lease [data-pool-lease-remove]").count(), 0,
      "an active lease has no remove button");
    const endedRemove = await button(
      '.window-pool .pool-ended[data-lease="l-9"] [data-pool-lease-remove]',
      "an ended lease has a remove button in the finished list");
    await endedRemove.click();
    await page.waitForFunction(() => !document.querySelector('.pool-ended[data-lease="l-9"]'));
    assert.deepEqual(calls.filter((c) => c[0] === "lease-remove").map((c) => c[1]), ["l-9"],
      "remove deletes that ended lease record once");

    /* 2. no remote edit */
    assert.equal(await row("w-a2").locator('[data-pool-action="edit"]').count(), 0,
      "a worker that disallows remote edits has no edit button");
    assert.equal(await row("w-a1").locator('[data-pool-action="edit"]').count(), 1);

    /* 14a. the hierarchy: the summary, what starts open, folding that survives redraws */
    const summary = page.locator("[data-pool-actions]");
    const kinds = await summary.locator("[data-pool-action-kind]").evaluateAll(
      (n) => n.map((x) => x.dataset.poolActionKind).sort());
    assert.deepEqual(kinds, ["failed", "failed", "failed", "pending", "stalled", "stuck", "stuck", "stuck"],
      "the summary counts a registration, three online workers kept out of assignment, three failed baselines and a running one nothing carries on");
    assert.equal(await summary.locator(".window-count").innerText(), "8");
    // The reason is a phrase, not the daemon's code, and a running baseline with a worker is not an item.
    const stuckTexts = await summary.locator('[data-pool-action-kind="stuck"]').evaluateAll((n) => n.map((x) => x.innerText));
    assert.ok(stuckTexts.every((t) => !/\((offline|policy|platform|workspace|baseline)\)/.test(t)),
      "no summary item prints a bare reason code: " + stuckTexts.join(" | "));
    assert.ok(stuckTexts.some((t) => t.includes("horde-win")), "the item of the worker of the report is there");
    assert.equal(await summary.locator('[data-pool-action-kind="stalled"]').innerText().then((t) => t.includes("windows-py3.13")), true,
      "the running baseline of the platform with no online worker stays an item");
    assert.equal(await summary.locator('[data-pool-action-kind="stalled"]').count(), 1,
      "the running baseline that an online worker carries on (gds5 on linux-wsl) is not one");
    const attemptSentence = await T("pool.baselines.attempt", { n: 1, reason: "-", next: "-" });
    assert.equal((await row("w-a1").innerText()).includes(attemptSentence), false,
      "a running baseline with no reason and no next attempt has no attempt sentence");
    assert.deepEqual(
      await summary.locator('[data-pool-action-kind="failed"]').evaluateAll((n) => n.map((x) => x.dataset.poolJump).sort()),
      ["unbound", "w-a2", "w-a3"], "a failed baseline opens the row of the worker that serves it, else the unbound group");
    assert.equal(await summary.evaluate((n) => !!(n.compareDocumentPosition(document.querySelector(".pool-worker"))
      & Node.DOCUMENT_POSITION_FOLLOWING)), true, "the summary stands above the worker rows");
    assert.equal(await page.locator(".pool-unbound .pool-baseline[data-baseline=\"claunch/windows-py3.12\"]").count(), 1,
      "a baseline no approved worker serves is kept in its own group");
    await summary.locator('[data-pool-action-kind="failed"][data-pool-jump="unbound"]').click();
    assert.equal(await page.locator(".pool-unbound.pool-jumped").count(), 1, "the unbound item moves to its group");
    // Which rows start open: a worker that takes no work does, one that does is folded to its summary line.
    const tree = (id) => row(id).locator(".pool-tree");
    assert.equal(await tree("w-a1").evaluate((n) => n.classList.contains("open")), true, "a worker kept out by its policy starts open");
    assert.equal(await tree("w-a3").evaluate((n) => n.classList.contains("open")), true, "a worker kept out by a baseline starts open");
    assert.equal(await tree("w-a4").evaluate((n) => n.classList.contains("open")), false, "a worker that takes work starts folded");
    assert.ok((await tree("w-a4").innerText()).includes(await T("pool.tree.summary", { workspaces: 1, leases: 1 })),
      "the folded worker's line counts its running leases");
    assert.equal(await row("w-a4").locator(".pool-lease").count(), 0, "its lease row is folded away");
    assert.equal(await row("w-a4").locator('.pool-baseline[data-baseline="claunch/linux-py3.12"]').count(), 0,
      "so is its ready baseline");
    await row("w-a4").locator("[data-pool-fold]").click();
    assert.equal(await row("w-a4").locator(".pool-lease").count(), 1, "unfolded, the lease row is under its worker");
    assert.equal(await row("w-a4").locator('.pool-baseline[data-baseline="claunch/linux-py3.12"]').count(), 1,
      "and the baseline line of its workspace");
    await page.waitForTimeout(1100);
    await refresh();
    assert.equal(await row("w-a4").locator(".pool-lease").count(), 1, "an unfolded worker stays unfolded across a redraw");
    assert.equal(await row("w-a4").locator("[data-pool-fold]").getAttribute("aria-expanded"), "true");
    // A worker folded by a person still shows what keeps it from taking work.
    await row("w-a1").locator("[data-pool-fold]").click();
    assert.equal(await row("w-a1").locator(".pool-lease").count(), 0, "a folded worker hides its leases");
    assert.equal(await row("w-a1").locator('.pool-baseline[data-baseline="claunch/linux-wsl-py3.12"]').count(), 0,
      "and its ready baseline");
    assert.equal(await row("w-a1").locator('.pool-baseline[data-baseline="other/linux-wsl-py3.12"]').count(), 1,
      "but not the baseline that is asked for and keeps it from taking work");
    assert.equal(await row("w-a1").locator('.pool-baseline[data-baseline="gds5/linux-wsl-py3.12"]').count(), 1);
    // The summary item of a folded worker unfolds its row and moves to it.
    await summary.locator('[data-pool-jump="w-a1"]').click();
    assert.equal(await row("w-a1").evaluate((n) => n.classList.contains("pool-jumped")), true);
    assert.equal(await tree("w-a1").evaluate((n) => n.classList.contains("open")), true, "the item unfolds the worker");
    assert.equal(await row("w-a1").locator(".pool-lease").count(), 1, "and its leases show again");
    assert.equal(await row("w-a1").evaluate((n) => { const t = n.getBoundingClientRect().top; return t > -8 && t < innerHeight; }),
      true, "and the row is scrolled into view");
    await row("w-a4").locator("[data-pool-fold]").click();
    assert.equal(await tree("w-a4").evaluate((n) => n.classList.contains("open")), false, "a person can fold it again");
    // A pair with no baseline record is information, not something to do: a worker kept out only by
    // such pairs is not counted, and the line is not drawn as a warning.
    const keptReasons = worker("w-a3").unassignable;
    worker("w-a3").unassignable = keptReasons.filter((u) => u.workspace === "gds6");
    await page.waitForTimeout(1100);
    await refresh();
    assert.deepEqual(
      await summary.locator("[data-pool-action-kind]").evaluateAll((n) => n.map((x) => x.dataset.poolActionKind).sort()),
      ["failed", "failed", "failed", "pending", "stalled", "stuck", "stuck"],
      "a worker whose only reason is a pair with no record is not in the summary");
    assert.equal(await row("w-a3").locator('.pool-baseline.none[data-baseline="gds6/windows-py3.14"] .wf-warning').count(), 0,
      "a pair with no record is not a warning");
    assert.equal(await row("w-a3").locator('.pool-baseline.none[data-baseline="gds6/windows-py3.14"] .wf-note').count(), 1);
    worker("w-a3").unassignable = keptReasons;
    await page.waitForTimeout(1100);
    await refresh();
    assert.equal(await summary.locator('[data-pool-action-kind="stuck"]').count(), 3, "and counted again with the failed baseline's reason");
    // The dispatch card points at the worker row for a reason that row holds the action for.
    const toWorker = page.locator("[data-dispatch-to-worker]");
    assert.equal(await page.locator('.pool-dispatch-slot[data-slot="w-a1"] [data-dispatch-to-worker="w-a1"]').count(), 1,
      "a gated slot of the dispatch card has a pointer to the worker row");
    assert.equal(await page.locator('.pool-dispatch-why li[data-code="baseline"] [data-dispatch-to-worker="w-a3"]').count(), 1,
      "so has a placement's reason that ends at the failed baseline");
    assert.equal(await page.locator('.pool-dispatch-why li[data-code="free"] [data-dispatch-to-worker]').count(), 0,
      "a slot that took the request has none");
    await page.locator('.pool-dispatch-why [data-dispatch-to-worker="w-a3"]').click();
    assert.equal(await page.locator('.pool-worker[data-worker="w-a3"].pool-jumped').count(), 1, "the pointer moves to the worker row");
    // The worker's process start: a value, then a restart's new value; a worker without the field says so.
    assert.equal(await row("w-a1").locator("[data-pool-started]").getAttribute("data-pool-started"), worker("w-a1").process_started_at);
    assert.ok(!(await row("w-a1").locator(".pool-started").innerText()).includes(await T("pool.fact.started-unknown")));
    assert.equal(await row("w-a2").locator(".pool-started").innerText(), await T("pool.fact.started-unknown"),
      "a worker that sent no start time says it is unknown");
    const restarted = iso(5);
    worker("w-a3").process_started_at = restarted;
    await refresh();
    assert.equal(await row("w-a3").locator("[data-pool-started]").getAttribute("data-pool-started"), restarted,
      "a restart shows as a new start time");
    // Every reason has its own sentence.
    assert.equal(await row("w-a1").locator('[data-action-hint="policy"]').innerText(),
      await T("pool.blocker.policy", { name: "lin-wsl" }), "a policy refusal says what to do");
    assert.ok(!(await page.locator(".window-pool").innerText()).includes("from the pool page"),
      "no sentence names a place and leaves the action out");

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
    assert.equal(await page.locator('.pool-unbound .pool-baseline[data-baseline="claunch/windows-py3.12"]').count(), 0,
      "an approved worker takes its baseline out of the unbound group");
    assert.equal(await row("w-p1").locator('.pool-baseline.failed[data-baseline="claunch/windows-py3.12"]').count(), 1,
      "the failed baseline of its platform is on its row, folded or not");
    await page.evaluate(async () => { await refreshPoolRegistrations(); });
    notices = await page.evaluate(() => window.__notices);
    assert.equal(notices.length, 1, "an answered request raises no second notice");

    /* 5. the policy form */
    await row("w-a1").locator('[data-pool-action="edit"]').click();
    await page.waitForSelector('[data-pool="w-a1|mode"]');
    await page.selectOption('[data-pool="w-a1|mode"]', "dedicated");
    // A worker that reports no uv_system_certs reads as off; ticking it is a change.
    assert.equal(await page.isChecked('[data-pool="w-a1|uv_system_certs"]'), false);
    await page.check('[data-pool="w-a1|uv_system_certs"]');
    // claunch-i5bqz.38: one worker-wide box; a worker that reports nothing reads as off.
    assert.equal(await row("w-a1").locator('[data-pool^="w-a1|allow_commands"]').count(), 1);
    assert.equal(await page.isChecked('[data-pool="w-a1|allow_commands"]'), false);
    await page.check('[data-pool="w-a1|allow_commands"]');
    await page.fill('[data-pool="w-a1|min_free_cpu_pct"]', "50");
    // The heartbeat stamps are under a minute old, so the page's clock part is
    // per second: a second later the poll replaces the whole pool section.
    await page.waitForTimeout(1100);
    await refresh();
    assert.equal(await page.inputValue('[data-pool="w-a1|min_free_cpu_pct"]'), "50", "a typed value survives a redraw");
    assert.equal(await page.evaluate(() => document.activeElement && document.activeElement.dataset.pool),
      "w-a1|min_free_cpu_pct", "the field being typed in keeps focus across the redraw");
    assert.equal(await page.inputValue('[data-pool="w-a1|mode"]'), "dedicated");
    assert.equal(await page.isChecked('[data-pool="w-a1|uv_system_certs"]'), true, "a ticked box survives a redraw");
    assert.equal(await page.isChecked('[data-pool="w-a1|allow_commands"]'), true,
      "a ticked commands box survives a redraw");
    await row("w-a1").locator('[data-pool-action="request"]').click();
    await page.waitForFunction(() => !document.querySelector('[data-pool="w-a1|mode"]'));
    const config = calls.filter((c) => c[0] === "config");
    assert.equal(config.length, 1);
    assert.deepEqual(config[0][2], { set: { mode: "dedicated", min_free_cpu_pct: 50, uv_system_certs: true,
      allow_commands: true } },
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
    // A clearable field holding text that is no number reads as "" in the box: it
    // is an error, not "derived from the machine" (null).
    await page.fill('[data-pool="w-a1|min_idle_seconds"]', "300");
    const budgetBefore = await page.inputValue('[data-pool="w-a1|budget.total"]');
    await page.click('[data-pool="w-a1|budget.total"]');
    await page.keyboard.press("Control+A");
    await page.keyboard.type("1e");
    assert.equal(await page.evaluate(() => document.querySelector('[data-pool="w-a1|budget.total"]').validity.badInput), true);
    // A poll while the box has focus keeps the pool section as it is: the text, the
    // flag and the refusal on Save all survive it.
    await page.waitForTimeout(1100);
    await refresh();
    assert.equal(await page.evaluate(() => document.querySelector('[data-pool="w-a1|budget.total"]').validity.badInput), true,
      "a poll while a number box holds no number keeps its text");
    assert.equal(await page.evaluate(() => poolBadInput.size), 1, "a poll keeps the bad-input flag");
    await row("w-a1").locator('[data-pool-action="request"]').click();
    const budgetLabel = await page.evaluate(() => poolFieldLabel("budget.total"));
    const notNumberMsg = await T("pool.error.not-a-number", { field: budgetLabel });
    await page.waitForFunction((t) => {
      const w = document.querySelector(".window-pool .wf-warning");
      return w && w.innerText === t;
    }, notNumberMsg);
    assert.equal(calls.filter((c) => c[0] === "config").length, 1, "a clearable field holding no number sends nothing");
    // The refusal redraws the form: the box is back at its current value and the
    // bad-input flag is gone, so the next Save is judged on what the box shows.
    assert.equal(await page.inputValue('[data-pool="w-a1|budget.total"]'),
      budgetBefore, "a refused number box returns to its current value");
    assert.equal(await page.evaluate(() => poolBadInput.size), 0, "the redraw clears the bad-input flag");
    await row("w-a1").locator('[data-pool-action="request"]').click();
    await page.waitForFunction((t) => {
      const w = document.querySelector(".window-pool .wf-warning");
      return w && w.innerText !== t;
    }, notNumberMsg);
    assert.equal(calls.filter((c) => c[0] === "config").length, 1, "the Save after a refusal is not refused again as a bad number");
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
    /* 12b. the pool's word on every row of the Holders and Queue lists (claunch-i5bqz.31) */
    windowState.holders = [{ grant_id: "g-h", cls: "targeted", label: "held-no-commit", started: NOW / 1000,
      pool_route: { eligible: false, reason: "the client sent no commit to run" } }];
    windowState.queue = [
      { grant_id: "g-q1", cls: "sweep", label: "queued-to-worker", enqueued_at: iso(5),
        pool_route: { eligible: true, where: "worker", worker: "horde-win" } },
      { grant_id: "g-q2", cls: "targeted", label: "queued-waiting", enqueued_at: iso(5),
        pool_route: { eligible: true, where: null, reason: "waiting for the baseline of windows-py3.14" } },
      { grant_id: "g-q3", cls: "targeted", label: "queued-unknown-reason", enqueued_at: iso(5),
        pool_route: { eligible: false, reason: "a reason a later daemon adds" } },
    ];
    await refresh();
    const tagOf = (label) => page.locator(".window-row", { hasText: label }).locator("[data-pool-route]");
    assert.equal(await tagOf("held-no-commit").getAttribute("data-pool-route"), "ineligible");
    assert.ok((await tagOf("held-no-commit").innerText()).includes("the client sent no commit to run"),
      "a held request that never was the pool's says why");
    assert.ok((await tagOf("queued-to-worker").innerText()).includes("horde-win"), "a queued request names its worker");
    assert.equal(await tagOf("queued-to-worker").getAttribute("data-pool-route"), "eligible");
    assert.ok((await tagOf("queued-waiting").innerText()).includes("waiting for the baseline"),
      "an eligible request that waits says what it waits for");
    assert.ok((await tagOf("queued-unknown-reason").innerText()).includes("a reason a later daemon adds"),
      "a reason this page does not know is shown as the daemon wrote it");
    // CLAUNCH_POOL_SHOTS=<dir>: keep what the page looked like (a review's evidence, not a check).
    const shot = async (name, selector) => {
      if (!process.env.CLAUNCH_POOL_SHOTS) return;
      await page.locator(selector).first().screenshot({ path: path.join(process.env.CLAUNCH_POOL_SHOTS, name) });
    };
    await shot("window-holders-queue.png", "#window-view .window-section:nth-of-type(1)");
    await shot("window-queue.png", "#window-view .window-section:nth-of-type(2)");
    await shot("pool-actions-and-workers.png", ".window-pool");
    windowState.holders = [];
    windowState.queue = [];
    await refresh();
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

    /* 7b. the scheduler keys */
    const written = () => calls.filter((c) => c[0] === "setting").map((c) => c[1]);
    const before = written().length;
    const settled = async (n) => {
      for (let i = 0; i < 100 && written().length < n; i++) await page.waitForTimeout(50);
      await page.waitForFunction(() => !document.querySelector("#pool-setting-remotes").disabled);
    };
    await page.fill("#pool-setting-max_attempts", "5");
    await page.press("#pool-setting-max_attempts", "Tab");
    await settled(before + 1);
    await page.waitForFunction(() => document.querySelector("#pool-setting-max_attempts").value === "5");
    await page.fill("#pool-setting-push_protected", "master, release");
    await page.press("#pool-setting-push_protected", "Tab");
    await settled(before + 2);
    await page.fill("#pool-setting-remotes", "claude-launcher=github.ncsoft.com, *=origin");
    await page.press("#pool-setting-remotes", "Tab");
    await settled(before + 3);
    await page.locator("#pool-setting-schedule").uncheck();
    await settled(before + 4);
    await page.waitForFunction(() => !document.querySelector("#pool-setting-schedule").checked
      && !document.querySelector("#pool-setting-require_platform-os").disabled);
    await page.selectOption("#pool-setting-require_platform-os", "linux");
    await settled(before + 5);
    await page.waitForFunction(() => !document.querySelector("#pool-setting-require_platform-wsl").disabled);
    await page.selectOption("#pool-setting-require_platform-wsl", "true");
    for (let i = 0; i < 100 && written().length < before + 6; i++) await page.waitForTimeout(50);
    assert.deepEqual(written().slice(before), [
      { max_attempts: 5 }, { push_protected: ["master", "release"] },
      { remotes: { "claude-launcher": "github.ncsoft.com", "*": "origin" } }, { schedule: false },
      { require_platform: { os: "linux" } }, { require_platform: { os: "linux", wsl: true } },
    ], "each scheduler key is written in its own type, one field per change");
    let n = written().length;
    await page.fill("#pool-setting-push_protected", "");
    await page.press("#pool-setting-push_protected", "Tab");
    await settled(n + 1);
    assert.deepEqual(written().pop(), { push_protected: [] }, "an empty list is a list of its own");
    n = written().length;
    await page.fill("#pool-setting-remotes", "");
    await page.press("#pool-setting-remotes", "Tab");
    await settled(n + 1);
    await page.waitForFunction(() => document.querySelector("#pool-setting-remotes").value === "");
    assert.deepEqual(written().pop(), { remotes: null }, "an empty remotes field restores the default");

    /* 9. a text field being typed in keeps its value and focus */
    const count = written().length;
    await page.fill("#pool-setting-remotes", "typed-remote");
    await page.waitForTimeout(1100);
    await refresh();
    assert.equal(await page.inputValue("#pool-setting-remotes"), "typed-remote", "a typed text value survives a redraw");
    assert.equal(await page.evaluate(() => document.activeElement && document.activeElement.id),
      "pool-setting-remotes", "the text field being typed in keeps focus across the redraw");
    assert.equal(written().length, count, "a poll while typing saves nothing");
    await page.evaluate(() => document.activeElement.blur());

    /* 8. the baselines */
    const brow = (key) => page.locator(`.pool-baseline[data-baseline="${key}"]`);
    // One line per pair under its worker, the revoked worker's pairs in the unbound group, the
    // folded worker's ready pair out of sight, and the pair with no record as a line of its own.
    assert.equal(await page.locator(".window-pool .pool-baseline").count(), 9, "one line per workspace/platform shown");
    assert.equal(await page.locator(".window-pool .pool-unbound .pool-baseline").count(), 5,
      "the revoked worker's four pairs and the running one no worker serves are in the unbound group");
    const ready = await brow("claunch/linux-wsl-py3.12").innerText();
    assert.ok(ready.includes(await T("pool.baselines.state.ready")) && ready.includes("12345678"),
      "a ready baseline shows its state and short commit");
    assert.ok(ready.includes(await T("pool.baselines.failures", { n: 1 })), "the known-failure list is counted");
    assert.ok(ready.includes(await T("pool.baselines.passing", { n: 1 })), "the now-passing list is counted");
    assert.ok(ready.includes(await T("pool.baselines.behind", { n: 3 })), "how far behind the tip is shown");
    await brow("claunch/linux-wsl-py3.12").locator("summary").first().click();
    assert.ok((await brow("claunch/linux-wsl-py3.12").innerText()).includes("tests/test_a.py::test_known"),
      "the known failure is named");
    const running = brow("gds5/linux-wsl-py3.12");
    assert.ok((await running.innerText()).includes(await T("pool.baselines.state.running")));
    assert.equal(await running.locator("[data-baseline-rerun]").isDisabled(), true,
      "a baseline being run cannot be asked for again");
    const requested = brow("other/linux-wsl-py3.12");
    const requestedText = await requested.innerText();
    assert.ok(requestedText.includes(await T("pool.baselines.state.requested")), "a pair asked for shows that state");
    assert.ok(requestedText.includes(await T("pool.baselines.no-commit")), "a baseline never run has no commit");
    assert.equal(await requested.locator("[data-baseline-rerun]").isDisabled(), true,
      "a baseline already asked for cannot be asked for again");
    const failedRerun = brow("third/linux-wsl-py3.12");
    assert.ok((await failedRerun.innerText()).includes(await T("pool.baselines.rerun-failed", { reason: "worker lost mid-run" })),
      "a ready baseline whose rerun failed shows why");
    assert.equal(await brow("claunch/linux-wsl-py3.12").locator(".pool-baseline-reason").count(), 0,
      "a baseline with no failed rerun shows no reason");
    // The button is disabled from the click until the answer, before the daemon lists the rerun.
    const lin8 = brow("claunch/linux-wsl-py3.12").locator("[data-baseline-rerun]");
    assert.equal(await lin8.isDisabled(), false, "a ready baseline with no open rerun can be asked for");
    let release;
    rerunHold = { promise: new Promise((r) => { release = r; }) };
    await lin8.click();
    await page.waitForFunction(() => document.querySelector(
      '.pool-baseline[data-baseline="claunch/linux-wsl-py3.12"] [data-baseline-rerun]').disabled);
    assert.deepEqual(calls.filter((c) => c[0] === "rerun"), [["rerun", "claunch", "linux-wsl-py3.12"]],
      "the rerun was posted");
    assert.equal(registry.baselines[0].rerun, null, "the daemon has not answered yet");
    assert.equal(await lin8.isDisabled(), true, "the button stays disabled while its request is in flight");
    release();
    const openText = await T("pool.baselines.rerun-open", { state: await T("pool.baselines.state.requested") });
    await page.waitForFunction((t) => document.querySelector(
      '.pool-baseline[data-baseline="claunch/linux-wsl-py3.12"]').innerText.includes(t), openText);
    const failed = brow("claunch/windows-py3.12");
    const failedText = await failed.innerText();
    assert.ok(failedText.includes(await T("pool.baselines.failed-hint")) && failedText.includes("worker went away"),
      "a failed baseline shows the recovery hint and the reason");
    assert.equal(await failed.locator(".pool-state.failed").count(), 1);
    assert.equal(await failed.locator("[data-baseline-rerun]").innerText(), await T("pool.baselines.recover"));
    await failed.locator("[data-baseline-rerun]").click();
    await page.waitForFunction(() => document.querySelector(
      '.pool-baseline[data-baseline="claunch/windows-py3.12"] [data-baseline-rerun]').disabled);
    assert.deepEqual(calls.filter((c) => c[0] === "rerun").slice(1), [["rerun", "claunch", "windows-py3.12"]],
      "the rerun is posted once for that pair");
    const open = await T("pool.baselines.rerun-open", { state: await T("pool.baselines.state.requested") });
    await page.waitForFunction((t) => document.querySelector(
      '.pool-baseline[data-baseline="claunch/windows-py3.12"]').innerText.includes(t), open);
    assert.equal(await failed.locator("[data-baseline-rerun]").isDisabled(), true,
      "a pair with an open rerun request cannot be asked for again");

    /* 14b. the action is on the blocked worker's row (claunch-i5bqz.29) */
    const horde = row("w-a3");
    const hordeFailed = horde.locator('.pool-baseline[data-baseline="claunch/windows-py3.14"]');
    const hints = await horde.locator('[data-action-hint="baseline"]').allInnerTexts();
    assert.deepEqual(hints, [await T("pool.blocker.baseline-failed", { workspace: "claunch" }),
      await T("pool.blocker.baseline-none", { workspace: "gds6" })], "each baseline reason names its action");
    assert.equal(await hordeFailed.locator("[data-baseline-rerun]").innerText(), await T("pool.baselines.recover"),
      "the failed baseline has the run-again button on the worker's line");
    assert.ok((await hordeFailed.innerText()).includes(await T("pool.baselines.restart-note")),
      "the failed line says a restart does not clear it");
    const none = horde.locator('.pool-baseline.none[data-baseline="gds6/windows-py3.14"]');
    assert.equal(await none.locator("button").count(), 0, "a pair with no record has no button to press");
    assert.ok((await none.innerText()).includes(await T("pool.baselines.none-hint", { platform: "windows-py3.14" })));
    assert.ok((await none.innerText()).includes(await T("pool.baselines.state.none")));
    // A refusal is shown on the line where the button was pressed.
    const asked = "a baseline of claunch on windows-py3.14 is already asked for or running";
    registry.baselines.find((b) => b.platform === "windows-py3.14").refuse = asked;
    const rerunsBefore = calls.filter((c) => c[0] === "rerun").length;
    await hordeFailed.locator("[data-baseline-rerun]").click();
    await page.waitForFunction(() => document.querySelector(
      '.pool-worker[data-worker="w-a3"] .pool-baseline-error'));
    assert.equal(await hordeFailed.locator(".pool-baseline-error").innerText(),
      await T("pool.baselines.rerun-refused", { reason: asked }), "the daemon's refusal is on the worker's line");
    assert.equal(calls.filter((c) => c[0] === "rerun").length, rerunsBefore + 1);
    assert.equal(await hordeFailed.locator("[data-baseline-rerun]").isDisabled(), false, "a refused run can be asked for again");
    delete registry.baselines.find((b) => b.platform === "windows-py3.14").refuse;
    await hordeFailed.locator("[data-baseline-rerun]").click();
    await page.waitForFunction(() => document.querySelector(
      '.pool-worker[data-worker="w-a3"] [data-baseline-rerun="claunch/windows-py3.14"]').disabled
      && !document.querySelector('.pool-worker[data-worker="w-a3"] .pool-baseline-error'));
    assert.equal(await horde.locator(".pool-baseline-error").count(), 0, "the refusal goes when the run is asked for");
    if (process.env.POOL_SCREENSHOT_DIR) {
      fs.mkdirSync(process.env.POOL_SCREENSHOT_DIR, { recursive: true });
      await page.locator(".window-pool").first().screenshot({ path: path.join(process.env.POOL_SCREENSHOT_DIR, "pool-hierarchy.png") });
    }

    /* 16. a person removes a baseline record; a running or asked-for one is disabled */
    assert.equal(await brow("gds5/linux-wsl-py3.12").locator("[data-baseline-delete]").isDisabled(), true,
      "a running baseline cannot be removed");
    assert.equal(await brow("other/linux-wsl-py3.12").locator("[data-baseline-delete]").isDisabled(), true,
      "a requested baseline cannot be removed");
    const removable = brow("third/linux-wsl-py3.12");
    assert.equal(await removable.locator("[data-baseline-delete]").isDisabled(), false,
      "a settled baseline can be removed");
    await removable.locator("[data-baseline-delete]").click();
    await page.waitForFunction(() => !document.querySelector('.pool-baseline[data-baseline="third/linux-wsl-py3.12"]'));
    assert.deepEqual(calls.filter((c) => c[0] === "baseline-delete"), [["baseline-delete", "third", "linux-wsl-py3.12"]],
      "remove deletes that baseline record once");
    assert.equal(await page.locator(".window-pool .pool-baseline").count(), 8,
      "the deleted baseline line is gone");

    /* 11. stopping a lease and running a waiting job here (claunch-i5bqz.22) */
    /* The lease and queued-job rows keep their action buttons off the row's
       text at a wide and a narrow width (claunch-i5bqz.25): the rectangles of
       each button and of each body span are compared. */
    // The user's screenshot condition (claunch-i5bqz.25): a lease issued 18h48m
    // ago whose last report is 3 minutes old, so its age text is long. It is
    // added here, after the single-lease checks above, and drawn with l-1.
    registry.leases.push({ lease_id: "l-2", worker_id: "w-a2", state: "active", phase: "testing",
      issued_at: iso(67680), last_progress_at: iso(180),
      job: { kind: "sweep", workspace: "claunch", commit: "fedcba9876543210", origin: { session: "s9" } } });
    await refresh();
    const buttonsOverBody = () => page.evaluate(() => {
      const textRect = (node) => {
        const range = document.createRange();
        range.selectNodeContents(node);
        return range.getBoundingClientRect();
      };
      const hits = [];
      for (const row of document.querySelectorAll(".window-pool .pool-lease, .window-pool .pool-waiting, .window-pool .pool-ended")) {
        const bodies = [...row.querySelectorAll(":scope > span:not(.pool-lease-actions)")].map(textRect);
        for (const button of row.querySelectorAll(".pool-lease-actions button")) {
          const b = button.getBoundingClientRect();
          for (const t of bodies) {
            if (b.left < t.right && t.left < b.right && b.top < t.bottom && t.top < b.bottom) {
              hits.push(`${row.className}: ${button.textContent}`);
            }
          }
        }
      }
      return hits;
    });
    for (const width of [1280, 600]) {
      await page.setViewportSize({ width, height: 900 });
      assert.deepEqual(await buttonsOverBody(), [],
        `at ${width} px no lease, finished-lease or queued-job button lies over the row's text`);
    }
    await page.setViewportSize({ width: 1280, height: 900 });
    // w-a1 was revoked above, so its lease is in the group of leases no approved worker owns.
    const leaseRow = page.locator('.pool-unbound .pool-lease').first();
    const shown = await leaseRow.innerText();
    // fmtAge reads hours as "<h>h<mm>m": 7200 s of silence is "2h00m".
    assert.ok(shown.includes(await T("pool.lease.progress", { age: "2h00m" })),
      "the lease shows how long since the worker last reported (two hours of silence here)");
    assert.ok(shown.includes("1m"), "and how long ago it was issued");
    for (const action of ["return", "skip", "reject"]) {
      assert.equal(await leaseRow.locator(`[data-pool-lease-action="${action}"]`).count(), 1,
        `the row has its ${action} button`);
    }
    await leaseRow.locator('[data-pool-lease-action="skip"]').click();
    await page.waitForFunction(() => document.querySelectorAll(".window-pool .pool-lease").length === 0
      || ![...document.querySelectorAll(".window-pool .pool-lease")].some((r) => r.innerText.includes("l-1")));
    assert.deepEqual(calls.filter((c) => c[0] === "skip" && c[1] === "l-1").map((c) => c[1]), ["l-1"],
      "skip posts once for that lease");
    await refresh();
    assert.equal(await row("w-a1").locator('[data-pool-action="remove"]').count(), 1,
      "a revoked worker without active leases has a remove button");
    assert.equal(await row("w-a3").locator('[data-pool-action="remove"]').count(), 0,
      "an online approved worker has no remove button");
    await row("w-a1").locator('[data-pool-action="remove"]').click();
    await page.waitForFunction(() => !document.querySelector('.pool-worker[data-worker="w-a1"]'));
    assert.deepEqual(calls.filter((c) => c[0] === "worker-remove").map((c) => c[1]), ["w-a1"],
      "remove deletes that worker record once");
    const back = await T("pool.lease.confirm.return");
    assert.ok(back.length > 10, "the confirm text is in the catalog");
    const waitingRow = page.locator(".window-pool .pool-waiting").first();
    assert.ok((await waitingRow.innerText()).includes("g9.1"), "a waiting job is listed by its id");
    await waitingRow.locator('[data-pool-job-action="run-here"]').click();
    await page.waitForFunction(() => !document.querySelector(".window-pool .pool-waiting"));
    assert.deepEqual(calls.filter((c) => c[0] === "job-skip").map((c) => c[1]), ["g9.1"],
      "run here posts the waiting job's skip once");

    /* 11. the dispatch order (claunch-i5bqz.24) */
    const slotIds = () => page.$$eval(".pool-dispatch-slot", (rows) => rows.map((r) => r.dataset.slot));
    assert.deepEqual(await slotIds(), ["local", "w-a1", "w-gone"], "the slots are listed in the order in effect");
    const dispatchText = await page.locator("#pool-dispatch").innerText();
    assert.ok(dispatchText.includes(await T("pool.dispatch.title")), "the card has its title");
    assert.ok(dispatchText.includes(await T("pool.dispatch.unregistered")),
      "a slot of a worker no longer registered says so");
    assert.ok(dispatchText.includes("the local window cannot grant it now")
      && dispatchText.includes("the worker has room"),
    "a placement shows why each slot was skipped or taken");
    const slotWhy = page.locator('.pool-dispatch-slot[data-slot="w-a1"] .pool-dispatch-note[data-unassignable-code="policy"]');
    assert.equal(await slotWhy.count(), 1, "a dispatch slot's reason is shown as a note");
    assert.equal(await slotWhy.innerText(), await T("pool.reason.policy"),
      "the reason is the page's own phrase");
    assert.ok((await slotWhy.getAttribute("title")).includes("busy hours"),
      "the daemon's own words stay on the note's tooltip");
    assert.equal(await page.locator(".pool-dispatch-taken").count(), 1, "one slot of a placement was taken");
    const dispatchWritten = () => calls.filter((c) => c[0] === "setting" && "dispatch_order" in c[1]).map((c) => c[1]);
    await page.locator('.pool-dispatch-slot[data-slot="w-a1"] [data-dispatch-action="up"]').click();
    await page.waitForFunction(() => document.querySelector(".pool-dispatch-slot").dataset.slot === "w-a1");
    assert.deepEqual(dispatchWritten().pop(), { dispatch_order: ["w-a1", "local", "w-gone"] },
      "moving a slot writes the whole order in effect");
    assert.equal(await page.locator('.pool-dispatch-slot[data-slot="w-a1"] [data-dispatch-action="up"]').isDisabled(), true,
      "the first slot cannot move up");
    await page.locator('.pool-dispatch-slot[data-slot="w-gone"] [data-dispatch-action="remove"]').click();
    await page.waitForFunction(() => document.querySelectorAll(".pool-dispatch-slot").length === 2);
    assert.deepEqual(dispatchWritten().pop(), { dispatch_order: ["w-a1", "local"] },
      "a slot of an unregistered worker can be taken out");
    for (const width of [1280, 600]) {
      await page.setViewportSize({ width, height: 900 });
      const overlaps = await page.evaluate(() => [...document.querySelectorAll(".pool-dispatch-slot")].filter((row) => {
        const name = row.querySelector(".pool-dispatch-name").getBoundingClientRect();
        const acts = row.querySelector(".pool-dispatch-actions").getBoundingClientRect();
        return name.left < acts.right && acts.left < name.right && name.top < acts.bottom && acts.top < name.bottom;
      }).map((row) => row.dataset.slot));
      assert.deepEqual(overlaps, [], `at ${width} px no slot's buttons lie over its name`);
    }
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.locator('[data-dispatch-action="reset"]').click();
    await page.waitForFunction(() => document.querySelectorAll(".pool-dispatch-slot").length === 3);
    assert.deepEqual(dispatchWritten().pop(), { dispatch_order: null }, "reset restores the default order");
    assert.deepEqual(await slotIds(), ["local", "w-a1", "w-gone"]);

    /* 10. a number box holding text that is no number */
    const notNumber = (field) => T("pool.error.not-a-number", { field });
    const sent = () => calls.filter((c) => c[0] === "setting").length;
    const sentBefore = sent();
    const heartbeatLabel = await T("pool.setting.heartbeat");
    await page.click("#pool-setting-heartbeat");
    await page.keyboard.press("Control+A");
    await page.keyboard.type("1e");
    assert.equal(await page.evaluate(() => document.querySelector("#pool-setting-heartbeat").validity.badInput), true,
      "the box holds text that is no number");
    await page.press("#pool-setting-heartbeat", "Tab");
    const msg = await notNumber(heartbeatLabel);
    await page.waitForFunction((t) => [...document.querySelectorAll(".pool-settings .error")].some((e) => e.innerText === t), msg);
    assert.equal(sent(), sentBefore, "a box that is no number is not saved as the default");
    await page.waitForFunction(() => document.querySelector("#pool-setting-heartbeat").value === "30");
    await page.fill("#pool-setting-heartbeat", "31");
    await page.press("#pool-setting-heartbeat", "Tab");
    await page.waitForFunction(() => ![...document.querySelectorAll(".pool-settings .error")].length);
    assert.equal(sent(), sentBefore + 1, "a number saves and takes the error away");
    /* 12. why a worker takes no work, the stall settings, a baseline's attempts
       (claunch-i5bqz.23) */
    await refresh();
    const reasons = row("w-a2").locator(".pool-unassignable [data-unassignable]");
    assert.equal(await reasons.count(), 1, "a worker the scheduler skips lists its reason");
    assert.ok((await reasons.first().getAttribute("title")).includes("UnknownIssuer"),
      "a baseline reason keeps the daemon's own words as the hint's tooltip");
    assert.equal(await reasons.first().evaluate((n) => n.classList.contains("pool-refusing")), false,
      "and is not printed a second time as a warning line");
    assert.equal(await reasons.first().getAttribute("data-unassignable"), "baseline");
    assert.ok((await row("w-a2").innerText()).includes(await T("pool.worker.not-taking")));
    for (const key of ["lease_limit", "stall_timeout", "stall_timeout_testing", "baseline_retry_interval"]) {
      assert.equal(await page.locator(`#pool-setting-${key}`).count(), 1, `the settings card edits ${key}`);
    }
    assert.equal(await page.inputValue("#pool-setting-stall_timeout_testing"), "7200");
    assert.equal(await page.inputValue("#pool-setting-lease_limit"), "10800");
    await page.fill("#pool-setting-stall_timeout", "900");
    await page.press("#pool-setting-stall_timeout", "Tab");
    for (let i = 0; i < 100 && !calls.some((c) => c[0] === "setting" && c[1].stall_timeout === 900); i++) await page.waitForTimeout(50);
    assert.deepEqual(calls.filter((c) => c[0] === "setting").pop()[1], { stall_timeout: 900 },
      "a stall limit saves on its own key");
    const attempt = await brow("other/linux-wsl-py3.12").innerText();
    const attemptHead = (await T("pool.baselines.attempt", { n: 1, reason: "R", next: "N" })).split("R")[0];
    assert.ok(attempt.includes(attemptHead) && attempt.includes("stalled in fetching: no phase report or output for 1805s"),
      "a baseline whose attempt ended without a result shows what ended it");
    assert.deepEqual(errors, [], "no page error");
    console.log("pool_browser ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => { console.error(err); process.exit(1); });
