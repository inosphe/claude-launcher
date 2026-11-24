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
        makes a root; no fork curve crosses a row; sessions the path missed
        fold into their nearest visited ancestor's row (+N) or the list
        under the picture; no text box runs into another or a node;
     4. nodes: two of one shape on a row closer than MERGE_PX are one;
     5. the path: drawn up to PATH_MAX_HOURS; longer ranges keep the nodes
        only. A move of JUMP_ROWS rows or more is a pair of jump marks
        (→ s on the row it leaves, ← s on the row it reaches), and so is a
        short move that would join the vertical line already drawn at its x
        into more than JUMP_ROWS rows. A jump mark goes to the other end;
     6. jump marks left without room for their text, each at most
        DENSE_GAP_PX from the next on one row, are one condensed mark
        "⋯ ×N" whose popover lists them; each item goes to its other row and
        shuts the popover; one popover at a time, by pointer or by focus;
        a jump's scroll that brings another condensed mark under the still
        pointer opens nothing (th-ae189f m-f3ac080b);
     7. a read that cannot be whole says so: a second holding more than PAGE
        events (read again from that second, then skipped), an edge span
        still full at EDGE_SPLIT_MIN seconds (the span is halved down to it);
     8. the legend, the waits column, the rels, the unresolved tally. */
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
// a alternates with c, d, b every 15 s: a's nodes too close for a jump's
// text, two runs of them 3 minutes apart
const alternate = (t0) => ["a", "c", "a", "d", "a", "b", "a", "c", "a", "d", "a", "b"]
  .map((s, i) => (s === "a" ? ev(t0 + 15 * i, "session.open", "a") : kid(t0 + 15 * i, s)));
const EVENTS = [
  ev(T - 30, "session.spawn", "z", { refs: ["parent:a"] }),    // never visited: folds into a (+1)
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
  // a move of exactly JUMP_ROWS rows (a -> v2): the boundary is a jump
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

let mode = "base";
const log = [];
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const q = (k) => Number(url.searchParams.get(k));
  const json = (obj) => { res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" }); res.end(JSON.stringify(obj)); };
  if (p.startsWith("/api/")) {
    log.push(p + url.search);
    const since = q("since"), until = q("until"), limit = q("limit") || 5000;
    if (p === "/api/attention/events") {
      if (mode === "trunc" && since <= T) {
        // a page all of one second: the page cannot move past it by `at`
        return json({ events: Array.from({ length: limit }, (_, k) => ({ ...EVENTS[2], id: 100000 + k })), truncated: true });
      }
      const rows = (mode === "empty" ? [] : mode === "one" ? [ev(NOW - 1800, "session.open", "a")] : EVENTS).filter((e) => e.at >= since && e.at <= until);
      return json({ since, until, events: rows.slice(0, limit), truncated: rows.length > limit });
    }
    if (p === "/api/refgraph/edges") {
      if (mode === "trunc") return json({ edges: Array.from({ length: limit }, () => ({ at: since, from: "issue:x", rel: "blocks", to: "issue:y", src: "code" })), nodes: {}, owners: {} });
      return json({ edges: EDGES.filter((e) => e.at >= since && e.at <= until), nodes: {}, owners: {} });
    }
    if (p === "/api/refgraph/stats") return json(STATS);
    if (p === "/api/timeline/view") return json(TIMELINE);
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
      return { rows: m.rows.map((r) => [r.session, r.parent, r.depth]), crossings: m.crossings, width: m.width, pxPerMin: m.pxPerMin,
        gaps: m.gaps.map((g) => g.x1 - g.x0), jumps: m.jumps.map((j) => [j.from.session, j.to.session, j.rows]),
        path: m.path.map((n) => [n.session, n.x, n.y]), jumpAt: m.jumps.map((j) => j.i), folded: m.folded,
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
    assert.deepEqual(M.rows.map(([s]) => s), ["a", "v6", "v5", "v4", "v3", "v2", "v1", "e", "d", "c", "b", "g"],
      "a's children by their branch point, latest first; the root g last (the latest attention on top)");
    const idx = new Map(M.rows.map(([s], k) => [s, k]));
    for (const [s, p, depth] of M.rows) {
      if (!p) { assert.equal(depth, 0, s); continue; }
      assert.ok(idx.get(p) < idx.get(s), `${p} before ${s}`);
      assert.equal(depth, M.rows[idx.get(p)][2] + 1, s);
    }
    assert.equal(M.rows[idx.get("e")][1], "a", "e's parent is read from its session record");
    assert.equal(M.rows[idx.get("g")][1], null, "g's parent zz is not visited: g is a root");
    assert.deepEqual(M.crossings, [], "no fork curve crosses a row");
    // the folded count's list is its tooltip now (claunch-5cijd.20: the <title> is gone)
    assert.deepEqual(await page.$eval('svg.names text.folded-n', (e) => [e.textContent, e.dataset.tipKind, !!e.querySelector("title")]), ["+1", "folded", false], "z folds into a");
    await page.focus("svg.names text.folded-n");
    assert.match(await page.$eval("#ap-tip", (e) => e.textContent), /접힌 세션1개[\s\S]*\bz\b/, "the folded tooltip lists z");
    await page.keyboard.press("Escape");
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

    // 5. jumps: every move of JUMP_ROWS rows or more, and v5 -> v6 (one
    // row) that would join the climb from e into six rows
    const JR = await page.evaluate(() => window.attnPath.JUMP_ROWS);
    assert.equal(JR, 5);
    const drawn = [];
    for (let i = 1; i < M.path.length; i++) {
      const [s0, x0, y0] = M.path[i - 1], [s1, x1, y1] = M.path[i];
      const rows = Math.abs(idx.get(s0) - idx.get(s1));
      if (!rows) continue;
      if (M.jumpAt.includes(i)) continue;
      assert.ok(rows < JR, `a drawn move spans fewer than JUMP_ROWS rows: ${s0} -> ${s1}`);
      drawn.push({ x: (x0 + x1) / 2, y0: Math.min(y0, y1), y1: Math.max(y0, y1) });
    }
    assert.ok(M.jumps.some(([f, t, r]) => f === "v5" && t === "v6" && r === 1), "the short move that would make the line too long is a jump");
    // 경계: 정확히 JUMP_ROWS행 떨어진 단일 이동도 꺾임 표지 한 쌍이다(사용자 결정값 5행)
    assert.deepEqual(M.jumps.filter(([f, t]) => f === "a" && t === "v2"), [["a", "v2", JR]], "a move of exactly JUMP_ROWS rows is a jump");
    assert.ok(await page.$('svg.tree-svg [data-session="a"][data-to="v2"][data-rows="5"]'), "the leaving row has a mark to v2");
    assert.ok(await page.$('svg.tree-svg [data-session="v2"][data-to="a"][data-rows="5"]'), "the arriving row has a mark back to a");
    assert.ok(M.jumps.filter(([, , r]) => r >= JR).length >= 20, "the alternation's moves are jumps");
    // 이어진 세로선은 ±JUMP_X 안의 한 x에서만 센다. 행을 차례로 훑으며 x가 2·JUMP_X 넘게
    // 밀리는 사슬은 경로로 보고 세지 않는다(th-ae189f m-266c9171).
    const JX = await page.evaluate(() => window.attnPath.JUMP_X);
    let longest = 0;
    for (const c of drawn) {
      const near = drawn.filter((d) => Math.abs(d.x - c.x) <= JX * 2).sort((p, q) => p.y0 - q.y0);
      let lo = null, hi = null;
      for (const d of near) {
        if (hi != null && d.y0 <= hi + 1) hi = Math.max(hi, d.y1); else { lo = d.y0; hi = d.y1; }
        longest = Math.max(longest, hi - lo);
      }
    }
    assert.ok(longest <= JR * 46, `a joined vertical line spans at most JUMP_ROWS rows: ${longest / 46}`);
    assert.equal(longest, JR * 46, "the climb from e is exactly JUMP_ROWS rows");
    // the path line is cut at every jump
    const d = await page.$eval("svg.tree-svg path.attn:not(.jump-stub)", (e) => e.getAttribute("d"));
    assert.equal((d.match(/M/g) || []).length, 1 + M.jumps.length);
    // a jump mark with text, and a click on it
    const ga = await page.$('g.jump[data-session="a"][data-to="g"]');
    assert.ok(ga, "a's first node is reached from g");
    assert.equal(await ga.$eval(".jump-text", (e) => e.textContent), "← g");
    assert.match(await ga.$eval("title", (e) => e.textContent), /클릭: g 행으로 이동$/);
    await page.evaluate(() => { window.scrollTo(0, 0); document.querySelector("#ap-tree-scroll").scrollLeft = 0; });
    await ga.click();
    const hit = await page.evaluate(() => {
      const h = document.querySelector(".node.jump-hit"), r = h.getBoundingClientRect();
      return { s: h.dataset.session, inView: r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth, j: window.attnPath.st.jumped.to };
    });
    assert.deepEqual(hit, { s: "g", inView: true, j: "g" });
    // a group of moves to one session says ×N, and goes to the last
    const multi = await page.$$eval("g.jump", (gs) => gs.filter((g) => Number(g.dataset.n) > 1 && g.querySelector(".jump-text")).map((g) => g.querySelector("title").textContent));
    for (const t of multi) assert.match(t, /클릭: 마지막 이동\(\d\d:\d\d\)으로 이동$/);

    // 6. condensed marks: a's two runs, only marks with no room for text
    const dense = await page.$$eval("g.jump-dense", (ds) => ds.map((g) => [g.dataset.session, g.dataset.groups, g.dataset.n, g.querySelector(".dense-text").textContent]));
    assert.deepEqual(dense, [["a", "5", "9", "⋯ ×9"], ["a", "5", "9", "⋯ ×9"]]);
    // with no condensing the same marks stand alone, without text
    const bare = new Set(await (async () => {
      const pp = await open(ctx, "?range=1&densegap=0");
      const out = await pp.$$eval("g.jump", (gs) => gs.filter((g) => !g.querySelector(".jump-text")).map((g) => `${g.dataset.session}@${g.dataset.jumpX}`));
      assert.equal(await pp.$$eval("g.jump-dense", (ds) => ds.length), 0);
      await pp.close();
      return out;
    })());
    const members = await page.$$eval("g.jump-dense .jump-item", (its) => its.map((it) => `${it.closest(".jump-dense").dataset.session}@${it.dataset.jumpX}`));
    assert.equal(members.length, 10);
    for (const k of members) assert.ok(bare.has(k), `a condensed member had no room for text: ${k}`);
    assert.equal(await page.$$eval("g.jump-dense .dense-items", (els) => els.filter((e) => getComputedStyle(e).display !== "none").length), 0,
      "the members' stubs are drawn only while open");
    // the plate under the text is drawn after the path
    assert.ok(await page.evaluate(() => {
      const attn = document.querySelector("svg.tree-svg path.attn:not(.jump-stub)");
      return [...document.querySelectorAll("g.jump-dense")].every((g) => attn.compareDocumentPosition(g) & Node.DOCUMENT_POSITION_FOLLOWING
        && g.querySelector(".dense-bg").compareDocumentPosition(g.querySelector(".dense-text")) & Node.DOCUMENT_POSITION_FOLLOWING);
    }));
    // and it is shown, opaque enough, and covers the text
    assert.deepEqual(await page.$$eval("g.jump-dense", (gs) => gs.map((g) => {
      const bg = g.querySelector(".dense-bg"), b = bg.getBBox(), t = g.querySelector(".dense-text").getBBox(), cs = getComputedStyle(bg);
      return cs.display !== "none" && cs.visibility !== "hidden" && Number(cs.fillOpacity) >= 0.9
        && b.x <= t.x && b.y <= t.y && b.x + b.width >= t.x + t.width && b.y + b.height >= t.y + t.height;
    })), [true, true], "the plate hides a line under the text");
    // every item: its other row, the node lit, no popover left
    const nDense = dense.length;
    for (let i = 0; i < nDense; i++) {
      const k = await page.evaluate((i) => document.querySelectorAll("g.jump-dense")[i].querySelectorAll(".jump-item").length, i);
      for (let j = 0; j < k; j++) {
        await page.evaluate((i) => document.querySelectorAll("g.jump-dense")[i].scrollIntoView({ block: "center", inline: "center" }), i);
        await (await page.$$("g.jump-dense"))[i].hover();
        await page.waitForSelector("#ap-jump-pop");
        const items = await page.$$eval("#ap-jump-pop button", (bs) => bs.map((b) => b.textContent));
        assert.equal(items.length, k);
        const want = await page.evaluate(([i, j]) => { const it = document.querySelectorAll("g.jump-dense")[i].querySelectorAll(".jump-item")[j]; return { to: it.dataset.to, x: Number(it.dataset.jumpX) }; }, [i, j]);
        assert.match(items[j], new RegExp(`^[→←⇄] ${want.to}( ×\\d+)? \\d\\d:\\d\\d$`));
        await (await page.$$("#ap-jump-pop button"))[j].click();
        const got = await page.evaluate(() => ({ j: window.attnPath.st.jumped, hit: (document.querySelector(".node.jump-hit") || { dataset: {} }).dataset.session,
          pops: document.querySelectorAll("#ap-jump-pop").length, open: document.querySelectorAll(".jump-dense.open").length }));
        assert.deepEqual([got.j.to, Math.round(got.j.x * 10), got.hit, got.pops, got.open], [want.to, Math.round(want.x * 10), want.to, 0, 0], `dense ${i} item ${j}`);
        await page.mouse.move(1, 1);
      }
    }
    // the pointer from one condensed mark to the other: one popover, the second's
    await page.evaluate(() => document.querySelectorAll("g.jump-dense")[0].scrollIntoView({ block: "center", inline: "center" }));
    const [d0, d1] = await page.$$("g.jump-dense");
    await d0.hover(); await page.waitForSelector("#ap-jump-pop");
    await d1.hover(); await page.waitForTimeout(300);
    assert.deepEqual(await page.evaluate(() => {
      const ds = [...document.querySelectorAll("g.jump-dense")];
      return [document.querySelectorAll("#ap-jump-pop").length, ds.map((g) => g.classList.contains("open"))];
    }), [1, [false, true]]);
    await page.mouse.move(1, 1);
    await page.waitForFunction(() => !document.querySelector("#ap-jump-pop"));
    // focus: Tab from one to the next condensed mark keeps one popover, its own
    await page.evaluate(() => document.querySelectorAll("g.jump-dense")[0].focus());
    assert.equal(await page.$$eval("#ap-jump-pop", (p) => p.length), 1, "focus opens");
    let seen = 0;
    for (let k = 0; k < 60 && seen < 1; k++) {
      await page.keyboard.press("Tab");
      const st = await page.evaluate(() => {
        const g = document.activeElement.closest && document.activeElement.closest("g.jump-dense");
        const open = [...document.querySelectorAll("g.jump-dense.open")];
        return { dense: !!g, pops: document.querySelectorAll("#ap-jump-pop").length, own: g ? open.length === 1 && open[0] === g : open.length === 0 };
      });
      if (st.dense) seen += 1;
      assert.ok(st.own && st.pops === (st.dense ? 1 : 0), `Tab step ${k}: ${JSON.stringify(st)}`);
    }
    assert.equal(seen, 1);
    assert.ok(await page.evaluate(() => document.activeElement === document.querySelectorAll("g.jump-dense")[1]), "Tab reaches the second condensed mark");
    // keyboard: Enter goes into the list, Esc shuts it and gives the focus back
    await page.keyboard.press("Enter");
    assert.ok(await page.evaluate(() => !!document.activeElement.closest("#ap-jump-pop")));
    await page.keyboard.press("Escape");
    assert.deepEqual(await page.evaluate(() => [document.querySelectorAll("#ap-jump-pop").length, document.activeElement.classList.contains("jump-dense")]), [0, true]);
    // a jump's scroll under a still pointer opens nothing: the browser's
    // mouseover at the click's own coordinates is ignored, a real move is not
    await page.evaluate(() => document.querySelectorAll("g.jump-dense")[0].scrollIntoView({ block: "center", inline: "center" }));
    await d0.hover(); await page.waitForSelector("#ap-jump-pop");
    const btn = await (await page.$$("#ap-jump-pop button"))[0].boundingBox();
    const cx = btn.x + btn.width / 2, cy = btn.y + btn.height / 2;
    await page.mouse.click(cx, cy);
    const fake = (x, y) => page.evaluate(([x, y]) => {
      document.querySelectorAll("g.jump-dense")[1].querySelector(".dense-text")
        .dispatchEvent(new MouseEvent("mouseover", { bubbles: true, clientX: x, clientY: y }));
      return document.querySelectorAll("#ap-jump-pop").length;
    }, [x, y]);
    assert.equal(await fake(cx, cy), 0, "no popover under the still pointer");
    assert.equal(await fake(cx + 5, cy), 1, "the pointer moved: the popover opens");
    await page.mouse.move(1, 1);

    // 8. legend, waits, rels, the unresolved tally, the tree link
    const legend = await page.$eval("#ap-legend", (e) => e.textContent);
    for (const word of ["작업 중(활동 간격 ≤10분 기준 추정)", "사용자의 주의 경로", "≥5행 떨어진 이동(누르면 상대 행으로)",
      "⋯ ×N: 글자 자리가 없는 떨어진 이동 N건", "10분 넘는 공백(접음)", "가로: 범위 1시간 선형", "참조(모델 추정"])
      assert.ok(legend.includes(word), word);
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

    // 5. past PATH_MAX_HOURS: the nodes, no path, no jump marks
    page = await open(ctx, "?range=12");
    assert.deepEqual(await page.evaluate(() => [window.attnPath.st.model.pathShown, document.querySelectorAll("svg.tree-svg path.attn, g.jump, g.jump-dense").length,
      document.querySelectorAll("g.node").length > 0]), [false, 0, true]);
    assert.match(await page.$eval('#ap-legend [data-lg="attn"]', (e) => e.textContent), /6시간 넘는 범위에서는 숨김, 노드만/);
    assert.equal(await page.$$eval('#ap-legend [data-lg="dense"], #ap-legend [data-lg="jump"]', (e) => e.length), 0);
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
    await ctx.close();

    assert.deepEqual(errors, []);
    console.log("attnpath_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
