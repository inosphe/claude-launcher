/* The attention path page in a real browser (claunch-5cijd.12).

   Serves the real static/ctxsum/index.html (path.js, path.css) against a
   fixture of the four APIs it reads -- /api/attention/events,
   /api/refgraph/edges, /api/refgraph/stats, /api/timeline/view -- for one
   whole past day (?day=, so the result does not depend on the hour the
   harness runs). The layout is one picture per episode (th-ae189f
   m-b09dc3ff). Measured:
     1. episodes: a silence longer than EPISODE_GAP or a seventh session
        starts a new one; the line between two says which; the title is the
        time range, the roots and the session count;
     2. inside one: a branch per visited session in order of first visit,
        BRANCH_DY apart, the later ones forking off the first; the path
        runs from the start through every node in order;
     3. the nodes: ○ read (a timeline respond the person only read too),
        black ◆ change, red ◆ an answer in a gate pane; a run of one shape
        in one visit is one node with ×N, a red ◆ never merged; the badge is
        the refs count from 2; a branch's last node carries the end label;
        ▏ where the session exited;
     4. the branch line kind is the session's estimated state: working
        (activity at most BUSY_GAP apart), waiting (a decision of the period
        open), idle; a decision marked ignored waits on nobody;
     5. marks on a branch: a spawn, a wait opened in the period (not one
        answered within BUSY_GAP), a reference edge -- code straight, model
        wavy with conf as opacity, an end placed on a session through the
        thread owner (owners=1), the assignee, the gate's run session, the
        mesh author; `mentions` is off by default and marked once checked;
        a rel with no edges is disabled;
     6. the waits open since before the period are one line; the unresolved
        tally per kind is said in a corner; the sessions the path missed are
        one folded list;
     7. open waits: the ones opened in the period first, the older ones
        folded, an exited session's not listed;
     8. the legend says the state is an estimate, and the page links the
        old tree (tree.html). */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css" };

// yesterday, local time: a whole day in the past
const now = new Date();
const y = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
const DAY = `${y.getFullYear()}-${String(y.getMonth() + 1).padStart(2, "0")}-${String(y.getDate()).padStart(2, "0")}`;
const D = y.getTime() / 1000;
const iso = (t) => new Date(t * 1000).toISOString();

let id = 0;
const ev = (at, kind, session, extra = {}) => ({
  id: ++id, at: D + at, kind, session, pane: "", ref: `s:${session}`, refs: [],
  src: kind === "session.spawn" || kind === "session.exit" ? "daemon" : kind === "respond" ? "timeline" : kind === "terminal.input" ? "terminal" : "dashboard",
  ...extra,
});
const EVENTS = [
  ev(3600, "session.spawn", "s1"),
  ev(3700, "session.open", "s1", { refs: ["issue:x-2"] }),
  ev(3760, "terminal.input", "s1", { pane: "terminal" }),
  ev(3800, "session.spawn", "s2", { refs: ["parent:s1"] }),
  ev(3900, "panel.open", "s2", { pane: "threads", refs: ["issue:x-1", "parent:s1"] }),
  ev(4000, "respond", "s2", { pane: "ask", ref: "gate:ask2-1" }),
  ev(4010, "respond", "s2", { pane: "gate", ref: "gate:s2:r1:ask:ask2-2" }),
  ev(4100, "respond", "s1", { pane: "thread", ref: "tmsg:th-aa:7", refs: ["by:사용자가 thread를 읽음"] }),
  ev(4120, "notice.click", "s1", { pane: "thread", ref: "thread:th-aa:8" }),
  ev(5000, "session.spawn", "s3"),
  ev(14900, "notice.click", "s1", { pane: "thread" }),
  ev(14950, "panel.open", "s5", { pane: "qa" }),
  ev(15000, "session.exit", "s2"),
  ev(15050, "session.exit", "s5"),
  ev(15100, "notice.dismiss", "s1"),
  // seven sessions in a row: the seventh starts a new episode
  ...[10, 11, 12, 13, 14, 15, 16].map((k, i) => ev(30000 + 30 * i, "session.open", `s${k}`)),
  // a long episode between two sessions: wider than the page at PX_PER_MIN
  ...Array.from({ length: 16 }, (_, i) => ev(40000 + 300 * i, "panel.open", i % 2 ? "s21" : "s20", { pane: "plan" })),
];
const EDGES = [
  { at: D + 3800, from: "session:s1", rel: "spawned", to: "session:s2", src: "code", conf: null },
  { at: D + 3000, from: "issue:x-1", rel: "assigned", to: "session:s2", src: "code", conf: null },
  { at: D + 3000, from: "issue:x-2", rel: "assigned", to: "session:s1", src: "code", conf: null },
  { at: D + 3000, from: "session:s5", rel: "authored", to: "mesh:msg-1", src: "code", conf: null },
  { at: D + 4050, from: "tmsg:m-aaaaaaaa", rel: "decides", to: "issue:x-2", src: "model", conf: 0.7, quote: "정한다" },
  { at: D + 4060, from: "issue:x-1", rel: "blocks", to: "issue:x-2", src: "code", conf: null },
  { at: D + 4070, from: "session:s1", rel: "mentions", to: "session:s2", src: "code", conf: null },
  { at: D + 15000, from: "session:s1", rel: "follows", to: "gate:ask2-gg", src: "model", conf: 0.5 },
  { at: D + 15100, from: "mesh:msg-1", rel: "caused-by", to: "session:s2", src: "model", conf: 0.9 },
];
const STATS = {
  edges: { code: { spawned: 1, assigned: 2, blocks: 1, mentions: 1, authored: 1 }, model: { decides: 1, follows: 1, "caused-by": 1 } },
  unresolved: [{ day: DAY, src: "code", kind: "issue", count: 3, sample: "x-zz" },
    { day: DAY, src: "model", kind: "commit", count: 2, sample: "abc1234" }],
};
const TIMELINE = {
  sessions: { s1: { status: "idle" }, s2: { status: "exited" }, s3: { status: "exited" }, s5: { status: "exited", task: "issue: x-9\n큐에 올린 질문 정리" } },
  events: [{ session: "s1", t: iso(D + 3700), kind: "report" }, { session: "s1", t: iso(D + 3800), kind: "report" }],
  spans: [],
  decisions: [
    { key: "d-old", session: "s1", source: "thread", t: iso(D - 3 * 86400), t_close: null, state: "open", title: "오래된 질문" },
    { key: "d-today", session: "s1", source: "ask", t: iso(D + 4200), t_close: null, state: "open", title: "오늘 열린 질문" },
    { key: "d-s2", session: "s2", source: "ask", t: iso(D + 3650), t_close: iso(D + 4650), state: "user", title: "답한 질문" },
    { key: "gate:s5:r1:ask:ask2-gg", session: "s5", source: "gate", t: iso(D + 14950), t_close: iso(D + 14960), state: "user",
      title: "곧 답한 게이트", payload: { item: "ask2-gg" } },
    // the titles a node's label is read from (closed at once: no wait mark)
    { key: "gate:s2:r1:ask:ask2-2", session: "s2", source: "gate", t: iso(D + 4005), t_close: iso(D + 4010), state: "user", title: "[r1] **게이트 하나 고르기**" },
    { key: "tmsg:th-aa:7", session: "s1", source: "thread", t: iso(D + 4090), t_close: iso(D + 4100), state: "user", title: "[Thread #3] 스레드 제목입니다" },
    { key: "d-s3", session: "s3", source: "gate", t: iso(D + 5000), t_close: null, state: "open", title: "종료된 세션" },
    { key: "d-ign", session: "s2", source: "gate", t: iso(D + 3000), t_close: null, state: "open", ignored: true, title: "무시됨" },
  ],
};
const log = [];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj) => { res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" }); res.end(JSON.stringify(obj)); };
  if (p.startsWith("/api/")) {
    log.push(p + url.search);
    if (p === "/api/attention/events") return json({ since: D, until: D + 86400, events: EVENTS, truncated: false });
    if (p === "/api/refgraph/edges") return json({ edges: EDGES, nodes: {},
      ...(url.searchParams.get("owners") === "1" ? { owners: { "tmsg:m-aaaaaaaa": "s2" } } : {}) });
    if (p === "/api/refgraph/stats") return json(STATS);
    if (p === "/api/timeline/view") return json(TIMELINE);
    res.writeHead(404); res.end("{}"); return;
  }
  const file = p.startsWith("/static/") ? path.join(root, p.slice("/static/".length)) : null;
  if (!file || !fs.existsSync(file)) { res.writeHead(404); res.end("not found"); return; }
  res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
  res.end(fs.readFileSync(file));
});

(async () => {
  const port = await safeListen(server);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
  try {
    await page.goto(`http://127.0.0.1:${port}/static/ctxsum/index.html?day=${DAY}`, { waitUntil: "networkidle" });
    await page.waitForFunction(() => document.documentElement.dataset.booted === "1" && window.attnPath.st.busy === 0);
    assert.ok(log.some((q) => q.startsWith("/api/refgraph/edges?") && /owners=1/.test(q)), "edges are read with owners=1");
    assert.ok(log.some((q) => q.startsWith("/api/attention/events?since=")), "events are read for the day");

    const ep = (k) => `section.ep[data-i="${k}"]`;
    // 1. episodes and the lines between them
    const titles = await page.$$eval("section.ep .ep-title", (els) => els.map((e) => e.textContent));
    assert.deepEqual(titles, ["01:01–01:08 · s1 · 방문 세션 2개", "04:08–04:11 · s1, s5 · 방문 세션 2개",
      "08:20–08:22 · s10, s11, s12 외 3 · 방문 세션 6개", "08:23–08:23 · s16 · 방문 세션 1개",
      "11:06–12:21 · s20, s21 · 방문 세션 2개"]);
    const seps = await page.$$eval(".ep-sep", (els) => els.map((e) => [e.dataset.why, e.textContent]));
    assert.equal(seps.length, 4);
    assert.equal(seps[0][0], "gap");
    assert.match(seps[0][1], /^2시간 5\d분 공백$/);
    assert.equal(seps[1][0], "gap");
    assert.deepEqual(seps[2], ["full", "세션 6개 초과로 나눔"]);

    // 2. branches and the path in the first episode
    const branches = await page.$$eval(`${ep(0)} g.branch`, (els) => els.map((e) => [e.dataset.session, e.dataset.k,
      Number(e.querySelector("line.st").getAttribute("y1")), !!e.querySelector("path.fork")]));
    assert.deepEqual(branches.map(([s, k, , f]) => [s, k, f]), [["s1", "0", false], ["s2", "1", false]],
      "no line joins two branches; only the path moves between them");
    assert.equal(branches[1][2] - branches[0][2], 90, "branches are BRANCH_DY apart");
    const nNodes = await page.$$eval(`${ep(0)} g.node`, (els) => els.length);
    const d = await page.$eval(`${ep(0)} path.attn`, (e) => e.getAttribute("d"));
    const x0 = await page.$eval(`${ep(0)} g.node`, (e) => Number((e.querySelector("circle") || e).getAttribute("cx")));
    assert.ok(d.startsWith(`M${x0 - 24},${branches[0][2]}`), `the path starts BRANCH_LEAD before the first node: ${d}`);
    // a branch runs from BRANCH_LEAD before its first node to its last node
    const spans = await page.$$eval(`${ep(0)} g.branch`, (els) => els.map((e) => {
      const ls = [...e.querySelectorAll("line.st")];
      return [e.dataset.session, Number(ls[0].getAttribute("x1")), Number(ls[ls.length - 1].getAttribute("x2"))];
    }));
    const nx = await page.$$eval(`${ep(0)} g.node`, (els) => els.map((e) => [e.dataset.session,
      Number(e.querySelector("circle") ? e.querySelector("circle").getAttribute("cx") : e.querySelector("path").getAttribute("d").slice(1).split(",")[0])]));
    for (const [sess, a, z] of spans) {
      const xs = nx.filter(([s0]) => s0 === sess).map(([, x]) => x);
      assert.equal(Math.round(a), Math.round(Math.min(...xs) - 24), `${sess} starts 24px before its first node`);
      assert.equal(Math.round(z), Math.round(Math.max(...xs)), `${sess} ends at its last node`);
    }
    assert.equal((d.match(/[LC]/g) || []).length, nNodes, "one step of the path per node");
    assert.ok(/C/.test(d), "the path curves to the other branch");

    // 3. nodes
    const nodes = await page.$$eval("section.ep g.node", (els) => els.map((e) => [e.dataset.session, e.dataset.kind, e.dataset.shape,
      e.querySelector("circle") ? "circle" : "diamond", e.querySelector(".nd-irrev") ? "red" : "", e.dataset.n,
      (e.querySelector(".lbl") || {}).textContent || "", e.querySelector(".lbl-end") ? "end" : ""]));
    assert.deepEqual(nodes.slice(0, 9), [
      ["s1", "session.open", "read", "circle", "", "1", "x-2", ""],
      ["s1", "terminal.input", "change", "diamond", "", "1", "", ""],
      ["s2", "panel.open", "read", "circle", "", "1", "x-1", ""],
      ["s2", "respond", "irreversible", "diamond", "red", "1", "승인 · 게이트", ""],
      ["s2", "respond", "irreversible", "diamond", "red", "1", "게이트 하나 고르기", "end"],  // a red ◆ is never merged
      ["s1", "respond", "read", "circle", "", "2", "스레드 제목입니다 ×2", "end"],
      ["s1", "notice.click", "read", "circle", "", "1", "알림 · thread", ""],  // no title to read: the kind
      ["s5", "panel.open", "read", "circle", "", "1", "큐에 올린 질문 정리", "end"],
      ["s1", "notice.dismiss", "change", "diamond", "", "1", "알림 닫기", "end"],
    ]);
    assert.equal(await page.$$eval("text.badge, text.count", (els) => els.length), 0, "the refs count is in the tooltip, ×N in the label");
    assert.match(await page.$eval(`${ep(0)} g.node[data-shape="read"][data-session="s2"] title`, (e) => e.textContent), /참조 2/);
    assert.match(await page.$eval(`${ep(0)} g.node[data-n="2"] title`, (e) => e.textContent), /^01:08 읽음 · thread · s1 · 참조 1\n스레드 제목입니다\n01:08 알림 · thread · s1 · thread:th-aa:8$/,
      "the merged node's title lists each event");
    assert.match(await page.$eval(".nd-irrev", (e) => getComputedStyle(e).fill), /rgb\(224, 49, 49\)/, "the irreversible diamond is red");
    assert.deepEqual(await page.$$eval("line.exit[data-session]", (els) => els.map((e) => e.dataset.session)), ["s5"],
      "s5 exited in its episode; s2's exit is hours after its");

    // no text box runs into another text box or a node (lines excepted)
    const overlaps = await page.$$eval("svg.ep-svg", (svgs) => svgs.flatMap((svg, k) => {
      const boxes = [...svg.querySelectorAll("text, .nd")].map((e) => {
        const b = e.getBBox();
        return { k, what: e.tagName === "text" ? `text "${e.textContent}"` : `node ${e.closest(".node").dataset.kind}`, text: e.tagName === "text",
          x0: b.x, y0: b.y, x1: b.x + b.width, y1: b.y + b.height, node: e.closest(".node") };
      });
      const hit = [];
      for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
        const a = boxes[i], b = boxes[j];
        if (!a.text && !b.text) continue;
        if (a.node && a.node === b.node && (!a.text || !b.text)) continue;   // a node's own label sits by its shape
        if (a.x0 < b.x1 - 0.5 && b.x0 < a.x1 - 0.5 && a.y0 < b.y1 - 0.5 && b.y0 < a.y1 - 0.5) hit.push(`${k}: ${a.what} × ${b.what}`);
      }
      return hit;
    }));
    assert.deepEqual(overlaps, []);
    // every text box is inside its picture, and every picture fits the page
    const outside = await page.$$eval("svg.ep-svg", (svgs) => svgs.flatMap((svg, k) => {
      const w = Number(svg.getAttribute("width")), h = Number(svg.getAttribute("height"));
      return [...svg.querySelectorAll("text, .nd")].map((e) => [e, e.getBBox()])
        .filter(([, b]) => b.x < 0 || b.y < 0 || b.x + b.width > w + 0.5 || b.y + b.height > h + 0.5)
        .map(([e]) => `${k}: ${e.textContent || e.tagName}`);
    }));
    assert.deepEqual(outside, []);
    const fit = await page.evaluate(() => [document.querySelector("#scroller").clientWidth,
      ...[...document.querySelectorAll("svg.ep-svg")].map((e) => Number(e.getAttribute("width")))]);
    assert.ok(fit.slice(1).every((w) => w <= fit[0]), `pictures fit the page width: ${fit}`);
    assert.equal(await page.$$eval('section.ep[data-i="4"] g.node', (els) => els.length), 16);

    // 4. the branch line kind
    const kinds = await page.$$eval(`${ep(0)} g.branch`, (els) => els.map((e) => [...e.querySelectorAll("line.st")]
      .map((l) => `${l.dataset.state}:${l.getAttribute("stroke-dasharray") || ""}`)));
    assert.deepEqual(kinds, [["work:", "idle:2 5", "wait:8 5"], ["wait:8 5"]],
      "s1 works while its reports are ≤ BUSY_GAP apart, then waits on its thread message; s2 waits on its ask; the ignored decision does not count");

    // 5. marks
    const marks = () => page.$$eval("g.mark", (els) => els.map((e) => [e.closest("section").dataset.i, e.dataset.kind,
      e.dataset.session, e.dataset.rel || "", e.dataset.src || "", (e.querySelector(".ref") || { getAttribute: () => "" }).getAttribute("opacity") || "",
      e.querySelector(".ref") ? (/Q/.test(e.querySelector(".ref").getAttribute("d")) ? "wavy" : "straight") : "",
      e.querySelector("title").textContent.replace(/^\d\d:\d\d /, "").split(" — ")[0]]));
    assert.deepEqual(await marks(), [
      ["0", "wait", "s2", "", "", "", "", "게이트 대기 16분"],
      ["0", "spawn", "s1", "", "", "", "", "spawn s1 → s2"],
      ["0", "ref", "s2", "decides", "model", "0.70", "wavy", "s2 decides s1"],
      ["0", "ref", "s2", "blocks", "code", "0.75", "straight", "s2 blocks s1"],
      ["0", "wait", "s1", "", "", "", "", "게이트 대기 중"],
      ["1", "ref", "s1", "follows", "model", "0.50", "wavy", "s1 follows s5"],
      ["1", "ref", "s5", "caused-by", "model", "0.90", "wavy", "s5 caused-by s2"],
    ], "in time order; tmsg by owner, issue by assignee, gate by its run's session, mesh by its author; the spawned edge is the spawn mark; s5's gate answered in 10 s is no mark");
    const box = (rel) => page.$(`#legend input[data-rel="${rel}"]`);
    assert.equal(await (await box("mentions")).isChecked(), false);
    assert.equal(await (await box("fixes")).isDisabled(), true, "a rel with no edges today is disabled");
    assert.match(await page.$eval('#legend input[data-rel="fixes"]', (e) => e.parentElement.className), /empty/);
    // the legend is redrawn on a change: click by selector, not a handle
    await page.click('#legend input[data-rel="mentions"]');
    await page.waitForFunction(() => document.querySelectorAll('g.mark[data-rel="mentions"]').length === 1);
    await page.click('#legend input[data-rel="mentions"]');
    await page.waitForFunction(() => document.querySelectorAll('g.mark[data-rel="mentions"]').length === 0);

    // 6. prior waits, unresolved, folded
    assert.equal(await page.$eval(".prior-wait", (e) => e.dataset.n), "1");
    assert.match(await page.$eval(".prior-wait", (e) => e.textContent), /^이전부터 대기 1건 · 세션 1개/);
    assert.equal(await page.$eval("#unresolved", (e) => e.textContent), "미확인 참조(그리지 않음): issue 3 · commit 2");
    assert.equal(await page.$eval("#folded summary", (e) => e.textContent), "주의 경로가 지나지 않은 그 밖 1개 세션");
    assert.equal(await page.$eval("#folded details", (e) => e.open), false);
    assert.equal(await page.$eval("#folded .folded-list", (e) => e.textContent), "s3");

    // 7. open waits
    const waits = await page.$$eval("#waits-list > li", (els) => els.map((e) => e.className || e.dataset.session));
    assert.deepEqual(waits, ["s1", "older"]);
    assert.match(await page.$eval("#waits-list > li[data-session]", (e) => e.textContent), /오늘 열린 질문/);
    assert.match(await page.$eval("#waits-list .older summary", (e) => e.textContent), /이전부터 열린 기다림 1건/);
    assert.ok(!(await page.$eval("#waits-list", (e) => e.textContent)).includes("종료된 세션"));
    assert.ok(!(await page.$eval("#waits-list", (e) => e.textContent)).includes("무시됨"));

    // 8. legend and the tree link
    const legend = await page.$eval("#legend", (e) => e.textContent);
    assert.match(legend, /작업 중\(활동 간격 ≤10분 기준 추정\)/);
    assert.match(legend, /사용자 대기\(열린 게이트·질문 기준 추정\)/);
    for (const word of ["사용자의 주의 경로", "읽음", "되돌릴 수 있는 변경", "되돌릴 수 없는 승인", "×N", "세션 종료",
      "spawn", "이 기간에 열린 대기", "참조(코드 추출)", "참조(모델 추정"])
      assert.ok(legend.includes(word), word);
    assert.equal(await page.$eval("#tree-link", (e) => e.getAttribute("href")), "tree.html");
    assert.equal(await page.evaluate(() => window.scrollY), 0, "a past day opens at its first episode");
    // the legend stays on top while the pictures scroll
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    assert.ok(await page.evaluate(() => window.scrollY) > 0, "the page scrolls");
    assert.equal(await page.$eval("#legend", (e) => Math.round(e.getBoundingClientRect().top)), 0, "the legend is pinned");

    assert.deepEqual(errors, []);
    console.log("attnpath_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
