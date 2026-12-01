/* The attention path page in a real browser (claunch-5cijd.12, .17).

   Serves the real static/ctxsum/index.html (path.js, path.css) against a
   fixture of the four APIs it reads -- /api/attention/events,
   /api/refgraph/edges, /api/refgraph/stats, /api/timeline/view -- with the
   page's clock pinned (Date.now), so the focus range covers the fixture
   whatever the hour the harness runs. The layout is one tree for the whole
   range (th-ae189f; REQUIREMENT CHANGE 1-3 on claunch-5cijd.17). Measured:
     1. the range: presets RANGES, ?range= picks one, the choice is kept in
        localStorage (the page works without it), the default is 1h; the
        events are read for that range;
     2. the axis is linear, a silence of the person longer than IDLE_GAP
        folded, all folds together at most GAP_SHARE of the width;
     3. the rows: a topological order of the spawn tree (a parent before its
        children, depth by depth), a parent named only by the session record
        (spawned before the range) still makes a child, an unvisited parent
        makes a root; no fork curve crosses a row; a session the path
        missed has a thin row of its own under its nearest drawn ancestor
        (THIN_DY, no node, a fork curve; claunch-5cijd.26) or, with no
        visited ancestor, is in the list under the picture; no text box
        runs into another or a node;
     4. nodes: two of one shape on a row closer than MERGE_PX are one;
     5. the path: drawn up to PATH_MAX_HOURS; longer ranges keep the nodes
        only. Every move between two rows is drawn, however many rows lie
        between them, the line unbroken (claunch-5cijd.26); a vertical move
        within JUMP_X px of another over overlapping rows steps aside;
     7. a read that cannot be whole says so: a second holding more than PAGE
        events (read again from that second, then skipped), an edge span
        still full at EDGE_SPLIT_MIN seconds (the span is halved down to it);
     8. the legend, the waits column, the rels, the unresolved tally;
     9. thin rows with no open wait, irreversible approval or drawn
        reference and no row under them fold, per parent, into one row
        (+N개 자식, each child's fork and line drawn on it, a tooltip listing
        them); ▸ opens a parent's, ▾ folds them again, the opened parents
        kept in localStorage (claunch-5cijd.26 SCOPE ADD 2);
    10. the waits list fills from the light timeline/view?shape=waits answer
        while the other reads (the events, the edges, the stats and the
        picture's shape=path view) are still on the way (claunch-5cijd.28);
    11. a daemon that predates shape (its static files moved on, its code
        did not) answers both reads with the whole view: the list and the
        picture are the ones the shaped answers draw. The fixture answers
        shape as the daemon does (projection.SHAPES) except in that mode;
    13. the range's thread messages (claunch-5cijd.32): the person ●, an
        agent □ and a guest session ◇ are marks of their own under the row
        of the session that wrote them (a guest's on the guest's row), one
        colour per writer kind (the person's the .27 colour); the same
        writer kind within MERGE_PX is one mark ×N, and writers of different
        kinds within MERGE_PX of each other stay one mark each; a message drawn as a
        wait is not drawn again, and that wait's tooltip names its writer
        and thread; a message's tooltip says 「writer → owner의 thread」,
        the thread's title leading to that thread, and its start;
    14. the summary switch in the header (claunch-64kom): it shows the
        daemon's ctxsum setting (GET /api/ctxsum), a click writes only
        {enabled}, 새로 고침 reads the setting again, and a refused save puts
        the box back and says why. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css" };

// the page's now: a whole minute a day ago
const NOW = Math.floor(Date.now() / 60000) * 60 - 86400;
const T = NOW - 3000;
const iso = (t) => new Date(t * 1000).toISOString();

let id = 0;
const ev = (at, kind, session, extra = {}) => ({
  id: ++id, at, kind, session, pane: "", ref: `s:${session}`, refs: [],
  src: kind === "session.spawn" || kind === "session.exit" ? "daemon" : kind === "respond" ? "timeline" : "dashboard",
  ...extra,
});
const kid = (at, s) => ev(at, "session.open", s, { refs: ["parent:a"] });
// a alternates with c, d, b every 15 s: long moves close together in x,
// two runs of them 3 minutes apart
const alternate = (t0) => ["a", "c", "a", "d", "a", "b", "a", "c", "a", "d", "a", "b"]
  .map((s, i) => (s === "a" ? ev(t0 + 15 * i, "session.open", "a") : kid(t0 + 15 * i, s)));
const EVENTS = [
  ev(T - 30, "session.spawn", "z", { refs: ["parent:a"] }),    // never visited: a thin row under a
  ev(T - 20, "session.spawn", "w"),                              // never visited, no visited ancestor
  kid(T, "b"),
  ev(T + 100, "session.open", "g"),                              // its parent zz is not visited: a root
  ev(T + 300, "session.open", "a"),
  ...alternate(T + 300).slice(1),
  ...alternate(T + 645),
  // after a silence of 15 minutes: e (parent from its record), then six
  // rows climbed one by one at one x
  ev(T + 2080, "session.open", "e"),
  ...["v1", "v2", "v3", "v4", "v5", "v6"].map((s, i) => kid(T + 2100 + i, s)),
  ev(T + 2106, "session.open", "a"),
  // a move of five rows (a -> v2): the jump marks' old boundary, now a line
  ev(T + 2200, "session.open", "v2"),
];
const EDGES = [
  { at: T + 1, from: "session:a", rel: "spawned", to: "session:b", src: "code", conf: null },
  { at: T + 400, from: "session:c", rel: "follows", to: "session:d", src: "model", conf: 0.5 },
  { at: T + 600, from: "session:c", rel: "mentions", to: "session:d", src: "code", conf: null },
];
const STATS = {
  edges: { code: { spawned: 1, mentions: 1 }, model: { follows: 1 } },
  unresolved: [{ day: "x", src: "code", kind: "issue", count: 3, sample: "x-zz" }],
};
const TIMELINE = {
  sessions: { e: { status: "idle", parent: "a" }, g: { status: "idle", parent: "zz" }, d: { status: "exited" } },
  events: [], spans: [],
  decisions: [
    { key: "d-old", session: "a", source: "thread", t: iso(T - 3 * 86400), t_close: null, state: "open", title: "오래된 질문" },
    { key: "d-now", session: "a", source: "ask", t: iso(T + 500), t_close: null, state: "open", title: "이 기간에 열린 질문" },
    { key: "d-exited", session: "d", source: "gate", t: iso(T + 500), t_close: null, state: "open", title: "종료된 세션" },
    { key: "d-ign", session: "c", source: "gate", t: iso(T + 500), t_close: null, state: "open", ignored: true, title: "무시됨" },
  ],
};

// 9. p visited; k1, k2 quiet children (fold), k3 with an open wait, k4
// with a drawn reference, k5 with a child k6 of its own
const F0 = NOW - 1800;
const FOLD = {
  events: [
    ev(F0, "session.open", "p"),
    ...["k1", "k2", "k3", "k4", "k5"].map((s, i) => ev(F0 + 60 + 30 * i, "session.spawn", s, { refs: ["parent:p"] })),
    ev(F0 + 400, "session.spawn", "k6", { refs: ["parent:k5"] }),
    ev(F0 + 600, "session.exit", "k1"), ev(F0 + 700, "session.exit", "k2"),
    ev(F0 + 900, "session.open", "p"),
  ],
  edges: [{ at: F0 + 500, from: "session:k4", rel: "blocks", to: "session:p", src: "code", conf: null }],
  timeline: { sessions: {}, events: [], spans: [],
    decisions: [{ key: "d-k3", session: "k3", source: "ask", t: iso(F0 + 200), t_close: null, state: "open", title: "k3의 질문" }] },
};

// 12. the person's own thread messages no agent answered (claunch-5cijd.27):
// the daemon's user_waits, apart from the decisions -- one on a in this
// range, one on a from an earlier day, one on the exited d (not listed);
// and one on a an agent answered 25 minutes later (SCOPE ADD: dimmed, not
// counted)
const uw = (key, session, t, body, thread, title, answered = null) => ({ key, session, t: iso(t), title: `[${title}] 사용자`, body, thread, thread_title: title, seq: Number(key.split(":")[2]), answered: answered == null ? null : iso(answered) });
const MINE = { ...TIMELINE, user_waits: [
  uw("umsg:th-9:4", "a", T + 900, "사용자가 쓴 메시지 앞부분", "th-9", "작업 스레드"),
  uw("umsg:th-8:2", "a", T - 2 * 86400, "이틀 전 메시지", "th-8", "옛 스레드"),
  uw("umsg:th-7:1", "d", T + 900, "종료된 세션에 쓴 메시지", "th-7", "끝난 스레드"),
  uw("umsg:th-9:2", "a", T + 600, "답을 받은 메시지", "th-9", "작업 스레드", T + 600 + 1500),
] };

// 13. thread messages (claunch-5cijd.32): the person's on a, two agent
// reports on a 10 s apart (one mark ×2), b's as a guest in a's thread (on
// b's row), an ask drawn as a wait (not drawn twice), one from two days ago;
// on c a person, an agent and a guest inside MERGE_PX (three marks)
const tm = (key, session, t, author, body, extra = {}) => ({ key, session, t: iso(t), author, body, ...extra });
const MSGS = { ...TIMELINE,
  decisions: [...TIMELINE.decisions,
    { key: "ask:th-5:6", session: "a", source: "ask", t: iso(T + 1200), t_close: null, state: "open", title: "[작업 스레드] 고르세요", payload: { thread: "th-5" } }],
  thread_msgs: [
    tm("umsg:th-5:1", "a", T + 320, "user", "사람이 쓴 메시지"),
    tm("gmsg:th-5:3", "b", T + 700, "guest", "guest의 의견", { by: "b", owner: "a" }),
    tm("tmsg:th-5:2", "a", T + 900, "agent", "에이전트 보고 하나"),
    tm("tmsg:th-5:4", "a", T + 910, "agent", "에이전트 보고 둘"),
    tm("ask:th-5:6", "a", T + 1200, "agent", "고르세요"),
    tm("umsg:th-5:0", "a", T - 2 * 86400, "user", "이틀 전"),
    // the person, an agent and a guest on one row 4 s apart, inside
    // MERGE_PX: one mark per writer kind, none hiding another
    tm("umsg:th-6:1", "c", T + 1500, "user", "사람이 묻고"),
    tm("tmsg:th-6:2", "c", T + 1504, "agent", "에이전트가 곧 답하고"),
    tm("gmsg:th-6:3", "c", T + 1508, "guest", "손님도 거들고", { by: "c", owner: "d" }),
  ],
  thread_titles: { "th-5": "작업 스레드", "th-6": "가까운 스레드" } };

// the daemon's shape_view (timeline/projection.py SHAPES): what a shaped
// read leaves of the whole view
const DECISION_FIELDS = ["key", "source", "session", "t", "t_close", "state", "title", "ignored"];
const PAYLOAD_FIELDS = ["item", "id", "thread", "cwd", "scope"];
const pick = (o, ks) => Object.fromEntries(ks.filter((k) => o && o[k] !== undefined).map((k) => [k, o[k]]));
const shapeView = (tl, shape) => {
  if (shape !== "waits" && shape !== "path") return tl;
  let decs = tl.decisions || [];
  if (shape === "waits") decs = decs.filter((d) => d.state === "open" && !d.ignored);
  const out = { shape, decisions: decs.map((d) => ({ ...pick(d, DECISION_FIELDS), payload: pick(d.payload || {}, PAYLOAD_FIELDS) })),
    user_waits: tl.user_waits || [],
    sessions: Object.fromEntries(Object.entries(tl.sessions || {}).map(([n, v]) => [n, pick(v, shape === "waits" ? ["status"] : ["status", "issue", "task", "parent"])])) };
  if (shape === "path") for (const k of ["events", "spans"]) out[k] = (tl[k] || []).map((e) => pick(e, ["session", "t"]));
  if (shape === "path") { out.thread_msgs = tl.thread_msgs || []; out.thread_titles = tl.thread_titles || {}; }
  return out;
};

let mode = "base";
const log = [];
// GET/PUT /api/ctxsum as the summary switch reads and writes it (claunch-64kom)
const summary = { enabled: false };
const sumPuts = [];
// mode "slow": every read but the waits list's light one answers SLOW_MS late
const SLOW_MS = 1500;
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  if (mode === "slow" && p.startsWith("/api/") && !req.slowed
      && !(p === "/api/timeline/view" && url.searchParams.get("shape") === "waits")) {
    req.slowed = true;
    setTimeout(() => server.emit("request", req, res), SLOW_MS);
    return;
  }
  const q = (k) => Number(url.searchParams.get(k));
  const json = (obj) => { res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" }); res.end(JSON.stringify(obj)); };
  if (p.startsWith("/api/")) {
    log.push(p + url.search);
    if (mode === "down") { res.writeHead(500, { "Content-Type": "application/json" }); res.end(JSON.stringify({ error: "daemon down" })); return; }
    const since = q("since"), until = q("until"), limit = q("limit") || 5000;
    if (p === "/api/attention/events") {
      if (mode === "trunc" && since <= T) {
        // a page all of one second: the page cannot move past it by `at`
        return json({ events: Array.from({ length: limit }, (_, k) => ({ ...EVENTS[2], id: 100000 + k })), truncated: true });
      }
      if (mode === "fold") return json({ since, until, events: FOLD.events.filter((e) => e.at >= since && e.at <= until), truncated: false });
      const rows = (mode === "empty" ? [] : mode === "one" ? [ev(NOW - 1800, "session.open", "a")] : EVENTS).filter((e) => e.at >= since && e.at <= until);
      return json({ since, until, events: rows.slice(0, limit), truncated: rows.length > limit });
    }
    if (p === "/api/refgraph/edges") {
      if (mode === "trunc") return json({ edges: Array.from({ length: limit }, () => ({ at: since, from: "issue:x", rel: "blocks", to: "issue:y", src: "code" })), nodes: {}, owners: {} });
      if (mode === "fold") return json({ edges: FOLD.edges, nodes: {}, owners: {} });
      return json({ edges: EDGES.filter((e) => e.at >= since && e.at <= until), nodes: {}, owners: {} });
    }
    if (p === "/api/refgraph/stats") return json(STATS);
    if (p === "/api/timeline/view") {
      const whole = mode === "fold" ? FOLD.timeline : mode === "mine" ? MINE : mode === "msgs" ? MSGS : TIMELINE;
      return json(mode === "noshape" ? whole : shapeView(whole, url.searchParams.get("shape")));
    }
    if (p === "/api/ctxsum") {
      if (req.method !== "PUT") return json({ settings: { enabled: summary.enabled } });
      let raw = "";
      req.on("data", (c) => { raw += c; });
      req.on("end", () => {
        const body = JSON.parse(raw || "{}");
        sumPuts.push(body);
        if (mode === "sumfail") {
          res.writeHead(400, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: "저장할 수 없습니다" }));
          return;
        }
        if ("enabled" in body) summary.enabled = body.enabled;
        json({ settings: { enabled: summary.enabled } });
      });
      return;
    }
    res.writeHead(404); res.end("{}"); return;
  }
  const file = p.startsWith("/static/") ? path.join(root, p.slice("/static/".length)) : null;
  if (!file || !fs.existsSync(file)) { res.writeHead(404); res.end("not found"); return; }
  res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
  res.end(fs.readFileSync(file));
});

const clock = (now) => { Date.now = () => now * 1000; };
const noStorage = () => { Object.defineProperty(window, "localStorage", { get() { throw new Error("storage off"); } }); };

(async () => {
  const port = await safeListen(server);
  const base = `http://127.0.0.1:${port}/static/ctxsum/index.html`;
  const browser = budgeted(await chromium.launch());
  const errors = [];
  const open = async (ctx, query) => {
    const page = await ctx.newPage();
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
    await page.goto(base + (query || ""), { waitUntil: "networkidle" });
    await page.waitForFunction(() => document.documentElement.dataset.booted === "1" && window.attnPath.st.busy === 0);
    return page;
  };
  const newCtx = async (init) => {
    const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } });
    await ctx.addInitScript(clock, NOW);
    if (init) await ctx.addInitScript(init);
    return ctx;
  };
  const eventsSince = () => log.filter((u) => u.startsWith("/api/attention/events?")).map((u) => Number(new URLSearchParams(u.split("?")[1]).get("since")));
  try {
    // 1. the range: default, ?range=, the buttons, the kept choice
    let ctx = await newCtx();
    let page = await open(ctx);
    const pressed = () => page.$$eval("#ap-ranges button", (bs) => bs.filter((b) => b.getAttribute("aria-pressed") === "true").map((b) => b.dataset.range));
    assert.deepEqual(await page.$$eval("#ap-ranges button", (bs) => bs.map((b) => b.textContent)), ["1h", "3h", "6h", "12h", "24h", "72h", "168h"]);
    assert.deepEqual(await pressed(), ["1"], "the default range is 1h");
    assert.equal(eventsSince().pop(), NOW - 3600);
    log.length = 0;
    await page.click('#ap-ranges button[data-range="3"]');
    await page.waitForFunction(() => window.attnPath.st.range === 3 && window.attnPath.st.busy === 0 && window.attnPath.st.model.hours === 3);
    assert.equal(new URL(page.url()).searchParams.get("range"), "3", "the choice is in the URL");
    assert.equal(eventsSince().pop(), NOW - 3 * 3600);
    assert.equal(JSON.parse(await page.evaluate(() => localStorage.getItem("claunch.ctxsum.path"))).range, 3, "and kept");
    await page.close();
    page = await open(ctx);
    assert.deepEqual(await pressed(), ["3"], "the kept choice opens the page");
    await page.close();
    page = await open(ctx, "?range=6");
    assert.deepEqual(await pressed(), ["6"], "?range= wins over the kept choice");
    await page.close();
    page = await open(ctx, "?range=5");
    assert.deepEqual(await pressed(), ["3"], "a range that is no preset falls back");
    const A = await page.evaluate(() => [window.attnPath.rangeOf("72", 3), window.attnPath.rangeOf(null, null), window.attnPath.rangeOf("2", "x")]);
    assert.deepEqual(A, [72, 1, 1]);
    await page.close(); await ctx.close();
    // the page works without storage
    ctx = await newCtx(noStorage);
    page = await open(ctx);
    assert.deepEqual(await pressed(), ["1"]);
    await page.click('#ap-ranges button[data-range="6"]');
    await page.waitForFunction(() => window.attnPath.st.range === 6 && window.attnPath.st.busy === 0 && window.attnPath.st.model.hours === 6);
    await page.close(); await ctx.close();

    // the 1h picture
    ctx = await newCtx();
    page = await open(ctx, "?range=1");
    const M = await page.evaluate(() => {
      const m = window.attnPath.st.model;
      return { rows: m.rows.map((r) => [r.session, r.parent, r.depth, !!r.thin, r.y, r.nodes.length, r.spawnAt]), crossings: m.crossings, width: m.width, pxPerMin: m.pxPerMin,
        gaps: m.gaps.map((g) => g.x1 - g.x0), moves: m.moves.map((mv) => ({ i: mv.i, from: mv.from.session, to: mv.to.session, rows: mv.rows, x: mv.x, lane: mv.lane,
          y0: Math.min(mv.from.y, mv.to.y), y1: Math.max(mv.from.y, mv.to.y) })),
        path: m.path.map((n) => [n.session, n.x, n.y]), folded: m.folded, jumps: m.jumps,
        aNodes: m.nodes.filter((n) => n.session === "a").map((n) => [n.at, n.x]), pathShown: m.pathShown };
    });

    // 2. the axis: linear between folds, folds at most GAP_SHARE of the width
    const a = M.aNodes.filter(([t]) => t >= T + 300 && t <= T + 465);
    for (let k = 1; k < a.length; k++)
      assert.ok(Math.abs((a[k][1] - a[k - 1][1]) - (a[k][0] - a[k - 1][0]) / 60 * M.pxPerMin) < 0.2, "x is linear in time");
    assert.equal(M.gaps.length, 3, "the silence before, the one of 15 minutes, the one after");
    const W = M.width - 290;
    assert.ok(M.gaps.every((w) => w <= 30.01), `a fold is at most GAP_PX: ${M.gaps}`);
    assert.ok(M.gaps.reduce((s, w) => s + w, 0) <= 0.2 * W + 0.01, "the folds take at most GAP_SHARE");

    // 3. the rows
    assert.deepEqual(M.rows.map(([s]) => s), ["a", "v6", "v5", "v4", "v3", "v2", "v1", "e", "d", "c", "z", "b", "g"],
      "a's children by their branch point, latest first (z at its spawn, b before its first node); the root g last (the latest attention on top)");
    const idx = new Map(M.rows.map(([s], k) => [s, k]));
    for (const [s, p, depth] of M.rows) {
      if (!p) { assert.equal(depth, 0, s); continue; }
      assert.ok(idx.get(p) < idx.get(s), `${p} before ${s}`);
      assert.equal(depth, M.rows[idx.get(p)][2] + 1, s);
    }
    assert.equal(M.rows[idx.get("e")][1], "a", "e's parent is read from its session record");
    assert.equal(M.rows[idx.get("g")][1], null, "g's parent zz is not visited: g is a root");
    assert.deepEqual(M.crossings, [], "no fork curve crosses a row");
    // z, never visited, has a thin row under a (d26-spawnmark): THIN_DY from
    // the row above, no node, a fork curve from a at its spawn
    const TD = await page.evaluate(() => [window.attnPath.THIN_DY, window.attnPath.ROW_DY]);
    assert.deepEqual(TD, [24, 46]);
    const zr = M.rows[idx.get("z")];
    assert.deepEqual([zr[1], zr[3], zr[5], zr[6]], ["a", true, 0, T - 30], "z: parent a, thin, no node, forked at its spawn");
    assert.deepEqual(M.rows.filter((r) => r[3]).map((r) => r[0]), ["z"], "only z is thin");
    for (let k = 1; k < M.rows.length; k++)
      assert.equal(M.rows[k][4] - M.rows[k - 1][4], M.rows[k][3] || M.rows[k - 1][3] ? TD[0] : TD[1], `row gap above ${M.rows[k][0]}`);
    assert.equal(await page.$$eval('g.node[data-session="z"]', (e) => e.length), 0);
    assert.equal(await page.evaluate(() => window.attnPath.st.model.height), M.rows[M.rows.length - 1][4] + 40, "the picture ends 40 px below its last row");
    assert.ok(await page.$('g.branch.thin[data-session="z"][data-parent="a"] path.fork'), "z's fork curve");
    assert.ok(await page.$('svg.names text.lane-name.thin[data-session="z"]'), "z's thin name");
    assert.equal(await page.$$eval("svg.names text.folded-n, g.mark.mk-spawn, .mk-spawn", (e) => e.length), 0, "no folded count, no spawn mark");
    // its name and its fork take the session and spawn tooltips
    await page.focus('svg.names text.lane-name[data-session="z"]');
    assert.equal(await page.$eval('svg.names text.lane-name[data-session="z"]', (e) => e.dataset.tipKind), "session");
    assert.match(await page.$eval("#ap-tip", (e) => e.textContent), /\bz\b/, "the thin name's tooltip is z's");
    await page.keyboard.press("Escape");
    await page.focus('g.branch[data-session="z"] path.fork');
    assert.match(await page.$eval("#ap-tip", (e) => e.textContent), /spawn[\s\S]*\bz\b/, "the fork's tooltip names z");
    await page.keyboard.press("Escape");
    // a thin row whose spawn is before the range forks just before its
    // first record, and its fork says so
    const pre = await page.evaluate(() => {
      const e = (id, at, kind, s, src = "dashboard") => ({ id, at, kind, session: s, src, refs: [] });
      const m = window.attnPath.buildModel({ since: 0, until: 3600, hours: 1, events: [e(1, 100, "session.open", "p"), e(2, 400, "session.exit", "q", "daemon"), e(3, 900, "session.open", "p")],
        timeline: { sessions: { q: { parent: "p" } } } }, [], { width: 800 });
      const q = m.rows.find((r) => r.session === "q");
      return q && { thin: !!q.thin, parent: q.parent, spawnAt: q.spawnAt, before: q.spawnBefore, lead: Math.round(q.fx - q.bx) };
    });
    assert.deepEqual(pre, { thin: true, parent: "p", spawnAt: null, before: true, lead: 18 });
    assert.deepEqual(M.folded, ["w"]);
    assert.equal(await page.$eval("#ap-folded summary", (e) => e.textContent), "주의 경로가 지나지 않은 그 밖 1개 세션");
    const names = await page.$$eval("svg.names text.lane-name", (els) => els.map((e) => e.textContent));
    assert.equal(names[1], "\u00a0\u00a0v6", "a child's name is indented by its depth");
    // no text box runs into another text box or a node; all inside
    const overlaps = await page.$$eval("svg.tree-svg", (svgs) => svgs.flatMap((svg) => {
      const boxes = [...svg.querySelectorAll("text, .nd")].filter((e) => !e.closest(".tick")).map((e) => {
        const b = e.getBBox();
        return { what: e.tagName === "text" ? `"${e.textContent}"` : `node ${e.closest(".node").dataset.session}`, text: e.tagName === "text",
          x0: b.x, y0: b.y, x1: b.x + b.width, y1: b.y + b.height, node: e.closest(".node") };
      });
      const hit = [];
      for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
        const p = boxes[i], o = boxes[j];
        if (!p.text && !o.text) continue;
        if (p.node && p.node === o.node && (!p.text || !o.text)) continue;
        if (p.x0 < o.x1 - 0.5 && o.x0 < p.x1 - 0.5 && p.y0 < o.y1 - 0.5 && o.y0 < p.y1 - 0.5) hit.push(`${p.what} × ${o.what}`);
      }
      return hit;
    }));
    assert.deepEqual(overlaps, []);
    const outside = await page.$$eval("svg.tree-svg, svg.names", (svgs) => svgs.flatMap((svg) => {
      const w = Number(svg.getAttribute("width")), h = Number(svg.getAttribute("height"));
      return [...svg.querySelectorAll("text, .nd")].map((e) => [e, e.getBBox()])
        .filter(([, b]) => b.x < 0 || b.y < 0 || b.x + b.width > w + 0.5 || b.y + b.height > h + 0.5).map(([e]) => e.textContent || e.tagName);
    }));
    assert.deepEqual(outside, []);

    // 4. MERGE_PX: one row, one shape, 13.5 px apart is one node, 14.5 is two
    const merged = await page.evaluate(() => [113.5, 114.5].map((t2) => {
      const e = (id, at, s) => ({ id, at, kind: "session.open", session: s, src: "dashboard", refs: [] });
      const m = window.attnPath.buildModel({ since: 0, until: 600, hours: 1, events: [e(1, 100, "p"), e(2, 105, "q"), e(3, t2, "p")] },
        [], { width: 600 });
      return m.nodes.filter((n) => n.session === "p").map((n) => n.n);
    }));
    assert.deepEqual(merged, [[2], [1, 1]]);

    // 5. every move between two rows is drawn, the line unbroken
    // (claunch-5cijd.26): no jump marks, one subpath
    assert.equal(M.jumps, undefined, "the model has no jumps");
    const want = [];
    for (let i = 1; i < M.path.length; i++) if (M.path[i][2] !== M.path[i - 1][2]) want.push(i);
    assert.deepEqual(M.moves.map((mv) => mv.i), want, "a move for every change of row");
    assert.deepEqual(M.moves.filter((mv) => mv.from === "a" && mv.to === "v2").map((mv) => mv.rows), [5], "five rows apart is a line now");
    assert.ok(M.moves.filter((mv) => mv.rows >= 5).length >= 20, "the alternation's long moves are lines");
    const d = await page.$eval("svg.tree-svg path.attn", (e) => e.getAttribute("d"));
    assert.equal((d.match(/M/g) || []).length, 1, "the path is one unbroken line");
    assert.equal(await page.$$eval("g.jump, g.jump-dense, .jump-stub, #ap-jump-pop", (e) => e.length), 0);
    // two vertical moves closer than JUMP_X over overlapping rows step apart
    const [JX, LANES] = await page.evaluate(() => [window.attnPath.JUMP_X, window.attnPath.MOVE_LANES]);
    assert.equal(JX, 4);
    const clashes = [];
    for (let p = 0; p < M.moves.length; p++) for (let q = p + 1; q < M.moves.length; q++) {
      const a = M.moves[p], b = M.moves[q];
      if (Math.abs(a.x - b.x) < JX - 1e-6 && a.y0 < b.y1 && b.y0 < a.y1) clashes.push(`${a.from}->${a.to} × ${b.from}->${b.to}`);
    }
    assert.deepEqual(clashes, [], "no two vertical moves read as one line");
    const stepped = M.moves.filter((mv) => mv.lane);
    assert.ok(stepped.length > 0, "the alternation makes moves step aside");
    assert.ok(M.moves.every((mv) => Math.abs(mv.lane) <= LANES));
    for (const mv of stepped) {
      const [, x0] = M.path[mv.i - 1], [, x1] = M.path[mv.i];
      assert.ok(Math.abs(mv.x - ((x0 + x1) / 2 + mv.lane * JX)) < 1e-6, `${mv.from}->${mv.to} at its lane`);
      assert.ok(d.includes(`L${Math.round(mv.x * 10) / 10},`), `the line runs down at the stepped x of ${mv.from}->${mv.to}`);
    }

    // 8. legend, waits, rels, the unresolved tally, the tree link
    // the legend is folded to one line by default (claunch-5cijd.31): the
    // toggle and a summary of what it holds and which references show
    const fold0 = await page.evaluate(() => ({ body: document.querySelector("#ap-legend-body").hidden,
      exp: document.querySelector("#ap-legend .lg-toggle").getAttribute("aria-expanded"),
      sum: document.querySelector("#ap-legend .lg-sum").textContent, h: document.querySelector("#ap-legend").offsetHeight }));
    assert.equal(fold0.body, true, "the legend starts folded");
    assert.equal(fold0.exp, "false");
    assert.match(fold0.sum, /^범례 항목 \d+개 · 표시할 참조 \d+\/\d+종: /);
    assert.ok(fold0.h < 40, `the folded legend is one line: ${fold0.h}px`);
    // the waits list has no scroll of its own (d31): it scrolls with the page
    assert.deepEqual(await page.$eval("#ap-waits", (e) => { const cs = getComputedStyle(e); return [cs.overflowY, cs.position]; }), ["visible", "static"]);
    await page.click("#ap-legend .lg-toggle");
    assert.equal(await page.$eval("#ap-legend-body", (e) => e.hidden), false, "the toggle opens it");
    assert.equal(await page.$eval("#ap-legend .lg-toggle", (e) => e.getAttribute("aria-expanded")), "true");
    assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem("claunch.ctxsum.path")).legend), true, "the opened legend is kept");
    const legend = await page.$eval("#ap-legend", (e) => e.textContent);
    for (const word of ["작업 중(활동 간격 ≤10분 기준 추정)", "사용자의 주의 경로", "얇은 행: 주의 경로가 지나지 않은 세션",
      "10분 넘는 공백(접음)", "가로: 범위 1시간 선형", "참조(모델 추정"])
      assert.ok(legend.includes(word), word);
    for (const gone of ["떨어진 이동", "접힌 세션"]) assert.ok(!legend.includes(gone), `the legend no longer says ${gone}`);
    assert.deepEqual(await page.$$eval("#ap-waits-list > li", (els) => els.map((e) => e.className || e.dataset.session)), ["a", "older"]);
    const waitsText = await page.$eval("#ap-waits-list", (e) => e.textContent);
    assert.ok(waitsText.includes("이 기간에 열린 질문") && !waitsText.includes("종료된 세션") && !waitsText.includes("무시됨"));
    assert.match(await page.$eval(".prior-wait", (e) => e.textContent), /^이전부터 대기 1건 · 세션 1개/);
    assert.equal(await page.$eval("#ap-unresolved", (e) => e.textContent), "미확인 참조(그리지 않음): issue 3");
    assert.equal(await page.$$eval('g.mark[data-rel="follows"]', (els) => els.length), 1);
    assert.equal(await (await page.$('#ap-legend input[data-rel="mentions"]')).isChecked(), false);
    await page.click('#ap-legend input[data-rel="mentions"]');
    await page.waitForFunction(() => document.querySelectorAll('g.mark[data-rel="mentions"]').length === 1);
    assert.equal(await page.$eval("#ap-tree-link", (e) => e.getAttribute("href")), "tree.html");
    assert.equal(await page.$eval("#ap-notice", (e) => e.hidden), true);

    // the legend's hover (claunch-5cijd.23 d23-legend-hover): resting on an
    // item keeps its use and fades the rest; leaving brings the rest back;
    // a box's click still filters
    const lgState = () => page.evaluate(() => {
      const svg = document.querySelector(".tree-svg");
      const op = (el) => Number(getComputedStyle(el).opacity);
      return { dim: svg.classList.contains("lg-dim"),
        wait: [...svg.querySelectorAll(".st-wait")].map(op), nodes: [...svg.querySelectorAll(".nd")].map(op),
        on: document.querySelector("#ap-legend .lg.lg-on")?.dataset.lg || null };
    });
    const lg0 = await lgState();
    assert.ok(lg0.wait.length > 0 && lg0.nodes.length > 0, `the fixture draws wait lines and nodes: ${JSON.stringify(lg0)}`);
    // the fade waits LG_DELAY after the pointer arrives: note when the
    // item's mouseover came and when the drawing first faded
    await page.evaluate(() => {
      const t = (window.__lgT = { over: null, dim: null });
      document.querySelector("#ap-legend").addEventListener("mouseover", (e) => {
        if (t.over == null && e.target.closest('.lg[data-lg="wait"]')) t.over = performance.now();
      }, true);
      new MutationObserver(() => {
        if (t.dim == null && document.querySelector(".tree-svg.lg-dim")) t.dim = performance.now();
      }).observe(document.querySelector("#ap-chart"), { attributes: true, subtree: true, attributeFilter: ["class"] });
    });
    await page.hover('#ap-legend [data-lg="wait"]');
    await page.waitForFunction(() => document.querySelector(".tree-svg").classList.contains("lg-dim"), null, { timeout: HARNESS_TIMEOUT });
    const lgT = await page.evaluate(() => window.__lgT);
    assert.ok(lgT.over != null && lgT.dim - lgT.over >= 140, `the fade comes about 150 ms after the pointer: ${JSON.stringify(lgT)}`);
    const held = await lgState();
    assert.equal(held.on, "wait");
    assert.ok(held.wait.every((o) => o === 1), `the wait lines stay: ${held.wait}`);
    assert.ok(held.nodes.every((o) => o < 0.5), `the nodes fade: ${held.nodes}`);
    // a redraw (a ledger push, the poll) keeps the emphasis while the item is held
    const drawn0 = await page.evaluateHandle(() => document.querySelector(".tree-svg"));
    await page.evaluate(() => window.attnPath.refresh());
    const redrawn = await page.evaluate((old) => {
      const svg = document.querySelector(".tree-svg");
      return { fresh: svg !== old, dim: svg.classList.contains("lg-dim"), on: svg.querySelectorAll(".st-wait.lg-on").length,
        item: document.querySelector("#ap-legend .lg.lg-on")?.dataset.lg || null };
    }, drawn0);
    assert.ok(redrawn.fresh, "refresh drew a new picture");
    assert.ok(redrawn.dim && redrawn.on === held.wait.length && redrawn.item === "wait", `the emphasis outlives the redraw: ${JSON.stringify(redrawn)}`);
    await page.mouse.move(1, 1);
    await page.waitForFunction(() => !document.querySelector(".tree-svg").classList.contains("lg-dim"), null, { timeout: HARNESS_TIMEOUT });
    const back = await lgState();
    assert.ok(back.nodes.every((o) => o === 1) && back.on === null, "leaving the item brings the rest back");
    // a pointer passing over an item faster than the delay fades nothing
    await page.hover('#ap-legend [data-lg="read"]');
    await page.mouse.move(1, 1);
    await new Promise((r) => setTimeout(r, 300));
    assert.equal((await lgState()).dim, false, "a pass over the legend fades nothing");
    await page.close();
    // the opened legend stays open on the next visit; folding it again is kept too
    page = await open(ctx, "");
    assert.equal(await page.$eval("#ap-legend-body", (e) => e.hidden), false, "the legend opens as it was left");
    await page.click("#ap-legend .lg-toggle");
    assert.equal(await page.$eval("#ap-legend-body", (e) => e.hidden), true);
    await page.close();
    page = await open(ctx, "");
    assert.equal(await page.$eval("#ap-legend-body", (e) => e.hidden), true, "a folded legend stays folded");
    await page.close();

    // 5. past PATH_MAX_HOURS: the nodes, no path, no moves
    page = await open(ctx, "?range=12");
    assert.deepEqual(await page.evaluate(() => [window.attnPath.st.model.pathShown, document.querySelectorAll("svg.tree-svg path.attn").length,
      window.attnPath.st.model.moves.length, document.querySelectorAll("g.node").length > 0]), [false, 0, 0, true]);
    assert.match(await page.$eval('#ap-legend [data-lg="attn"]', (e) => e.textContent), /6시간 넘는 범위에서는 숨김, 노드만/);
    await page.close();
    page = await open(ctx, "?range=6");
    assert.equal(await page.evaluate(() => window.attnPath.st.model.pathShown), true, "6h still draws the path");
    await page.close();

    // 7. reads that cannot be whole
    mode = "trunc"; log.length = 0;
    page = await open(ctx, "?range=1");
    const note = await page.$eval("#ap-notice", (e) => (e.hidden ? "" : e.textContent));
    assert.match(note, /한 초 안에 주의 사건이 5000건을 넘는 때가 있어 그 초의 나머지를 건너뛰었습니다/);
    assert.match(note, /참조 간선이 10분 안에 5000건을 넘는 구간이 있어 그 구간의 일부만 그렸습니다/);
    assert.doesNotMatch(note, /100000건을 넘어/, "one lost second is not a range read short");
    const ev2 = log.filter((u) => u.startsWith("/api/attention/events?")).map((u) => new URLSearchParams(u.split("?")[1]));
    assert.deepEqual(ev2.map((s) => Number(s.get("since"))), [NOW - 3600, T, T + 1], "the page reads the last second again, then skips the full second and goes on");
    const spans = log.filter((u) => u.startsWith("/api/refgraph/edges?")).map((u) => { const s = new URLSearchParams(u.split("?")[1]); return Number(s.get("until")) - Number(s.get("since")); });
    assert.equal(spans.length, 15, "3600 s halved down to EDGE_SPLIT_MIN: 1 + 2 + 4 + 8 reads");
    assert.equal(Math.min(...spans), 450);
    mode = "base";
    await page.close();

    // 8. the legend's scale is the px per minute of the unfolded axis: a range
    // without events folds nothing (the whole width over the range), a range
    // of one event folds the silences before and after it (claunch-5cijd.18)
    for (const [m0, folds] of [["empty", 0], ["one", 2]]) {
      mode = m0;
      page = await open(ctx, "?range=1");
      const S = await page.evaluate(() => {
        const m = window.attnPath.st.model;
        return { legend: document.querySelector('#ap-legend [data-lg="scale"]').textContent, pxPerMin: m.pxPerMin, axisX: m.axisX,
          gaps: m.gaps.map((g) => [g.a, g.b, g.x0, g.x1]), since: m.since, until: m.until, ticks: m.ticks.length };
      });
      const livePx = S.axisX[1] - S.axisX[0] - S.gaps.reduce((s, g) => s + g[3] - g[2], 0);
      const liveMin = (S.until - S.since - S.gaps.reduce((s, g) => s + g[1] - g[0], 0)) / 60;
      // an empty range: the whole axis over the range's minutes, whatever it folded
      const want = m0 === "empty" ? (S.axisX[1] - S.axisX[0]) / ((S.until - S.since) / 60) : livePx / liveMin;
      assert.ok(Math.abs(S.pxPerMin - want) < 0.05, `${m0}: scale ${S.pxPerMin} is the unfolded px per minute ${want}`);
      const shown = Number(/분당 ([0-9.]+)px/.exec(S.legend)[1]);
      assert.ok(Math.abs(shown - want) <= 0.05, `${m0}: the legend shows ${shown}, the axis is ${want} px per minute`);
      assert.equal(S.gaps.length, folds, `${m0}: folds`);
      if (m0 === "empty") {
        assert.ok(S.ticks > 0, "an empty range still has its ticks");
      }
      await page.close();
    }
    mode = "base";

    // 9. folding the quiet thin rows (SCOPE ADD 2)
    mode = "fold";
    const rowsNow = () => page.evaluate(() => window.attnPath.st.model.rows.map((r) => [r.session, r.parent, !!r.thin, !!r.fold, r.fold ? r.members.map((k) => k.session) : null]));
    page = await open(ctx, "?range=1");
    let R = await rowsNow();
    const fr = R.find((r) => r[3]);
    assert.deepEqual(fr, ["fold:p", "p", true, true, ["k1", "k2"]], "k1, k2 fold into one row under p");
    assert.deepEqual(R.filter((r) => r[2] && !r[3]).map((r) => r[0]).sort(), ["k3", "k4", "k5", "k6"],
      "an open wait (k3), a drawn reference (k4), a row under it (k5) and a lone child (k6) keep their own rows");
    assert.equal(R.length, 6, "p, the fold row, k3..k6");
    assert.deepEqual(await page.evaluate(() => window.attnPath.st.model.foldGroups), [{ parent: "p", n: 2, expanded: false, sessions: ["k1", "k2"] }]);
    assert.equal(await page.$eval('svg.names text.lane-name.fold[data-parent="p"]', (e) => e.textContent.trim()), "+2개 자식");
    assert.equal(await page.$eval('svg.names .fold-btn[data-fold="p"]', (e) => [e.textContent, e.getAttribute("aria-expanded")].join()), "▸,false");
    assert.deepEqual(await page.$$eval('g.branch.fold[data-session="fold:p"] path.fork', (els) => els.map((e) => e.dataset.child)), ["k1", "k2"], "each child's fork on the fold row");
    assert.equal(await page.$$eval('g.branch.fold[data-session="fold:p"] line.exit', (els) => els.length), 2, "and each child's exit");
    await page.focus('svg.names text.lane-name.fold');
    await page.waitForSelector("#ap-tip:not([hidden])");
    const ftip = await page.$eval("#ap-tip", (e) => [e.textContent, [...e.querySelectorAll("a")].map((a) => a.getAttribute("href"))]);
    assert.match(ftip[0], /접힌 자식[\s\S]*자식 2개[\s\S]*k1[\s\S]*k2/);
    assert.ok(ftip[1].some((h) => /#\/s\/k1$/.test(h)) && ftip[1].some((h) => /#\/s\/k2$/.test(h)), "the tooltip links each child");
    await page.keyboard.press("Escape");
    // every name sits on its own row's line (the names column and the
    // picture agree on each row's y), and no two names overlap
    const layout = () => page.evaluate(() => {
      const m = window.attnPath.st.model;
      const nTop = document.querySelector("svg.names").getBoundingClientRect().top;
      const tTop = document.querySelector("svg.tree-svg").getBoundingClientRect().top;
      const mid = (el) => { const b = el.getBoundingClientRect(); return (b.top + b.bottom) / 2; };
      const off = [];
      for (const r of m.rows) {
        const name = document.querySelector(`svg.names text.lane-name[data-session="${CSS.escape(r.session)}"]`);
        const bb = name && name.getBoundingClientRect();
        if (!name || !(bb.top <= nTop + r.y && nTop + r.y <= bb.bottom)) off.push(`name ${r.session}`);
        const g = document.querySelector(`g.branch[data-session="${CSS.escape(r.session)}"]`);
        for (const el of [...g.querySelectorAll("line.st"), ...document.querySelectorAll(`g.node[data-session="${CSS.escape(r.session)}"]`)])
          if (Math.abs(mid(el) - (tTop + r.y)) > 3) off.push(`line ${r.session}`);
        const ln = g.querySelector("line.st");
        if (name && ln && !(bb.top - nTop <= mid(ln) - tTop && mid(ln) - tTop <= bb.bottom - nTop)) off.push(`pair ${r.session}`);
      }
      const boxes = [...document.querySelectorAll("svg.names text.lane-name")].map((e) => { const b = e.getBoundingClientRect(); return [b.top, b.bottom, e.dataset.session]; }).sort((a, b) => a[0] - b[0]);
      for (let i = 1; i < boxes.length; i++) if (boxes[i][0] < boxes[i - 1][1] - 0.5) off.push(`overlap ${boxes[i - 1][2]}/${boxes[i][2]}`);
      return { off, scroll: window.scrollY };
    });
    const ANIM_MS = await page.evaluate(() => window.attnPath.ANIM.move + 100);
    assert.deepEqual((await layout()).off, [], "folded: names on their rows, none overlapping");
    // ▸ opens: k1, k2 thin rows of their own, ▾ on p, the choice kept
    const y0 = await page.evaluate(() => window.scrollY);
    await page.click('svg.names .fold-btn[data-fold="p"]');
    await page.waitForTimeout(ANIM_MS);
    const L = await layout();
    assert.deepEqual(L.off, [], "opened: names on their rows, none overlapping");
    assert.equal(L.scroll, y0, "opening does not scroll the page");
    R = await rowsNow();
    assert.equal(R.filter((r) => r[3]).length, 0, "no fold row once opened");
    assert.deepEqual(R.filter((r) => r[2]).map((r) => r[0]).sort(), ["k1", "k2", "k3", "k4", "k5", "k6"]);
    assert.equal(await page.$eval('svg.names .fold-btn[data-fold="p"]', (e) => [e.textContent, e.getAttribute("aria-expanded")].join()), "▾,true");
    assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("claunch.ctxsum.path"))).expanded, ["p"]);
    await page.close();
    page = await open(ctx, "?range=1");
    assert.equal((await rowsNow()).filter((r) => r[3]).length, 0, "opened on the next visit too");
    // ▾ (by keyboard) folds them again
    await page.focus('svg.names .fold-btn[data-fold="p"]');
    await page.keyboard.press("Enter");
    assert.deepEqual((await rowsNow()).find((r) => r[3]), ["fold:p", "p", true, true, ["k1", "k2"]]);
    await page.waitForTimeout(ANIM_MS);
    assert.deepEqual((await layout()).off, [], "folded again: names on their rows");
    assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("claunch.ctxsum.path"))).expanded, []);
    await page.close();
    mode = "base";
    await ctx.close();

    // 10. the waits list before the picture: the light answer draws it while
    // the four reads wait SLOW_MS
    mode = "slow"; log.length = 0;
    ctx = await newCtx();
    page = await ctx.newPage();
    page.on("pageerror", (e) => errors.push(String(e)));
    const t0 = Date.now();
    await page.goto(base + "?range=1");
    await page.waitForFunction(() => document.querySelectorAll("#ap-waits-list li[data-session]").length > 0);
    const early = await page.evaluate(() => ({
      waits: [...document.querySelectorAll("#ap-waits-list > li")].map((e) => e.className || e.dataset.session),
      count: document.querySelector("#ap-waits-count").textContent,
      chart: !!document.querySelector("#ap-chart svg"),
      booted: document.documentElement.dataset.booted || "",
    }));
    assert.ok(Date.now() - t0 < SLOW_MS, `the list came before the slow reads (${Date.now() - t0} ms)`);
    assert.deepEqual(early, { waits: ["a", "older"], count: "2", chart: false, booted: "" }, "the list is drawn, the picture is not yet");
    await page.waitForFunction(() => document.documentElement.dataset.booted === "1" && window.attnPath.st.busy === 0);
    assert.ok(await page.$("#ap-chart svg"), "the picture follows");
    assert.deepEqual(await page.$$eval("#ap-waits-list > li", (els) => els.map((e) => e.className || e.dataset.session)), ["a", "older"], "the picture's draw keeps the same list");
    assert.equal(await page.evaluate(() => window.attnPath.st.waitsEarly), 1);
    const views = log.filter((u) => u.startsWith("/api/timeline/view?")).map((u) => new URLSearchParams(u.split("?")[1]).get("shape")).sort();
    assert.deepEqual(views, ["path", "waits"], "one light read and the picture's");
    // a later read (a poll's) reads no light answer: the list is on the page
    log.length = 0;
    await page.evaluate(() => window.attnPath.refresh(["timeline"]));
    assert.deepEqual(log.filter((u) => u.startsWith("/api/timeline/view?")).map((u) => new URLSearchParams(u.split("?")[1]).get("shape")), ["path"]);
    await page.close();
    mode = "base";
    await ctx.close();

    // 11. a daemon that ignores shape: both reads get the whole view
    const drawn = async () => {
      const c = await newCtx();
      const pg = await open(c, "?range=1");
      const out = await pg.evaluate(() => ({
        waits: document.querySelector("#ap-waits-list").innerHTML,
        count: document.querySelector("#ap-waits-count").textContent,
        rows: window.attnPath.st.model.rows.map((r) => [r.session, r.y, !!r.thin, r.parent || null]),
        nodes: window.attnPath.st.model.nodes.length,
        marks: window.attnPath.st.model.marks.map((m) => [m.kind, m.session, Math.round(m.x)]),
        early: window.attnPath.st.waitsEarly,
      }));
      await pg.close(); await c.close();
      return out;
    };
    log.length = 0;
    const shaped = await drawn();
    assert.ok(log.some((u) => u.includes("shape=waits")) && log.some((u) => u.includes("shape=path")));
    mode = "noshape";
    const whole = await drawn();
    mode = "base";
    assert.ok(shaped.rows.length > 0 && shaped.count === "2");
    assert.deepEqual(whole, shaped, "the whole view draws what the shaped answers draw");

    // 12. the person's unanswered thread messages are waits of their own
    // direction (claunch-5cijd.27): the 「내 메시지」 badge, its session, the
    // thread, the message's start, all leading to that thread; its own colour;
    // an exited session's is out; an earlier day's folds with the older ones
    mode = "mine";
    {
      const c = await newCtx();
      const pg = await open(c, "?range=1");
      const li = await pg.$$eval("#ap-waits-list li[data-session]", (els) => els.map((e) => ({
        session: e.dataset.session, dir: e.dataset.dir, src: e.querySelector(".w-src").textContent,
        title: e.querySelector(".w-title").textContent, thread: e.querySelector(".w-thread")?.textContent || null,
        older: !!e.closest("li.older"), done: e.dataset.done === "1",
        doneText: e.querySelector(".w-done")?.textContent || null, opacity: Number(getComputedStyle(e).opacity),
        doneLines: e.querySelector(".w-done")?.getClientRects().length || 0,
        hrefs: [...e.querySelectorAll("a.tip-link")].map((a) => a.getAttribute("href")) })));
      const mine = li.filter((w) => w.dir === "mine" && !w.done);
      // the answered one stays, dimmed, with how long its answer took
      const done = li.filter((w) => w.done);
      assert.deepEqual(done.map((w) => [w.session, w.title, w.thread, w.older, w.doneText]),
        [["a", "답을 받은 메시지", "작업 스레드", false, "답 받음 · 25분"]], `the answered message: ${JSON.stringify(done)}`);
      assert.ok(done[0].opacity < 0.7 && mine[0].opacity === 1, "the answered message is dimmed, the waiting one is not");
      // a narrow list wrapped it mid-word (「답 받 / 음 · 0분」, the live capture)
      assert.equal(done[0].doneLines, 1, "the answered label stays on one line");
      // the open ones first, the answered under every open one of the range
      // (th-8ee12f m-90564f09): by time alone the answered one (T+600) would
      // sit above the open ask (T+500)
      const range = li.filter((w) => !w.older);
      const lastOpen = Math.max(...range.map((w, i) => (w.done ? -1 : i)));
      const firstDone = range.findIndex((w) => w.done);
      assert.ok(firstDone > lastOpen, `the answered come after every open one: ${JSON.stringify(range.map((w) => [w.dir, w.title, w.done]))}`);
      assert.ok(done[0].hrefs.some((h) => h.endsWith("#/s/a?pane=threads&item=th-9")), "it leads to its thread too");
      assert.deepEqual(mine.map((w) => [w.session, w.title, w.thread, w.older]),
        [["a", "사용자가 쓴 메시지 앞부분", "작업 스레드", false], ["a", "이틀 전 메시지", "옛 스레드", true]],
        `the person's open messages, an exited session's left out: ${JSON.stringify(li)}`);
      assert.ok(mine.every((w) => w.src === "내 메시지"));
      assert.ok(li.filter((w) => w.dir === "ask").length === 2, "the agents' waits stay, marked the other way");
      const [now] = mine;
      assert.ok(now.hrefs.some((h) => h.endsWith("#/s/a?pane=threads&item=th-9")), `the badge, thread and text lead to the thread: ${now.hrefs}`);
      assert.ok(now.hrefs.some((h) => h.endsWith("#/s/a")), "the session name leads to the session page");
      assert.equal(await pg.$eval("#ap-waits-count", (e) => e.textContent), "4", "the answered message is not counted");
      const col = await pg.evaluate(() => {
        const css = (sel, p) => getComputedStyle(document.querySelector(sel))[p];
        return { mine: css('#ap-waits-list li[data-dir="mine"] .w-src', "color"), ask: css('#ap-waits-list li[data-dir="ask"] .w-src', "color"),
          rule: css('#ap-waits-list li[data-dir="mine"]', "borderLeftWidth") };
      });
      assert.ok(col.mine !== col.ask && col.rule === "3px", `the person's direction has its own colour and rule: ${JSON.stringify(col)}`);
      await pg.close(); await c.close();
    }
    mode = "base";

    // 13. thread messages: every writer, its own mark, its own colour
    mode = "msgs";
    {
      const c = await newCtx();
      const pg = await open(c, "?range=1");
      const marks = await pg.evaluate(() => window.attnPath.st.model.marks.filter((mk) => mk.kind === "msg")
        .map((mk) => [mk.session, mk.author, mk.n, mk.items.map((x) => x.key)]));
      assert.deepEqual(marks.sort(), [
        ["a", "agent", 2, ["tmsg:th-5:2", "tmsg:th-5:4"]],
        ["a", "user", 1, ["umsg:th-5:1"]],
        ["b", "guest", 1, ["gmsg:th-5:3"]],
        ["c", "agent", 1, ["tmsg:th-6:2"]],
        ["c", "guest", 1, ["gmsg:th-6:3"]],
        ["c", "user", 1, ["umsg:th-6:1"]],
      ], `one mark per writer kind, the ask drawn as a wait only, the earlier day left out: ${JSON.stringify(marks)}`);
      // c's three messages lie within MERGE_PX of each other and still make
      // three marks, each its own shape (claunch-5cijd.32 review: the merge
      // keys on the writer kind, not the row alone)
      const near = await pg.evaluate(() => {
        const ms = window.attnPath.st.model.marks.filter((mk) => mk.kind === "msg" && mk.session === "c");
        return { span: Math.max(...ms.map((m) => m.x)) - Math.min(...ms.map((m) => m.x)), px: window.attnPath.MERGE_PX };
      });
      assert.ok(near.span < near.px, `c's messages are within MERGE_PX: ${JSON.stringify(near)}`);
      const cDom = await pg.$$eval('g.mark.mk-msg[data-session="c"]', (gs) => gs.map((g) => [g.dataset.author, g.querySelector(".mk-msg").tagName, g.querySelector(".mk-n") ? g.querySelector(".mk-n").textContent : null]));
      assert.deepEqual(cDom.sort(), [["agent", "rect", null], ["guest", "path", null], ["user", "circle", null]],
        `a person, an agent and a guest close together are three marks, no ×N across kinds: ${JSON.stringify(cDom)}`);
      const dom = await pg.$$eval("g.mark.mk-msg", (gs) => gs.map((g) => {
        const sh = g.querySelector(".mk-msg");
        const cs = getComputedStyle(sh);
        return { session: g.dataset.session, author: g.dataset.author, tag: sh.tagName, fill: cs.fill, stroke: cs.stroke,
          n: g.querySelector(".mk-n")?.textContent || null };
      }));
      const by = Object.fromEntries(dom.filter((d) => d.session !== "c").map((d) => [d.author, d]));
      assert.deepEqual([by.user.tag, by.agent.tag, by.guest.tag], ["circle", "rect", "path"], "● □ ◇");
      assert.equal(by.agent.n, "×2", "the merged reports say ×2");
      assert.equal(by.guest.session, "b", "a guest's message is on the guest's row");
      const mine = await pg.evaluate(() => getComputedStyle(document.querySelector(".attnpath")).getPropertyValue("--mine").trim());
      const rgb = await pg.evaluate((c) => { const e = document.createElement("i"); e.style.color = c; document.body.appendChild(e); const v = getComputedStyle(e).color; e.remove(); return v; }, mine);
      assert.equal(by.user.fill, rgb, "the person's mark is the .27 colour of the person's messages");
      assert.ok(new Set([by.user.stroke, by.agent.stroke, by.guest.stroke]).size === 3, `one colour per writer kind: ${JSON.stringify(dom)}`);
      // tooltips (keyboard focus shows one at once)
      const tipOf = async (sel) => {
        await pg.focus(sel);
        await pg.waitForSelector("#ap-tip");
        return pg.$eval("#ap-tip", (t) => ({ text: t.innerText, hrefs: [...t.querySelectorAll("a.tip-link")].map((a) => a.getAttribute("href")) }));
      };
      const g = await tipOf('g.mark.mk-msg[data-author="guest"][data-session="b"]');
      assert.match(g.text, /b → a의 thread/, `the guest's tooltip names writer and owner: ${g.text}`);
      assert.match(g.text, /작업 스레드/); assert.match(g.text, /guest의 의견/);
      assert.ok(g.hrefs.some((h) => h.endsWith("#/s/a?pane=threads&item=th-5")), `the title leads to the owner's thread: ${g.hrefs}`);
      const u = await tipOf('g.mark.mk-msg[data-author="user"][data-session="a"]');
      assert.match(u.text, /사람 · a의 thread/); assert.match(u.text, /사람이 쓴 메시지/);
      const w = await pg.evaluate(() => {
        const m = window.attnPath.st.model.marks.find((mk) => mk.kind === "wait" && mk.key === "ask:th-5:6");
        return m ? m.session : null;
      });
      assert.equal(w, "a", "the ask is a wait mark");
      // the wait's tooltip names the message's writer and thread
      let wt = null;
      for (const el of await pg.$$("g.mark.mk-wait")) {
        await el.focus();
        await pg.waitForSelector("#ap-tip");
        const t = await pg.$eval("#ap-tip", (x) => x.innerText);
        if (/고르세요/.test(t)) { wt = t; break; }
      }
      assert.ok(wt && /작성/.test(wt) && /에이전트 · a의 thread/.test(wt) && /작업 스레드/.test(wt), `the wait drawn from a message names its writer and thread: ${wt}`);
      const lg = await pg.$$eval("#ap-legend .lg[data-lg^='msg-']", (es) => es.map((e) => e.dataset.lg));
      assert.deepEqual(lg, ["msg-user", "msg-agent", "msg-guest"], "the legend names the three marks");
      // ATTNPATH_SHOT=<dir>: the picture and a guest tooltip, for the record
      if (process.env.ATTNPATH_SHOT) {
        await pg.focus('g.mark.mk-msg[data-author="guest"][data-session="b"]');
        await pg.waitForSelector("#ap-tip");
        await pg.screenshot({ path: path.join(process.env.ATTNPATH_SHOT, "attnpath-msgs.png"), fullPage: true });
      }
      await pg.close(); await c.close();
    }
    mode = "base";

    // 14. the summary switch in the header (claunch-64kom): it reads the
    // daemon's setting, a click writes only {enabled}, a refused save puts
    // the box back and says why
    {
      const c = await newCtx();
      const pg = await open(c);
      await pg.waitForFunction(() => document.querySelector("#ap-sum-on") && !document.querySelector("#ap-sum-on").disabled);
      const checked = () => pg.$eval("#ap-sum-on", (e) => e.checked);
      const state = () => pg.$eval("#ap-sum-state", (e) => e.textContent);
      assert.equal(await checked(), false, "the switch shows the daemon's setting: off");
      assert.match(await state(), /꺼짐/);
      sumPuts.length = 0;
      await pg.click("#ap-sum-on");
      await pg.waitForFunction(() => document.querySelector("#ap-sum-state").textContent === "켜짐");
      assert.deepEqual(sumPuts, [{ enabled: true }], "one write, the switch alone");
      assert.equal(await checked(), true);
      // 새로 고침 reads the setting again: a change made elsewhere shows
      summary.enabled = false;
      await pg.click("#ap-reload");
      await pg.waitForFunction(() => /꺼짐/.test(document.querySelector("#ap-sum-state").textContent));
      assert.equal(await checked(), false, "the reload took the setting from the daemon");
      summary.enabled = true;
      await pg.click("#ap-reload");
      await pg.waitForFunction(() => document.querySelector("#ap-sum-state").textContent === "켜짐");
      // a refused save: the box goes back, the notice carries the reason
      mode = "sumfail";
      sumPuts.length = 0;
      await pg.click("#ap-sum-on");
      await pg.waitForFunction(() => !document.querySelector("#ap-notice").hidden && !document.querySelector("#ap-sum-on").disabled);
      assert.deepEqual(sumPuts, [{ enabled: false }]);
      assert.equal(await checked(), true, "the refused save leaves the setting as it was");
      assert.match(await pg.$eval("#ap-notice", (e) => e.textContent), /요약 생성 설정을 저장하지 못했습니다: 저장할 수 없습니다/);
      // a ledger frame redraws the picture: the reason stays on the notice line
      mode = "base";
      const frames = await pg.evaluate(() => window.attnPath.st.refreshes || 0).catch(() => 0);
      await pg.evaluate(() => window.attnPath.refresh());
      await pg.waitForFunction((n) => (window.attnPath.st.refreshes || 0) > n, frames);
      assert.match(await pg.$eval("#ap-notice", (e) => e.textContent), /요약 생성 설정을 저장하지 못했습니다/, "the save error survives a ledger frame");
      assert.equal(await pg.$eval("#ap-notice", (e) => e.hidden), false);
      // a save that goes through takes the reason away
      await pg.click("#ap-sum-on");
      await pg.waitForFunction(() => document.querySelector("#ap-notice").hidden && !document.querySelector("#ap-sum-on").disabled);
      assert.equal(await checked(), false);
      for (let i = errors.length - 1; i >= 0; i--) if (/status of 400/.test(errors[i])) errors.splice(i, 1);
      await pg.close(); await c.close();
    }

    // 15. a failed read keeps its reason on the notice line (claunch-64kom):
    // the summary switch's own read finishes after it and must not wipe it,
    // and the next read that succeeds takes it away
    {
      mode = "down";
      const c = await newCtx();
      const pg = await open(c);
      await pg.waitForFunction(() => window.attnPath && (window.attnPath.st.refreshes || 0) >= 1);
      await pg.waitForTimeout(600);
      const note = () => pg.$eval("#ap-notice", (e) => ({ hidden: e.hidden, text: e.textContent }));
      let n = await note();
      assert.equal(n.hidden, false, "the failed first read is told");
      assert.match(n.text, /읽지 못했습니다: daemon down/);
      await pg.click("#ap-reload");
      await pg.waitForTimeout(600);
      n = await note();
      assert.match(n.text, /읽지 못했습니다: daemon down/, "the switch's read after a reload does not wipe the reason");
      mode = "base";
      const frames = await pg.evaluate(() => window.attnPath.st.refreshes || 0);
      await pg.evaluate(() => window.attnPath.refresh());
      await pg.waitForFunction((k) => (window.attnPath.st.refreshes || 0) > k, frames);
      assert.equal(await pg.$eval("#ap-notice", (e) => e.hidden), true, "a read that succeeds clears the reason");
      for (let i = errors.length - 1; i >= 0; i--) if (/status of 500/.test(errors[i])) errors.splice(i, 1);
      await pg.close(); await c.close();
    }

    assert.deepEqual(errors, []);
    console.log("attnpath_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
