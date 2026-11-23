/* The timeline page in a real browser (th-b8af04, claunch-ue1q6, th-e526d4):
   the lanes are sessions in spawn order, the bands are category nodes, the
   panel's cflow gate buttons answer, the cursor is kept in localStorage, an
   interaction hands the keyboard back to the canvas, and 「표시 기간」 is a
   filter the arrow walk stays inside.

   Serves the real /timeline/ page and its assets against a fixture view, so
   what is measured is the page's own code -- not a copy of it:
     1. the 묶음 select defaults to 세션 위상 · 카테고리 and the bands are the
        category paths, the catch-all 미분류 last;
     2. inside a band a child session's lane sits under the session that
        spawned it, indented (the lane rows carry the spawn order);
     3. an open `ask` gate draws one button per option, a press opens the
        confirm box, and 보내기 posts /api/timeline/cmd/gate.answer -- the
        report that the panel's gate buttons do nothing;
     4. the selected decision is stored in localStorage and comes back after
        a reload, with its lane highlighted;
     5. changing a control returns focus to the canvas, so ArrowRight still
        walks the decisions;
     6. a decision that started before the range is one stop, not a walk of
        its own: Shift+← from the oldest decision in the range lands on the
        「표시 기간 이전부터 대기」 block, both ends hold still, an automatic
        move stops at the range's own from (t0 >= from, no margin), and the
        shaded strip left of the range appears only when a hand pan goes back
        before it;
     7. a filter change re-places the selection: a 묶음 change moves the lane
        highlight to the decision's new lane, and a filter that drops the
        selection moves it to the first waiting decision of the new view;
     8. a poll does not move the selection;
     9. the block is stored as the cursor and comes back after a reload;
    10. the ignore button posts decision.ignore for the selected decision. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const now = new Date("2026-11-12T01:00:00Z");
const at = (minAgo) => new Date(now.getTime() - minAgo * 60000).toISOString();
const iso = (minAgo) => at(minAgo).replace(".000Z", "Z");

const lane = (id, depth, parent, extra = {}) => ({
  id, depth, parent, sessions: [id.slice("session:".length)], open: 0, project: "p",
  kind: "session", ref: id.slice("session:".length), title: `${id} task`, status: "running", ...extra,
});
const issueLane = (ref, sessions, extra = {}) => ({
  id: `issue:${ref}`, depth: 0, parent: null, sessions, open: 0, project: "p",
  kind: "issue", ref, title: `${ref} 이슈`, status: "in_progress", ...extra,
});
/* The two lane fields the tier walk measures with (claunch-rtkda). Without
   them the page falls back to the time order, so a fixture that omits them
   never exercises the new walk at all (reviewer, 2026-11-16). */
const catPath = (band) => band.split(" / ").filter((s) => s && s !== "미분류");
const withWalk = (bands) => bands.map((b) => ({
  ...b,
  lanes: b.lanes.map((l) => ({
    ...l,
    spawn_parent: l.spawn_parent === undefined ? l.parent : l.spawn_parent,
    category_path: l.category_path === undefined ? catPath(b.name) : l.category_path,
  })),
}));

const VIEW = {
  now: iso(0), from: iso(24 * 60), hours: 24, version: 7, staticHash: "fixture",
  bands: withWalk([
    { name: "cflow-v2 / gates", categorized: true, open: 1,
      lanes: [lane("session:lead", 0, null), lane("session:w1", 1, "session:lead", { open: 1 }),
              lane("session:w3", 1, "session:lead")] },
    { name: "미분류", categorized: false, open: 0,
      lanes: [lane("session:w2", 0, null)] },
  ]),
  decisions: [
    // started two days ago and still waiting: outside 「표시 기간」, one block
    { key: "tmsg:th-old:1", kind: "decision", source: "thread", session: "w2", t: iso(48 * 60),
      t_close: null, state: "open", closer: null, title: "묵은 보고", body: "읽을 글",
      body_more: false, lane: "session:w2", tier: 1, words: ["blocking"], tier_rule: null,
      payload: { thread: "th-old", thread_title: "묵은 보고" } },
    { key: "gate:lead:r1:ask:ask2-x", kind: "decision", source: "gate", session: "lead",
      t: iso(90), t_close: null, state: "open", closer: null, title: "settle/closure-choice",
      body: "게이트 질문", body_more: false, lane: "session:lead", tier: 1, words: ["blocking"],
      tier_rule: null,
      payload: { gate_kind: "ask", cwd: "/w", scope: "lead@main", workflow: "improv-worker-v2",
        item: "ask2-x", run_id: "r1",
        card: { kind: "ask", instance: "settle/closure-choice.call/ask-pose@351",
          label: "settle/closure-choice", recommended: "approve",
          options: [{ name: "approve", description: "진행" },
                    { name: "decline", description: "거절" },
                    { name: "reframe", description: "질문을 다시" }] } } },
    { key: "qa:q1", kind: "decision", source: "qa", session: "w1", t: iso(120), t_close: null,
      state: "open", closer: null, title: "설계 확인", body: "질문", body_more: false,
      lane: "session:w1", tier: 1, words: ["blocking"], tier_rule: null,
      payload: { id: "q1", options: [{ label: "예" }, { label: "아니오" }] } },
    { key: "tmsg:th-x:1", kind: "decision", source: "thread", session: "w3", t: iso(200),
      t_close: iso(190), state: "user", closer: "사용자가 처리", title: "보고", body: "읽을 글",
      body_more: false, lane: "session:w3", tier: 2, words: ["deferrable"], tier_rule: null,
      payload: { thread: "th-x", thread_title: "보고" } },
    { key: "tmsg:th-y:2", kind: "decision", source: "thread", session: "w2", t: iso(210),
      t_close: null, state: "open", closer: null, title: "보고", body: "읽을 글",
      body_more: false, lane: "session:w2", tier: 2, words: ["deferrable"], tier_rule: null,
      payload: { thread: "th-y", thread_title: "보고" } },
  ],
  events: [],
  segments: [], edges: [],
  sessions: {
    lead: { status: "running", category: "running", project: "p", issue: "x-1", role: "leader",
            task: "lead task", parent: null },
    w1: { status: "running", category: "running", project: "p", issue: "x-2", role: "worker",
          task: "w1 task", parent: "lead" },
    w2: { status: "running", category: "running", project: "p", issue: null, role: "worker",
          task: "w2 task", parent: null },
    w3: { status: "idle", category: "hold", project: "p", issue: "x-3", role: "worker",
          task: "w3 task", parent: "lead" },
  },
  hidden: null, collectors: {}, dashboard: "../", static: "fixture", boot: "fixture",
};

/* The view the fixture answers for the filters the page asked with, the way
   the projection narrows the real one: 「표시 기간」 moves `from`, the 묶음
   rewrites the lanes, and 「세션 활동 기준」 1시간 drops the quiet session
   (w1) with its decisions. */
function viewFor(url) {
  const hours = Number(url.searchParams.get("hours") || 24);
  const group = url.searchParams.get("group") || "session";
  const active = Number(url.searchParams.get("active") || 24);
  const drop = active === 1 ? new Set(["w1"]) : new Set();
  const laneOf = (d) => {
    if (group === "session") return d.lane;
    const issue = (VIEW.sessions[d.session] || {}).issue;
    return issue ? `issue:${issue}` : "lane:project:p";
  };
  // one lane per issue the sessions carry, the issue-less ones in one lane
  const issueBands = () => {
    const byIssue = new Map();
    for (const [name, ss] of Object.entries(VIEW.sessions)) {
      const key = ss.issue || "p";
      if (!byIssue.has(key)) byIssue.set(key, []);
      byIssue.get(key).push(name);
    }
    return [...byIssue.entries()].map(([ref, sessions]) => ({
      name: ref === "p" ? "미분류" : ref,
      categorized: ref !== "p",
      open: 0,
      lanes: [ref === "p"
        ? { ...issueLane("p", sessions), id: "lane:project:p", kind: "project", ref: "p" }
        : issueLane(ref, sessions)],
    }));
  };
  const v = JSON.parse(JSON.stringify(VIEW));
  v.version = VIEW.version;
  v.from = iso(hours * 60);
  v.hours = hours;
  v.decisions = v.decisions.filter((d) => !drop.has(d.session)).map((d) => ({ ...d, lane: laneOf(d) }));
  if (group !== "session") {
    v.bands = issueBands()
      .map((b) => ({ ...b, lanes: b.lanes.filter((l) => !l.sessions.every((s) => drop.has(s))) }))
      .filter((b) => b.lanes.length);
  } else {
    for (const b of v.bands) b.lanes = b.lanes.filter((l) => !drop.has(l.ref));
    v.bands = v.bands.filter((b) => b.lanes.length);
  }
  if (drop.size) {
    v.sessions = Object.fromEntries(Object.entries(v.sessions).filter(([k]) => !drop.has(k)));
    v.hidden = { sessions: 1, open_by_category: { "비활성": 1 },
                 sessions_by_reason: { "비활성": 1 } };
  }
  return v;
}

const posts = [];
const TYPES = { ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                ".html": "text/html; charset=utf-8" };
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj, status = 200) => {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify(obj));
  };
  if (p.startsWith("/api/")) {
    if (req.method === "POST") {
      let body = "";
      req.on("data", (c) => { body += c; });
      req.on("end", () => {
        posts.push([p, body]);
        json({ ok: true, command: p.split("/").pop(), seq: posts.length, daemon_path: "/x",
               response: { ok: true } });
      });
      return;
    }
    if (p === "/api/timeline/view") return json(viewFor(url));
    if (p === "/api/timeline/version") return json({ version: VIEW.version, static: "fixture", boot: "fixture" });
    if (p === "/api/timeline/commands") return json({ commands: [] });
    if (p.startsWith("/api/timeline/event/")) {
      const key = decodeURIComponent(p.slice("/api/timeline/event/".length));
      const d = VIEW.decisions.find((x) => x.key === key);
      return d ? json(d) : json({ error: "no such event" }, 404);
    }
    if (/^\/api\/timeline\/session\/[^/]+\/context$/.test(p))
      return json({ session: "x", task: "", briefing: null });
    if (/^\/api\/timeline\/session\/[^/]+$/.test(p)) return json({ session: "x", events: [], doc: {} });
    if (p.startsWith("/api/timeline/thread/")) return json({ messages: [] });
    return json({ error: "not in the fixture" }, 404);
  }
  // "/" is the dashboard: the page warms a hidden frame of it 1.5s after boot
  // (ensureWarm), so the fixture answers it with a stand-in document
  if (p === "/") {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
    res.end("<!doctype html><html><head><meta charset=utf-8></head><body>dashboard stub</body></html>");
    return;
  }
  const file = p === "/timeline" || p === "/timeline/" ? path.join(root, "timeline", "index.html")
    : p.startsWith("/static/") ? path.join(root, p.slice("/static/".length)) : null;
  if (!file || !fs.existsSync(file)) { res.writeHead(404); res.end("not found"); return; }
  res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream",
                       "Cache-Control": "no-store" });
  res.end(fs.readFileSync(file));
});

const cursorStore = (page) => page.evaluate(() => localStorage.getItem("claunch.timeline.cursor"));
const laneIds = (page) => page.$$eval(".lane-id", (els) => els.map((e) => e.textContent));
const click = (page, sel) => page.evaluate((s) => {
  const el = document.querySelector(s);
  if (!el) throw new Error(`no ${s}`);
  el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
}, sel);
const state = (page) => page.evaluate(() => ({
  selected: st.selected, lane: st.selectedLane, backlog: st.selBacklog,
  from: Date.parse(st.view.from), t0: st.t0, t1: st.t1,
  pos: document.querySelector("#cursor-pos").textContent,
  title: (document.querySelector("#detail .title") || {}).textContent || "",
  laneSel: [...document.querySelectorAll(".lane-sel .lane-id")].map((e) => e.textContent),
}));

(async () => {
  const port = await safeListen(server);
  const browser = budgeted(await chromium.launch());
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const missing = [];
  page.on("response", (r) => { if (r.status() === 404) missing.push(r.url()); });
  page.on("console", (m) => { if (m.type() === "error" && !/404/.test(m.text())) errors.push(m.text()); });
  try {
    await page.goto(`http://127.0.0.1:${port}/timeline/`, { waitUntil: "networkidle" });
    await page.waitForSelector(".lane-row");

    // 1. the default grouping and the band names
    assert.equal(await page.$eval("#group", (e) => e.value), "session");
    const bands = await page.$$eval(".band-text", (els) => els.map((e) => e.textContent));
    assert.deepEqual(bands, ["cflow-v2 / gates", "미분류"], `bands: ${JSON.stringify(bands)}`);

    // 2. the spawn tree orders the lanes inside the band
    assert.deepEqual(await laneIds(page),
      ["lead", "w1", "w3", "w2"], "a child session sits under the session that spawned it");
    const indents = await page.$$eval(".lane-row", (rows) => rows.map((r) => r.querySelectorAll(".lane-tree").length));
    assert.deepEqual(indents, [0, 1, 1, 0], "the children are drawn indented");

    // 3. the panel's gate buttons answer
    await click(page, '.hit[data-dec="gate:lead:r1:ask:ask2-x"]');
    const opts = await page.$$eval("#detail .opt[data-opt]", (els) => els.map((e) => e.dataset.opt));
    assert.deepEqual(opts, ["approve", "decline", "reframe"]);
    await click(page, '#detail .opt[data-opt="approve"]');
    await page.waitForSelector("#confirm .confirm");
    assert.match(await page.$eval("#confirm", (e) => e.textContent), /응답: approve/);
    await click(page, "#c-go");
    await page.waitForFunction(() => /전송됨/.test((document.querySelector("#result") || {}).textContent || ""));
    const gatePost = posts.find(([p]) => p === "/api/timeline/cmd/gate.answer");
    assert.ok(gatePost, "the press posted gate.answer");
    assert.deepEqual(JSON.parse(gatePost[1]),
      { key: "gate:lead:r1:ask:ask2-x", option: "approve", reason: "" });

    // 4. the cursor is stored and comes back, on a highlighted lane
    await click(page, '.hit[data-dec="qa:q1"]');
    await page.waitForTimeout(150);
    const stored = JSON.parse(await cursorStore(page));
    assert.equal(stored.key, "qa:q1");
    assert.equal(stored.lane, "session:w1");
    assert.ok(await page.$eval(".lane-sel .lane-id", (e) => e.textContent === "w1"),
      "the selected decision's lane is highlighted");
    assert.ok(await page.$(".sel-halo, .cursor-halo"), "the selected point carries a halo");

    await page.reload({ waitUntil: "networkidle" });
    await page.waitForSelector(".lane-row");
    await page.waitForTimeout(300);
    const title = await page.$eval("#detail .title", (e) => e.textContent);
    assert.match(title, /설계 확인/, `the panel came back on the stored decision: ${title}`);
    assert.deepEqual(JSON.parse(await cursorStore(page)).key, "qa:q1");

    // 5. a control hands the keyboard back to the canvas
    await page.selectOption("#group", "pm");
    await page.waitForTimeout(500);
    assert.equal(await page.evaluate(() => document.activeElement.id), "canvas",
      "the select gives focus back");
    const before = await page.$eval("#cursor-pos", (e) => e.textContent);
    await page.keyboard.press("ArrowRight");
    await page.waitForTimeout(200);
    const after = await page.$eval("#cursor-pos", (e) => e.textContent);
    assert.notEqual(after, before, "ArrowRight still walks the decisions");

    // 6. 「표시 기간」 bounds the walk: the waiting decisions inside it, then one
    //    block for everything before it, and both ends hold still. Since the
    //    tier walk (2026-11-16, th-352803) the walk's first stop is the group
    //    nearest the anchor, so ← is pressed until it holds still instead of
    //    assuming one press reaches the block.
    await page.selectOption("#group", "session");
    await page.waitForTimeout(600);
    await click(page, '.hit[data-dec="gate:lead:r1:ask:ask2-x"]');
    await page.waitForTimeout(600);
    let s = await state(page);
    let guard = 0;
    while (!s.backlog && guard < 20) {
      await page.keyboard.press("Shift+ArrowLeft");
      await page.waitForTimeout(250);
      s = await state(page);
      guard += 1;
    }
    assert.equal(s.backlog, true, `← held still at the walk's first stop (after ${guard} presses)`);
    assert.match(s.pos, /표시 기간 이전부터 대기 1건/, `cursor position: ${s.pos}`);
    assert.match(s.title, /표시 기간\(24시간\) 이전에 생겨/, `panel: ${s.title}`);
    assert.ok(s.t0 >= s.from - 1,
      `an automatic move stops at the range's own from, with no margin (t0 ${s.t0} vs from ${s.from})`);
    assert.equal(await page.evaluate(() => document.querySelectorAll(".outrange").length), 0,
      "a move that stays inside the range draws no out-of-range strip");

    // the block lives in the lane-label column: at the floor the range begins at
    // the axis's left edge, so a block drawn inside it would cover the range's
    // first decisions (claunch-ue1q6.3.2)
    const geom = await page.evaluate(() => {
      const box = (el) => {
        const r = el.getBoundingClientRect();
        return { x: r.x, y: r.y, w: r.width, h: r.height };
      };
      const block = document.querySelector("[data-backlog] rect.bundle");
      const edge = document.querySelector(".gutter-edge");
      return {
        block: block ? box(block) : null,
        edge: edge ? box(edge) : null,
        glyphs: [...document.querySelectorAll("#canvas [data-dec]")].map(box),
      };
    });
    assert.ok(geom.block, "the backlog block is drawn at the floor");
    assert.ok(geom.block.x + geom.block.w <= geom.edge.x,
      `the block ends inside the gutter (block right ${geom.block.x + geom.block.w} vs axis left ${geom.edge.x})`);
    const under = geom.glyphs.filter((g) => g.x < geom.block.x + geom.block.w && g.x + g.w > geom.block.x
      && g.y < geom.block.y + geom.block.h && g.y + g.h > geom.block.y);
    assert.equal(under.length, 0,
      `${under.length} decision glyphs are covered by the backlog block (${JSON.stringify(under.slice(0, 3))})`);

    // the strip belongs to looking further back by hand: a drag past the range
    // shades and names it, and no walk ever has to
    const box = await page.$eval("#canvas", (e) => {
      const r = e.getBoundingClientRect();
      return { x: r.x, y: r.y, w: r.width, h: r.height };
    });
    const panY = box.y + Math.min(box.h - 80, 400);
    const panX = box.x + box.w * 0.5;
    await page.mouse.move(panX, panY);
    await page.mouse.down();
    await page.mouse.move(panX + 260, panY, { steps: 12 });
    await page.mouse.up();
    await page.waitForTimeout(250);
    const panned = await state(page);
    assert.ok(panned.t0 < panned.from,
      `a hand pan goes back before the range (t0 ${panned.t0} vs from ${panned.from})`);
    assert.equal(await page.evaluate(() => document.querySelectorAll(".outrange").length > 0), true,
      "the strip left of the range is drawn once a hand pan shows it");
    assert.equal(await page.evaluate(() => [...document.querySelectorAll(".outrange-text")]
      .some((e) => /표시 기간 밖/.test(e.textContent))), true, "the strip is named");

    await page.keyboard.press("Shift+ArrowLeft");
    await page.waitForTimeout(400);
    let s2 = await state(page);
    assert.equal(s2.backlog, true, "the first stop holds still instead of wrapping");
    assert.equal(s2.selected, s.selected);

    await page.keyboard.press("Shift+ArrowRight");
    await page.waitForTimeout(700);
    s2 = await state(page);
    assert.equal(s2.backlog, false, "→ from the block leaves it");
    const firstStop = await page.evaluate((k) => {
      const d = st.view.decisions.find((x) => x.key === k);
      return d ? Date.parse(d.t) - Date.parse(st.view.from) : null;
    }, s2.selected);
    assert.ok(firstStop !== null && firstStop >= 0,
      `→ enters the range on a decision inside it (${s2.selected})`);

    // the far end holds still too. The tier walk's last stop is the one
    // farthest from the anchor (2026-11-16, th-352803), not the newest
    // decision, so the walk is pressed until the selection stops moving.
    const visited = new Set([s2.selected]);
    let last = s2.selected;
    for (let i = 0; i < 30; i += 1) {
      await page.keyboard.press("Shift+ArrowRight");
      await page.waitForTimeout(120);
      const cur = (await state(page)).selected;
      if (cur === last) break;
      last = cur;
      visited.add(cur);
    }
    await page.keyboard.press("Shift+ArrowRight");
    await page.waitForTimeout(300);
    assert.equal((await state(page)).selected, last, "the last stop holds still instead of wrapping");
    // the anchor is pinned for the whole walk: re-measuring it from each new
    // selection would circle between the two nearest lanes and never reach the
    // far ones (reviewer, 2026-11-16)
    const walkKeys = await page.evaluate(
      () => walkStops(true).filter((x) => x.k === "dec").map((x) => x.d.key));
    assert.deepEqual([...visited].sort(), walkKeys.slice().sort(),
      "every stop of the walk is reached, not just the ones near the anchor");

    // a click is a selection made outside the arrows, so it drops the pin the
    // walk above left behind: the next arrow measures from what was clicked
    // (reviewer, 2026-11-16). Clicked here on a decision glyph, the way a
    // reader gets in, which is the path `selectStop` does not go through.
    await click(page, '.hit[data-dec="qa:q1"]');
    await page.waitForTimeout(300);
    assert.equal(await page.evaluate(() => st.walkAnchorLane), null,
      "a canvas click drops the walk's pinned anchor");
    assert.equal((await state(page)).selected, "qa:q1", "the click selects what was clicked");
    const afterClick = await page.evaluate(
      () => walkStops(true).filter((x) => x.k === "dec").map((x) => x.d.key));
    if (afterClick.length > 1) {
      await page.keyboard.press("Shift+ArrowRight");
      await page.waitForTimeout(400);
      assert.equal((await state(page)).selected, afterClick[1],
        "→ after a click walks the order measured from the click");
    }

    // 7. a filter change re-places the selection in the new view
    await click(page, '.hit[data-dec="qa:q1"]');
    await page.waitForTimeout(600);
    await page.selectOption("#group", "pm");
    await page.waitForTimeout(700);
    s = await state(page);
    assert.equal(s.selected, "qa:q1", "the decision stays selected across a 묶음 change");
    assert.deepEqual(s.laneSel, ["x-2"], `the lane highlight followed the decision: ${JSON.stringify(s.laneSel)}`);

    await page.selectOption("#group", "session");
    await page.waitForTimeout(700);
    await page.selectOption("#active", "1");     // the fixture drops w1 and its decisions
    await page.waitForTimeout(800);
    s = await state(page);
    assert.notEqual(s.selected, "qa:q1", "a selection the filter dropped is re-placed");
    assert.equal(s.selected, "gate:lead:r1:ask:ask2-x",
      `the first waiting decision of the new view: ${JSON.stringify(s.selected)}`);
    assert.doesNotMatch(s.title, /설계 확인/, `the panel follows the new selection: ${s.title}`);

    // 8. a poll does not move the selection
    VIEW.version += 1;
    await page.waitForTimeout(3600);
    const polled = await state(page);
    assert.equal(polled.selected, s.selected, "a poll leaves the selection where it was");
    assert.equal(polled.title, s.title);

    // 9. the block is the cursor: a reload comes back to it
    await page.selectOption("#active", "24");
    await page.waitForTimeout(800);
    await page.keyboard.press("Shift+ArrowLeft");       // the gate is the first stop: to the block
    await page.waitForTimeout(400);
    await page.keyboard.press("Shift+ArrowLeft");       // it holds
    await page.waitForTimeout(400);
    await click(page, '[data-backlog]');
    await page.waitForTimeout(600);
    assert.equal((await state(page)).backlog, true);
    assert.equal(JSON.parse(await cursorStore(page)).backlog, true, "the block is stored as the cursor");
    await page.reload({ waitUntil: "networkidle" });
    await page.waitForSelector(".lane-row");
    await page.waitForTimeout(400);
    s = await state(page);
    assert.equal(s.backlog, true, "the reload reopens on the block");
    assert.match(s.title, /표시 기간\(24시간\) 이전에 생겨/, `panel: ${s.title}`);

    // 10. the ignore button posts the mark for the selected decision
    await click(page, '.hit[data-dec="qa:q1"]');
    await page.waitForTimeout(500);
    await page.waitForSelector("#toggle-ignore");
    await click(page, "#toggle-ignore");
    await page.waitForTimeout(600);
    const ig = posts.find(([p]) => p === "/api/timeline/cmd/decision.ignore");
    assert.ok(ig, "the ignore button posted decision.ignore");
    assert.deepEqual(JSON.parse(ig[1]), { key: "qa:q1", ignored: true });

    assert.deepEqual(missing.filter((u) => !/favicon/.test(u)), [], "no fixture path is missing");
    assert.deepEqual(errors, []);
    console.log("ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
