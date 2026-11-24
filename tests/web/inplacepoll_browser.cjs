/* A poll with the same answer leaves the converted pages alone; a poll with
   a new answer replaces what moved and keeps the rest (claunch-t3v77).

   Four pages rebuilt their whole view on every poll: the mesh topology, the
   mesh's flow view, the message sequence (#/msg) and a session's stats
   detail. Measured on the live dashboard with the same answer replayed for
   32 s: 1.6 M, 1.2 M, 0.68 M and 0.11 M elements removed, and the message
   page's scroller and the stats panel went back to the top on each poll.
   They now skip the build when what they draw from is unchanged
   (Morph.same) and otherwise reconcile the live view by component
   (morph.js).

   This drives the shipped page against a fixture daemon (boot stripped, the
   page's timers off: every poll below is called by hand) and checks, per
   page:
     1. two polls whose answers moved only in fields the view does not draw
        (relay ping, answer time, the trace's session record) remove no
        element and keep every scroll offset in the page;
     2. a poll with one thing changed replaces only the part that shows it:
        the scroller is the same node, rows that did not change are the same
        nodes, and the offsets stay;
     2b. a member dot's grade, read off the rail's record, follows that
        record with the mesh answer unchanged;
     3. the page's own writes outside the renderer (the "loading…" line on
        reopening) are drawn over by the next poll even when the answer is
        the one already drawn. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const T = (m) => new Date(Date.UTC(2026, 10, 23, 1, 0, 0) + m * 60000).toISOString();
const member = (handle, parent, extra) => ({
  handle, session: handle, parent: parent || null, machine: "", role: parent ? "worker" : "leader",
  category: "running", local: true, reachability: "idle", joined_at: T(0), ...extra,
});
const members = [member("lead"), member("w1", "lead"), member("w2", "lead"), member("w3", "lead")];
const links = [
  { a: "lead", b: "w1", enabled: true }, { a: "lead", b: "w2", enabled: true },
  { a: "lead", b: "w3", enabled: true },
];
const counts = { all: 4, current: 4, running: 4, remote: 0, missing: 0, hold: 0,
  delayed: 0, paused: 0, failed: 0, killed: 0, archived: 0 };
// Enough traffic that the sequence scrolls in a 700 px window.
let history = [];
for (let i = 0; i < 60; i++) {
  const from = i % 2 ? "lead" : "w1";
  history.push({ id: `m${i}`, ts: T(i), from, to: from === "lead" ? "w1" : "lead",
    type: "fyi", epoch: 0, seq: i, body: `message ${i}`, recipients: [from === "lead" ? "w1" : "lead"],
    delivered: [from === "lead" ? "w1" : "lead"], remote: [] });
}
const WF = {
  name: "review", start: "plan",
  steps: [{ id: "plan", next: "build" }, { id: "build", gate: "ready?", next: "ship" }, { id: "ship" }],
};
let flows = {
  lead: { session: "lead", cwd: "/p", scope: "lead", status: "step", workflow: "review",
    step_id: "plan", visits: { plan: 1 }, key: "review@/p" },
  w1: { session: "w1", cwd: "/p", scope: "w1", status: "step", workflow: "review",
    step_id: "build", visits: { plan: 1, build: 1 }, key: "review@/p" },
  w2: { session: "w2", cwd: "/p", scope: "w2", status: "idle" },
  w3: { session: "w3", cwd: "/p", scope: "w3", status: "idle" },
};

// Fields every answer moves and none of these views draws: the uplink's ping,
// the answer's own time, the trace's session record. Each response below
// carries a new value, so every "same answer" poll in this harness is really
// "an answer that moved only in those fields" -- the case Morph.same must
// skip (drawnMeshInfo / drawnOwed / drawnTrace drop them). A renderer that
// starts drawing one of them fails the "removes nothing" checks below
// (claunch-t3v77).
let tick = 0;
const relay = () => ({ name: "fx", connected: true, configured: true,
  relays: [{ id: "r1", connected: true, rtt_ms: 10 + (++tick), rtt_age: tick, pending_ms: null }] });
const meshInfo = () => ({
  at: new Date(Date.now() + (++tick)).toISOString(),
  name: "claunch", members, member_counts: counts, member_links: links, peers: [], links: [],
  requests: [], messages: history.length, policy: {}, roles: {}, relay: relay(),
});
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    // The invite ticket answers late, so a poll can land while it is in flight.
    if (url.pathname === "/api/mesh/claunch/invite" && req.method === "POST") {
      return setTimeout(() => res.end(JSON.stringify({ code: "ticket-7" })), 400);
    }
    let data = {};
    const p = url.pathname;
    if (p === "/api/daemon") data = { version: "fixture", boot_id: "inplacepoll" };
    else if (p === "/api/sessions") data = { sessions: [] };
    else if (p === "/api/observer") data = { sessions: [], enabled: false };
    else if (p === "/api/mesh") data = { meshes: [{ name: "claunch", members: members.length }] };
    else if (p === "/api/mesh/claunch") data = meshInfo();
    else if (p === "/api/mesh/claunch/owed") data = { members: [], owed: 0, member_counts: counts, at: ++tick };
    else if (p === "/api/mesh/claunch/messages") {
      const limit = +(url.searchParams.get("limit") || 0);
      const rows = limit ? history.slice(-limit) : history;
      data = { messages: rows, page: { counts: { all: history.length, current: history.length, archived: 0 } } };
    } else if (p === "/api/mesh/claunch/flows") data = { flows, workflows: { "review@/p": WF } };
    else if (p === "/api/sessions/w1/meta") {
      data = { session: { name: "w1", cwd: "/p", last_activity_at: new Date(Date.now() - (++tick) * 1000).toISOString(),
        last_output_at: new Date(Date.now() - tick * 1000).toISOString(), moved_rows: tick, tool_calls: tick },
        meshes: [{ mesh: "claunch", handle: "w1", role: "worker", members: members.length }] };
    } else if (p === "/api/cflow/run") data = {};
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    let body = fs.readFileSync(file);
    if (file.endsWith("app.js")) body = String(body).replace(/^boot\(\);$/m, '');
    res.end(body);
  } catch { res.statusCode = 404; res.end(); }
});

/* The stats detail's transcript reading (stats_check's shape). */
const zero = { human: 0, daemon: 0, mesh: 0, opening: 0, harness: 0 };
const buckets = [];
for (let d = 0; d < 40; d++) {
  buckets.push({ start: new Date(Date.UTC(2026, 9, 1 + d)).toISOString(), input: d, cache_read: 400,
    cache_write: 25, output: 20, total: 445 + d, requests: 5, inputs: { ...zero, human: 1 } });
}
const reading = {
  session: "w1", available: true, harness: "claude", unit: "day", utc_offset: "+0900",
  since: "2026-10-01T00:00:00+00:00",
  totals: { input: 10, cache_read: 900, cache_write: 50, output: 40, total: 1000, requests: 12, subagent_requests: 2 },
  buckets,
  sources: [{ category: "human", messages: 1, chars: 0, tokens: 100, carry: 1000, requests: 1,
    triggered: { total: 10000 }, share: { messages: 1, tokens: 1, triggered: 1, carry: 1 }, kinds: [] }],
  senders: [], unattributed: { requests: 0, triggered: { total: 0 } }, compactions: 0,
};

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      window.setInterval = () => 0;
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    assert.ok(await page.evaluate(() => !!window.Morph), "morph.js is loaded by the page");

    /* Every scroller on the page is scrolled a little; `poll` runs, and the
       result says what was removed and which offsets moved. */
    const during = (viewId, poll) => page.evaluate(async ([viewId, poll]) => {
      const view = document.getElementById(viewId);
      const scrollers = [];
      for (const n of document.querySelectorAll("*")) {
        const oy = getComputedStyle(n).overflowY;
        if ((oy === "auto" || oy === "scroll") && n.scrollHeight > n.clientHeight + 20 && n.offsetParent) {
          n.scrollTop = Math.min(30, n.scrollHeight - n.clientHeight);
          scrollers.push([n, n.scrollTop]);
        }
      }
      const before = new Set(view.querySelectorAll("*"));
      let removed = 0;
      const mo = new MutationObserver((rs) => {
        for (const r of rs) r.removedNodes.forEach((n) => {
          if (n.nodeType === 1) removed += 1 + n.getElementsByTagName("*").length;
        });
      });
      mo.observe(document.documentElement, { childList: true, subtree: true });
      await (0, eval)(poll)();
      await new Promise((r) => setTimeout(r, 80));
      mo.takeRecords().forEach((r) => r.removedNodes.forEach((n) => {
        if (n.nodeType === 1) removed += 1 + n.getElementsByTagName("*").length;
      }));
      mo.disconnect();
      const after = view.querySelectorAll("*");
      let keptEls = 0;
      for (const n of after) if (before.has(n)) keptEls++;
      return {
        removed, keptEls, total: after.length,
        scrolled: scrollers.length,
        moved: scrollers.filter(([n, top]) => !n.isConnected || n.scrollTop !== top)
          .map(([n, top]) => `${n.id || n.className} ${top}->${n.isConnected ? n.scrollTop : "gone"}`),
      };
    }, [viewId, poll.toString()]);

    /* ---- the mesh topology ------------------------------------------ */
    await page.evaluate(() => openMesh("claunch"));
    await page.locator("#mesh-view .mesh-members").waitFor();
    await page.evaluate(() => refreshMeshView());
    let r = await during("mesh-view", async () => { await refreshMeshView(); await refreshMeshView(); });
    assert.equal(r.removed, 0, `mesh: two answers that moved only in undrawn fields remove nothing (${JSON.stringify(r)})`);
    assert.deepEqual(r.moved, [], "mesh: every scroll offset stays");
    assert.equal(r.keptEls, r.total, "mesh: every element is the one drawn before");
    // One member changes: the members part is replaced, the rest kept.
    members[2] = { ...members[2], reachability: "busy" };
    r = await during("mesh-view", () => refreshMeshView());
    assert.ok(r.removed > 0, "mesh: the changed member is drawn again");
    assert.ok(r.keptEls > 0 && r.removed < r.total, `mesh: the parts that did not change stay (${JSON.stringify(r)})`);
    assert.deepEqual(r.moved, [], "mesh: a change keeps the scroll offsets");
    // A member dot's grade comes from the rail's record, not the mesh answer:
    // the record ageing draws that dot again with the answer unchanged.
    const dotOf = () => page.evaluate(() => {
      const row = [...document.querySelectorAll("#mesh-view .mesh-member")]
        .find((n) => (n.querySelector(".mesh-handle") || {}).textContent === "w1");
      const d = row && row.querySelector(".dot");
      return d ? d.className : null;
    });
    await page.evaluate(() => {
      sessionsCache = [{ name: "w1", status: "idle", last_activity_at: new Date().toISOString() }];
      return refreshMeshView();
    });
    const fresh = await dotOf();
    r = await during("mesh-view", () => {
      sessionsCache = [{ name: "w1", status: "idle", last_activity_at: new Date(Date.now() - 3 * 3600e3).toISOString() }];
      return refreshMeshView();
    });
    const aged = await dotOf();
    assert.ok(fresh !== null && aged !== null, "mesh: w1 has a dot in the members list");
    assert.ok(/age-3/.test(aged) && !/age-/.test(fresh), `mesh: the dot follows the rail's record (${fresh} -> ${aged})`);
    assert.ok(r.removed > 0 && r.keptEls > 0, `mesh: the record's change draws its parts only (${JSON.stringify(r)})`);

    // The invite ticket is module state no answer carries: minted while a
    // poll lands in between, it must still appear (review @ 904df8913 --
    // the button's refresh is not forced, and the skip hid the ticket).
    await page.evaluate(() => { meshFoldSet("peers", true); return refreshMeshView(true); });
    const ticketOut = page.locator('#mesh-view input[placeholder^="single-use ticket"]');
    await ticketOut.waitFor();
    await page.evaluate(() => {
      [...document.querySelectorAll("#mesh-view button")]
        .find((n) => n.textContent.startsWith("Mint invite ticket")).click();
      return refreshMeshView();   // the 2 s poll, mid-request
    });
    await page.waitForFunction(() => {
      const n = document.querySelector('#mesh-view input[placeholder^="single-use ticket"]');
      return n && n.value === "ticket-7";
    }, null, { timeout: HARNESS_TIMEOUT }).catch(() => {});
    assert.equal(await ticketOut.inputValue(), "ticket-7", "mesh: a minted ticket is drawn though a poll landed mid-request");

    /* ---- the flow view ---------------------------------------------- */
    await page.evaluate(() => { stopMeshPoll(); return openFlowTopology("claunch"); });
    await page.locator("#flow-view svg").first().waitFor();
    await page.evaluate(() => refreshFlowView());
    r = await during("flow-view", async () => { await refreshFlowView(); await refreshFlowView(); });
    assert.equal(r.removed, 0, `flows: two answers that moved only in undrawn fields remove nothing (${JSON.stringify(r)})`);
    assert.deepEqual(r.moved, [], "flows: every scroll offset stays");
    assert.equal(r.keptEls, r.total, "flows: every element is the one drawn before");
    flows = { ...flows, w2: { ...flows.w2, status: "step", workflow: "review", step_id: "plan",
      visits: { plan: 1 }, key: "review@/p" } };
    r = await during("flow-view", () => refreshFlowView());
    // The ring is one component (most of this view's elements): a run that
    // moved draws it again, and the parts around it stay.
    assert.ok(r.removed > 0 && r.keptEls > 0, `flows: a run that moved redraws the ring, the rest stays (${JSON.stringify(r)})`);

    /* ---- the message sequence --------------------------------------- */
    await page.evaluate(() => { stopFlowPoll(); openTrace("w1", "claunch"); });
    await page.locator("#msg-view .seq-scroll .seq-rows > *").first().waitFor();
    await page.evaluate(() => refreshTrace());
    const scrollNode = await page.evaluate(() => {
      const s = document.querySelector("#msg-view .seq-scroll");
      s.scrollTop = 40;    // away from the end: no follow
      window.__seqScroll = s;
      window.__seqRows = [...s.querySelectorAll(".seq-rows > *")];
      return s.scrollHeight > s.clientHeight;
    });
    assert.ok(scrollNode, "msg: the sequence scrolls in this window");
    r = await during("msg-view", async () => { await refreshTrace(); await refreshTrace(); });
    assert.equal(r.removed, 0, `msg: two answers that moved only in undrawn fields remove nothing (${JSON.stringify(r)})`);
    assert.deepEqual(r.moved, [], "msg: the scroller keeps its place");
    assert.equal(r.keptEls, r.total, "msg: every element is the one drawn before");
    // A new message: the scroller and the rows already there are kept.
    const at = await page.evaluate(() => document.querySelector("#msg-view .seq-scroll").scrollTop);
    history = [...history, { id: "m60", ts: T(61), from: "lead", to: "w1", type: "ask", epoch: 0, seq: 60,
      body: "a new one", recipients: ["w1"], delivered: ["w1"], remote: [] }];
    await page.evaluate(() => refreshTrace());
    const kept = await page.evaluate(() => {
      const s = document.querySelector("#msg-view .seq-scroll");
      const rows = [...s.querySelectorAll(".seq-rows > *")];
      return { same: s === window.__seqScroll, top: s.scrollTop,
        oldConnected: window.__seqRows.filter((n) => n.isConnected).length, oldTotal: window.__seqRows.length,
        rows: rows.length, fresh: rows.filter((n) => !window.__seqRows.includes(n)).length };
    });
    assert.ok(kept.same, "msg: the scroller is the same node after a new message");
    assert.equal(kept.top, at, "msg: a reader away from the end is not moved");
    assert.ok(kept.fresh >= 1 && kept.fresh <= 3, `msg: the new message is a new row or two (${JSON.stringify(kept)})`);
    assert.ok(kept.oldConnected >= kept.oldTotal - 2, `msg: the rows already there stay (${JSON.stringify(kept)})`);
    // The rows are signed by what they are built from (claunch-t3v77.3):
    // each value the signature declares, moved alone, replaces the rows it
    // reaches and draws the change -- and no other row.
    const rowsNow = () => page.evaluate(() => {
      window.__seqRows = [...document.querySelectorAll("#msg-view .seq-rows > *")];
      return window.__seqRows.length;
    });
    const freshRows = () => page.evaluate(() => {
      const rows = [...document.querySelectorAll("#msg-view .seq-rows > *")];
      return { rows: rows.length, fresh: rows.map((n, i) => [n.getAttribute("data-key"), !window.__seqRows.includes(n)])
        .filter(([, f]) => f).map(([k]) => k), text: Object.fromEntries(rows.map((n) => [n.getAttribute("data-key"), n.textContent])) };
    });
    await rowsNow();
    // the message's own fields: its body, its delivery
    history = history.map((m) => (m.id === "m30" ? { ...m, body: "message 30, edited" } : m));
    await page.evaluate(() => refreshTrace());
    let signedRows = await freshRows();
    assert.deepEqual(signedRows.fresh, ["m:m30"], `msg: a body that changed replaces that row alone (${JSON.stringify(signedRows.fresh)})`);
    assert.match(signedRows.text["m:m30"], /message 30, edited/, "msg: the replaced row draws the new body");
    await rowsNow();
    history = history.map((m) => (m.id === "m31" ? { ...m, delivered: [] } : m));
    await page.evaluate(() => refreshTrace());
    signedRows = await freshRows();
    assert.deepEqual(signedRows.fresh, ["m:m31"], `msg: a delivery that changed replaces that row alone (${JSON.stringify(signedRows.fresh)})`);
    assert.equal(await page.locator('#msg-view [data-key="m:m31"] .seq-arrow.waiting').count(), 1,
      "msg: the row draws the undelivered arrow");
    // the fold state the row reads from traceOpen, not from the answer
    history = history.map((m) => (m.id === "m32" ? { ...m, body: "a body long enough to fold open, ".repeat(3) } : m));
    await page.evaluate(() => refreshTrace());
    await rowsNow();
    await page.evaluate(() => { traceOpen.add("m32"); renderTrace(traceLast); });
    signedRows = await freshRows();
    assert.deepEqual(signedRows.fresh, ["m:m32"], `msg: opening a fold replaces that row alone (${JSON.stringify(signedRows.fresh)})`);
    assert.ok(await page.locator('#msg-view [data-key="m:m32"] .seq-body').count() > 0, "msg: the opened row draws its body");
    // the lanes every row is drawn across: a sender from outside the mesh
    // takes the first lane, every lane moves right, and every row and the
    // lane heads are drawn again
    await rowsNow();
    await page.evaluate(() => { window.__head = document.querySelector("#msg-view .seq-head-svg"); });
    history = [...history, { id: "m61", ts: T(62), from: "operator", to: "w1", type: "say", epoch: 0, seq: 61,
      body: "from outside", recipients: ["w1"], delivered: ["w1"], remote: [] }];
    await page.evaluate(() => refreshTrace());
    signedRows = await freshRows();
    assert.equal(signedRows.fresh.length, signedRows.rows, `msg: lanes that changed redraw every row (${signedRows.fresh.length}/${signedRows.rows})`);
    assert.ok(await page.evaluate(() => document.querySelector("#msg-view .seq-head-svg") !== window.__head),
      "msg: lanes that changed redraw the lane heads");
    assert.match(await page.locator("#msg-view .seq-head-svg").textContent(), /operator/, "msg: the head draws the new lane");
    // Reopening writes "loading…" into the view; the same answer must draw over it.
    await page.evaluate(() => { $("msg-view").innerHTML = "<p class='wf-note'>loading…</p>"; return refreshTrace(); });
    assert.ok(await page.locator("#msg-view .seq-scroll").count(), "msg: a view written since the last draw is drawn again");

    /* ---- the stats detail ------------------------------------------- */
    await page.evaluate((reading) => {
      traceSession = "";
      showView("stats");
      statsPageOpen = true;
      statsSession = "w1";
      statsCache = reading;
      statsOverview = null;
      renderStats();
    }, reading);
    await page.locator("#stats-view aside.stats-detail").waitFor();
    const panelScrolls = await page.evaluate(() => {
      const a = document.querySelector("#stats-view aside.stats-detail");
      window.__panel = a;
      return a.scrollHeight > a.clientHeight;
    });
    assert.ok(panelScrolls, "stats: the detail panel scrolls in this window");
    r = await during("stats-view", () => { renderStats(); renderStats(); });
    assert.equal(r.removed, 0, `stats: the same state twice removes nothing (${JSON.stringify(r)})`);
    assert.deepEqual(r.moved, [], "stats: the panel keeps its place");
    // A reading with one more bucket: the panel stays, its head is the same node.
    await page.evaluate(() => { window.__head = document.querySelector(".stats-detail-head"); });
    const moved = await page.evaluate(() => {
      const a = window.__panel;
      a.scrollTop = 50;
      statsCache = { ...statsCache, totals: { ...statsCache.totals, total: 1001 } };
      renderStats();
      return { same: document.querySelector("#stats-view aside.stats-detail") === a, top: a.scrollTop,
        head: document.querySelector(".stats-detail-head") === window.__head };
    });
    assert.ok(moved.same, "stats: the panel is the same node after a new reading");
    assert.equal(moved.top, 50, "stats: the panel keeps its place after a new reading");
    assert.ok(moved.head, "stats: the panel head (unchanged) is the same node");

    assert.deepEqual(errors, []);
    console.log("inplacepoll_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
