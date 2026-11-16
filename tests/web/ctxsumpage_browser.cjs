/* The context page in a real browser (claunch-5cijd.5, reworked in
   claunch-5cijd.7).

   Serves the real static/ctxsum/ page against a fixture of /api/ctxsum/*, so
   what is measured is the page's own code:
     0. the page is one column: the empty settings line (#llm-select) first,
        then the focus and the stack, the latest-first list, the tree;
     1. the tree draws the API's nodes in the API's order: session cards
        (goal, state, progress, open, unanswered count, last activity), bundle
        cards, a `merged` path, a pruned branch as one line; the tree's own
        bookkeeping (bundle kind, pending placement, a fold) is not text;
     2. a bundle the quiet filter left with one child draws as that child
        with the bundle in front (ASSIGN 2);
     3. the excluded count is shown and 「종료된 가지 포함」 reads quiet=1; a
        bundle with fewer than two summarized children offers no summary;
     4. → on a pruned branch reads prune=0 and draws its children; ←/→ fold
        and unfold a bundle; ↑/↓ and j/k move the selection;
     5. a bundle summary is requested (POST tree/bundles) only when a bundle
        without one is opened, once; a bundle that has one posts nothing; a
        refusal is said in Korean, not as the API's code;
     6. the view buttons read view=spawn and view=issue and redraw;
     7. the first area: the focus card and the stack entries carry the whole
        cumulative summary, the stopping point and what waits;
     7b. the latest-first list: the API's `recent` in its order without the
        focus and the stack, six of them and 「더 보기」, each with its summary
        open; a session with no summary is its task and issue title; a
        deferred and a failed summary say so; how recent a session is shows in
        the name's weight, and the orange left edge only on what waits; the
        never-touched live sessions (`fresh`) are one 「닿은 적 없는 세션 N개: …」 line;
        the buttons are on the selected card only;
     8. o opens the item panel: POST touch kind=panel, the segment list, the
        latest segment's summary and its event quotes, and the stack the
        touch answered with;
     9. an event id is a link that opens the session window on that pane
        (QA: setSessLayout pane qa + QaPane.reveal), with POST touch kind=open;
    10. Shift+O opens the session window on #/s/<session> with no pane, posts
        kind=open, and Escape closes the window, then the panel;
    11. m moves a node: Enter on a target posts tree/move {node, parent}, the
        new-bundle field posts {node, new_group}; other views post nothing;
    11c. 「전체 펼치기」 / e reads the tree unpruned and opens every branch,
        「전체 접기」 / c folds every branch;
    11d. at 1400×900 with three stack entries shown, six latest-first cards
        and the fresh line, the tree's first row is on the first screen;
    11e. a `stale` stack entry is never among the first cards: it is behind
        「더 보기」, dimmed, and with only stale entries a line says where they
        are (claunch-5cijd.9 R2);
    12. with summaries off the page says that the stack and the list still
        work, offers no summary request and still draws the tree; a session
        with no summary, task or issue shows its briefing's one-line marked
        「브리핑」, and one with a task does not (claunch-5cijd.9 R4); an empty
        tree says there is nothing to show. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css" };
const NOW = Date.now() / 1000;

const session = (name, extra = {}) => ({
  id: `s:${name}`, kind: "session", session: name, label: name, status: "busy", issue: null,
  issue_title: "", spawn_parent: null, via: "spawn", anchor: false, summary: null, title: "",
  unanswered: 0, unanswered_items: [], touched_at: null, touch_kind: "", in_stack: false,
  focus: false, attention: false, sessions: 1, ended: false, children: [], pruned: false,
  task: "", summary_state: null, active_at: null, created_at: null, touches: 0,
  recent_at: extra.touched_at || null, busy: (extra.status || "busy") === "busy",
  live: extra.ended ? 0 : 1, ...extra,
});
const group = (id, kind, label, children, extra = {}) => ({
  id, kind: "group", group_kind: kind, label, anchor: null, issue: null, summary: null,
  touched_at: null, unanswered: 0, attention: false,
  sessions: children.reduce((n, c) => n + c.sessions, 0), ended: false, children, pruned: false,
  live: children.reduce((n, c) => n + (c.live || 0), 0), busy: children.some((c) => c.busy),
  summarized: children.filter((c) => c.summary).length,
  recent_at: children.reduce((m, c) => Math.max(m, c.recent_at || 0), 0) || null, touches: 0, ...extra,
});
const sum = (goal, state, extra = {}) => ({ goal, state, progress: [], open: [], revision: 1, created_at: NOW - 100, ...extra });

const fx = { enabled: true, empty: false, bare: false, focus: "lead", stack: ["w1"], tall: false, top: "", stale: [] };
const log = [];   // every API request: {method, path, query, body}

const LEAD = () => group("g:session:lead", "session", "리드 세션의 목표", [
  session("lead", { anchor: true, focus: fx.focus === "lead", attention: true, touched_at: NOW - 30, touch_kind: "input",
    issue: "x-1", issue_title: "상위 이슈", summary: sum("리드 세션의 목표", "워커를 기다리는 중") }),
  session("w1", { in_stack: fx.stack.includes("w1"), focus: fx.focus === "w1", attention: true, unanswered: 2,
    unanswered_items: [{ kind: "qa", ref: "qa-1", quote: "설계를 확인해 주세요", ts: NOW - 500 }],
    touched_at: NOW - 600, touch_kind: "answer", issue: "x-1.1", touches: 12,
    summary: sum("원장 형식을 정한다", "형식 초안을 올림", { progress: ["조사", "초안 작성", "검토 요청", "수정"], open: ["형식 확정 대기"] }) }),
], { anchor: "lead", issue: "x-1", attention: true, unanswered: 2, touched_at: NOW - 30,
     summary: { title: "원장 작업 묶음", common: "원장 형식과 API를 함께 정한다", differences: ["lead: 조율", "w1: 형식"], id: 7, created_at: NOW - 50, stale: false } });
const SOLO = () => session("solo", { via: "topic", touched_at: NOW - 4000, touch_kind: "visit",
  summary: sum("혼자 도는 조사", "측정 중"), briefing: "혼자 도는 조사의 브리핑 한 줄",
  merged: [{ id: "g:topic:1", group_kind: "topic", label: "주제 A", anchor: null, issue: null }] });
const QUIETP = (all) => group("g:session:qp", "session", "조용한 부모", all
  ? [session("q1", { summary: sum("살아 있는 자식", "진행 중"), touched_at: NOW - 9000, touch_kind: "input" }),
     session("q2", { status: "exited", ended: true }), session("q3", { status: "gone", ended: true })]
  : [session("q1", { summary: sum("살아 있는 자식", "진행 중"), touched_at: NOW - 9000, touch_kind: "input" })],
  all ? { anchor: "qp", sessions: 3 } : { anchor: "qp", sessions: 3, quiet: { nodes: 2, sessions: 2 } });
const OLD = (prune) => group("g:topic:2", "topic", "오래된 주제", prune ? [] : [
  session("old1", { via: "topic", summary: sum("옛 작업 1", "멈춤") }), session("old2", { via: "topic" }),
], { sessions: 2, live: 2, pruned: prune });
const USERG = () => group("g:user:1", "user", "사용자 묶음", [
  session("u1", { via: "user", summary: sum("u1 목표", "u1 상태") }), session("u2", { via: "user", summary: sum("u2 목표", "u2 상태") }),
]);
const PEND = () => session("pend", { via: "pending", status: "idle", task: "대기 세션의 태스크", issue: "x-9", issue_title: "대기 이슈 제목",
  briefing: "task가 있으면 쓰지 않는 브리핑",
  created_at: NOW - 5 * 86400,
  // a bundle named after the task adds nothing in front of it (A4)
  merged: [{ id: "g:topic:9", group_kind: "topic", label: "대기 세션의 태스크", anchor: null, issue: null }] });
/* In `fresh` only: a live session made a minute ago that nobody touched. */
const NEWB = () => session("newb", { status: "idle", task: "막 만든 세션", created_at: NOW - 60 });
/* Five more touched sessions: the latest-first list has more than it draws.
   r1's task is its issue's title, which the card's head then leaves out (A1). */
const OLDER = () => [1, 2, 3, 4, 5].map((i) => session(`r${i}`, { status: "idle", touched_at: NOW - 86400 * (5 + i), touch_kind: "visit",
  ...(i === 1 ? { task: "상위 이슈", issue: "x-1", issue_title: "상위 이슈" } : { summary: sum(`r${i} 목표`, "멈춤") }) }));
/* In the latest-first list only: a session last touched three days ago, one
   the budget deferred and one whose last summary attempt failed. */
const AGED = () => session("aged", { status: "idle", touched_at: NOW - 3 * 86400 - 60, touch_kind: "visit", summary: sum("사흘 전 작업", "멈춤"),
  // a title far wider than a card: the head stays one line (REVIEW NOTE 4)
  issue: "x-3", issue_title: "카드 폭보다 훨씬 긴 이슈 제목이 머리 줄을 두 줄로 밀어내지 않고 한 줄 안에서 잘리는지 보는 문장입니다 ".repeat(2) });
const LATE = () => session("late", { status: "idle", touched_at: NOW - 86400 * 4, task: "예산을 기다리는 세션",
  summary_state: { state: "deferred", error: "budget_exceeded", at: NOW - 60 } });
const BROKE = () => session("broke", { status: "idle", touched_at: NOW - 86400 * 5, task: "요약이 실패한 세션",
  summary_state: { state: "failed", error: "LLM call timed out after 60s", at: NOW - 90, stage: "segment" } });

function treeFor(q) {
  const view = q.get("view") || "unified";
  const prune = q.get("prune") !== "0", quiet = q.get("quiet") === "1";
  let roots;
  if (fx.empty) roots = [];
  else if (view === "spawn") roots = [group("g:session:lead", "session", "리드 세션의 목표", [
    session("lead", { anchor: true }), session("w1"), session("solo")], { anchor: "lead" }), session("pend")];
  else if (view === "issue") roots = [group("g:issue:x-1", "issue", "x-1 상위 이슈", [session("lead"), session("w1")], { issue: "x-1", summarized: 2 }),
    group("g:noissue", "noissue", "이슈 없음", [session("solo"), session("pend")])];
  else roots = [LEAD(), SOLO(), QUIETP(quiet), OLD(prune), USERG(), PEND(), ...(quiet ? [session("gone1", { status: "gone", ended: true })] : [])];
  /* tall: forty more roots, and the last touched one sorts first -- what a
     touch does to the real tree's sibling order */
  if (fx.tall && view === "unified") {
    roots = [...roots, ...Array.from({ length: 40 }, (_, i) => session(`t${i}`))];
    roots.sort((x, y) => (y.id === `s:${fx.top}`) - (x.id === `s:${fx.top}`));
  }
  const flatList = [];
  const gather = (n) => { if (n.kind === "session") flatList.push({ ...n, children: [] }); (n.children || []).forEach(gather); };
  if (view === "unified" && !fx.empty) [LEAD(), SOLO(), QUIETP(false), AGED(), LATE(), BROKE(), ...OLDER(), PEND(), NEWB()].forEach(gather);
  const recent = flatList.filter((n) => n.recent_at).sort((x, y) => y.recent_at - x.recent_at);
  // the API's `fresh`: live sessions with nothing on file, newest first (REVIEW NOTE 3)
  const fresh = flatList.filter((n) => !n.recent_at && n.live).sort((x, y) => y.created_at - x.created_at);
  if (fx.bare) {
    const strip = (n) => { n.summary = null; (n.children || []).forEach(strip); };
    roots.forEach(strip); recent.forEach(strip);
  }
  return {
    view, generated_at: Date.now() / 1000,
    settings: { enabled: fx.enabled, prune, flatten: true, quiet, prune_after: 43200, stack_max: 12 },
    roots, recent, fresh,
    counts: { sessions: fx.empty ? 0 : 14, groups: 5, pending: 1, pruned: 1,
              quiet_roots: quiet ? 0 : 4, quiet_sessions: quiet ? 0 : 9,
              live: fx.empty ? 0 : 12, unanswered: fx.empty ? 0 : 2,
              last_activity: fx.empty ? null : NOW - 30, summarized: fx.bare || fx.empty ? 0 : 6 },
    focus: { session: fx.focus, at: NOW - 30 }, stack: fx.stack,
  };
}
const ENTRY = {
  w1: { gist: "원장 형식 확정", gist_source: "segment", goal: "원장 형식을 정한다", state: "형식 초안을 올림",
        open: ["형식 확정 대기"], progress: [],
        waiting: [{ kind: "gate", key: "ask2-x", ref: "ask2-x", quote: "진행해도 됩니까", ts: NOW - 700, open: true },
                  { kind: "qa", key: "qa-0", ref: "qa-0", quote: "이미 답한 질문", ts: NOW - 900, open: false }] },
  lead: { gist: "워커 보고 확인", gist_source: "exchange", goal: "리드 세션의 목표", state: "", waiting: [] },
};
/* `fx.stale`: entries the API marks stale (nothing open waiting, stopped
   over `stale_after` ago); the API lists them after the rest (claunch-5cijd.9 R2). */
function stackView() {
  const entries = fx.stack.map((s, i) => ({ id: i + 1, session: s, node: `s:${s}`, left_for: fx.focus,
      stopped_at: fx.stale.includes(s) ? NOW - 3 * 3600 - i : NOW - 600 - i, stale: fx.stale.includes(s),
      pushed_at: NOW - 20, removed_at: null, removed_by: null, gist: "", gist_source: "", waiting: [], goal: "", state: "", ...(ENTRY[s] || {}) }));
  return {
    focus: { session: fx.focus, at: NOW - 30 },
    entries: [...entries.filter((e) => !e.stale), ...entries.filter((e) => e.stale)],
    stale_after: 7200, removed: [],
  };
}
const EVENTS = [
  { id: 1, session: "w1", kind: "thread", key: "m-1", ref: "m-1", container: "th-a", author: "user", ts: NOW - 5000,
    title: "형식 논의", quote: "형식은 표로 정리해 주세요", needs_answer: 0, status: "", answer: "", segment_id: 11, data: { thread: "th-a" } },
  { id: 2, session: "w1", kind: "qa", key: "qa-1", ref: "qa-1", container: "", author: "agent", ts: NOW - 500,
    title: "설계 확인", quote: "설계를 확인해 주세요", needs_answer: 1, status: "open", answer: "", segment_id: 12, data: {} },
  { id: 3, session: "w1", kind: "gate", key: "ask2-x", ref: "ask2-x", container: "r1@w1@main", author: "agent", ts: NOW - 700,
    title: "landing", quote: "진행해도 됩니까", needs_answer: 1, status: "open", answer: "", segment_id: 12, data: { scope: "w1@main" } },
  { id: 4, session: "w1", kind: "plan", key: "r1/1/d-a", ref: "d-a", container: "r1/1", author: "agent", ts: NOW - 300,
    title: "방식", quote: "방식을 고른다", needs_answer: 1, status: "answered", answer: "A안", segment_id: null, data: {} },
];
const SEGMENTS = [
  { id: 11, session: "w1", ordinal: 1, status: "closed", ts_start: new Date((NOW - 6000) * 1000).toISOString(), title: "첫 구간 제목", summarized: true, events: 1 },
  { id: 12, session: "w1", ordinal: 2, status: "closed", ts_start: new Date((NOW - 900) * 1000).toISOString(), title: "둘째 구간 제목", summarized: true, events: 2 },
];

const DASH = `<!doctype html><html><head><meta charset=utf-8></head><body>dashboard stub<script>
window.__calls = []; const lay = {};
window.sessLayoutFor = (n) => lay[n] || {};
window.setSessLayout = (n, p) => { lay[n] = { ...(lay[n] || {}), ...p }; window.__calls.push(["layout", n, p.pane]); };
window.QaPane = { reveal: (n, id) => window.__calls.push(["qa", n, id]) };
window.ThreadsPane = { focus: (n, id) => window.__calls.push(["thread", n, id]) };
</script></body></html>`;

/* GET /api/ctxsum as the settings line reads it */
const settingsDoc = () => ({
  settings: { enabled: fx.enabled !== false, scope: "all", scope_sessions: [], jev_openers: "person",
    budget_tokens: 5000000, budget_jev_share: 0.8, llm_timeout: 180, backfill: "none",
    summary_length: "default", jev_boundary: "before", jev_min_confidence: 0.6,
    segment_max_exchanges: 12, segment_max_chars: 20000, segment_idle: 300, segment_max_age: 7200,
    jev_model: "jev-latest", jev_model_pin: "", llm_configured: true, llm_model: "deepseek-x",
    llm_preset: "", llm_preset_missing: false, llm_resolved_preset: "gw", llm_cache: "measured",
    llm_presets: [{ id: "gw", model: "deepseek-x", usable: true, cache: "measured" },
                  { id: "direct", model: "claude-haiku-5-5", usable: true, cache: "no_marker" }],
    enabled_at: NOW },
  sessions: [],
  budget: { limit_tokens: 5000000, used_tokens: 120000, calls: 30, exceeded: false, jev_exceeded: false,
    cache: { calls: 30, reported_calls: 30, prompt_tokens: 60000, cached_tokens: 6000, hit_ratio: 0.1, by_kind: {} } },
  targets: { scope: "all", live: 12, sessions: 12, pending: 0 },
});

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj, status = 200) => {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify(obj));
  };
  // the settings line's module (static/ctxsum/settings.js, claunch-5cijd.8)
  // reads and writes /api/ctxsum itself
  if (p === "/api/ctxsum") {
    let raw = "";
    req.on("data", (c) => { raw += c; });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : null;
      log.push({ method: req.method, path: "", query: url.search, body });
      if (req.method === "PUT") {
        if (body && "llm_timeout" in body && !(body.llm_timeout >= 10 && body.llm_timeout <= 1800))
          return json({ error: "요약 호출 제한 시간(초)(llm_timeout)은 10 이상 1800 이하의 값이어야 합니다." }, 400);
        if (body && "enabled" in body) fx.enabled = body.enabled;
      }
      return json(settingsDoc());
    });
    return;
  }
  if (p.startsWith("/api/ctxsum/")) {
    const route = p.slice("/api/ctxsum/".length);
    let raw = "";
    req.on("data", (c) => { raw += c; });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : null;
      log.push({ method: req.method, path: route, query: url.search, body });
      if (req.method === "GET") {
        if (route === "tree") return json(treeFor(url.searchParams));
        if (route === "stack") return json(stackView());
        if (route === "sessions/w1") return json({ session: "w1", cursor: {}, summary: { fields: sum("원장 형식을 정한다", "형식 초안을 올림") },
          segments: SEGMENTS, events: EVENTS, unanswered: EVENTS.filter((e) => e.status === "open") });
        if (route === "sessions/w1/segments/12") return json({ segment: SEGMENTS[1],
          summary: { fields: { title: "둘째 구간 제목", summary: "둘째 구간의 요약 본문", decisions: ["표 형식으로 정함"], open: ["확정 대기"] } },
          exchanges: [], events: EVENTS.filter((e) => e.segment_id === 12) });
        if (route === "sessions/w1/segments/11") return json({ segment: SEGMENTS[0], summary: null, exchanges: [],
          events: EVENTS.filter((e) => e.segment_id === 11) });
        if (/^sessions\/[^/]+$/.test(route)) return json({ session: route.slice(9), cursor: null, summary: null, segments: [], events: [], unanswered: [] });
        return json({ error: "not in the fixture" }, 404);
      }
      if (route === "touch") {
        const s = body.session;
        fx.top = s;
        if (s !== fx.focus) { fx.stack = [fx.focus, ...fx.stack.filter((x) => x !== s && x !== fx.focus)]; fx.focus = s; }
        return json({ touch: { id: log.length, session: s, kind: body.kind || "open", at: NOW, new: true }, ...stackView() });
      }
      if (route === "stack/remove") { fx.stack = fx.stack.filter((x) => x !== body.session); return json(stackView()); }
      if (route === "tree/move") return json({ node: body.node, parent: body.new_group ? "g:user:9" : body.parent === "root" ? "" : body.parent });
      if (route === "tree/bundles" && body.node === "g:issue:x-1") return json({ error: "not_enough_members" }, 409);
      if (route === "tree/bundles") return json({ view: body.view, node: body.node, written: true,
        summary: { title: "새로 쓴 요약", common: "요청으로 만든 공통 요약", differences: ["u1", "u2"], id: 9, created_at: NOW, stale: false } });
      return json({ error: "not in the fixture" }, 404);
    });
    return;
  }
  if (p === "/") { res.writeHead(200, { "Content-Type": TYPES[".html"], "Cache-Control": "no-store" }); res.end(DASH); return; }
  const file = p.startsWith("/static/") ? path.join(root, p.slice("/static/".length)) : null;
  if (!file || !fs.existsSync(file)) { res.writeHead(404); res.end("not found"); return; }
  res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
  res.end(fs.readFileSync(file));
});

const ids = (page) => page.$$eval(".row", (els) => els.map((e) => e.dataset.id));
const sel = (page) => page.$eval(".row.sel", (e) => e.dataset.id).catch(() => null);
const text = (page, s) => page.$eval(s, (e) => e.textContent.replace(/\s+/g, " ").trim());
const flat = (page, s) => page.$eval(s, (e) => e.textContent.replace(/\s+/g, ""));
const posts = (route) => log.filter((r) => r.method === "POST" && r.path === route);
const gets = (re) => log.filter((r) => r.method === "GET" && r.path === "tree" && re.test(r.query));
const pick = async (page, id) => { await page.click(`.row[data-id="${id}"] .name`); assert.equal(await sel(page), id); };
/* The page counts its own requests in flight (st.busy); what follows a
   response without another request is drawn before the next task. */
const settle = (page) => page.waitForFunction(() => window.ctxsumPage && window.ctxsumPage.st.busy === 0);
const frameState = (page) => page.evaluate(() => {
  const box = document.querySelector("#win-backdrop");
  if (!box) return null;
  const w = box.querySelector("iframe").contentWindow;
  return { off: box.classList.contains("win-off"), hash: w.location.hash, calls: w.__calls || [] };
});

(async () => {
  const port = await safeListen(server);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const missing = [];
  page.on("response", (r) => { if (r.status() === 404) missing.push(r.url()); });
  // the 409 is step 5's refused bundle summary, which the fixture answers on purpose
  page.on("console", (m) => { if (m.type() === "error" && !/status of (404|409)/.test(m.text())) errors.push(m.text()); });
  const open = async () => {
    await page.goto(`http://127.0.0.1:${port}/static/ctxsum/index.html`, { waitUntil: "networkidle" });
    await page.waitForFunction(() => document.documentElement.dataset.booted === "1");
  };
  try {
    await open();

    // 0. one column, in the order the issue fixes
    assert.deepEqual(await page.evaluate(() => [...document.body.children].slice(0, 2).map((e) => e.id)), ["llm-select", "top"]);
    // the settings line is static/ctxsum/settings.js's (claunch-5cijd.8): one
    // line by default, the rest folded under 「설정」
    await page.waitForSelector('#llm-select [data-f="enabled"]');
    const line = await page.$eval("#llm-select", (e) => ({ h: e.getBoundingClientRect().height,
      detail: e.querySelector(".cs-detail").hidden, text: e.querySelector(".cs-line").textContent }));
    assert.ok(line.h <= 60 && line.detail, `the settings line is one line: ${JSON.stringify(line)}`);
    for (const part of ["요약 생성", "요약 LLM", "캐시: 자동 캐시 실측", "대상 12/12개", "캐시 적중 10%"])
      assert.ok(line.text.includes(part), `the settings line shows ${part}: ${line.text}`);
    assert.deepEqual(await page.$$eval("#page > section", (els) => els.map((e) => e.id)), ["now", "recent", "tree-wrap"]);
    const tops = await page.evaluate(() => ["#focus-card", "#stack-list", "#recent-list", "#tree"].map((q) => document.querySelector(q).getBoundingClientRect().top));
    assert.deepEqual([...tops].sort((x, y) => x - y), tops, `focus, stack, latest-first list, tree: ${tops}`);
    assert.equal(await text(page, "#now h2"), "현재 focus 지금 보고 있는 세션");
    assert.ok((await text(page, "#now")).includes("stack 돌아갈 자리 · 최근에 떠난 순"));
    assert.equal(await text(page, "#recent h2"), "최근 닿은 세션 최근순 10 더 보기 (4개 더)", "「더 보기」 is in the heading");

    // 1. the tree: the API's nodes in the API's order
    // the session's own bundle is drawn as the session: s:lead is not a row of its own (A3)
    assert.deepEqual(await ids(page), ["g:session:lead", "s:w1", "s:solo", "s:q1", "g:topic:2", "g:user:1", "s:u1", "s:u2", "s:pend"]);
    assert.equal(await page.$eval('.row[data-id="g:session:lead"]', (e) => e.dataset.host), "s:lead");
    assert.equal(await page.$eval('.view-btn[data-view="unified"]', (e) => e.getAttribute("aria-checked")), "true");
    const w1 = await text(page, '.row[data-id="s:w1"]');
    for (const part of ["w1", "원장 형식을 정한다", "형식 초안을 올림", "초안 작성", "검토 요청", "수정", "형식 확정 대기", "미응답 2", "stack", "10분 전"])
      assert.ok(w1.includes(part), `the w1 card shows ${part}: ${w1}`);
    assert.ok(!w1.includes("조사"), "the card keeps the latest three progress lines");
    const lead = await text(page, '.row[data-id="g:session:lead"]');
    for (const part of ["lead", "x-1", "현재", "리드 세션의 목표", "워커를 기다리는 중", "살아 있음 2 / 전체 2", "원장 작업 묶음"])
      assert.ok(lead.includes(part), `the hosting row shows ${part}: ${lead}`);
    assert.ok(!lead.includes("세션 묶음"), "the kind of a bundle is a tooltip, not text (R7)");
    assert.ok((await page.$eval('.row[data-id="g:session:lead"] .members', (e) => e.title)).includes("세션 묶음"));
    assert.ok(!lead.includes("원장 형식과 API를 함께 정한다"), "a bundle's common text stays folded");
    assert.ok((await flat(page, '.row[data-id="s:solo"]')).startsWith("주제A›solo"), "a merged bundle draws as a path");
    const pruned = await text(page, '.row[data-id="g:topic:2"]');
    assert.ok(pruned.includes("오래된 주제") && pruned.includes("살아 있음 2 / 전체 2") && !pruned.includes("접힘"), pruned);
    assert.ok((await page.$eval('.row[data-id="g:topic:2"] .twisty', (e) => e.title)).includes("접어 둔 가지"));
    const pend = await text(page, '.row[data-id="s:pend"]');
    for (const gone of ["배치 대기", "요약 없음", "닿음 없음"]) assert.ok(!pend.includes(gone), `no ${gone} on a row (R7): ${pend}`);
    assert.ok(pend.includes("대기 세션의 태스크") && pend.includes("대기 이슈 제목") && pend.includes("요약 대기 중"), `no summary: the task and the issue title (R6): ${pend}`);
    assert.equal(await page.$('.row[data-id="s:pend"] .merged'), null, "a bundle named after the task is not drawn in front of it (A4)");
    assert.equal(await text(page, "#counts"), "살아 있는 세션 12 · 미응답 2 · 마지막 활동 방금");
    assert.equal(await page.$eval("#notice", (e) => e.hidden), true);

    // 2. the bundle the quiet filter left with one child is one line
    const q1 = await flat(page, '.row[data-id="s:q1"]');
    assert.ok(q1.startsWith("조용한부모›q1"), q1);
    assert.ok((await page.$eval('.row[data-id="s:q1"] .merged', (e) => e.title)).includes("종료된 세션 2개 제외"));
    assert.equal(await page.$('.row[data-id="g:session:qp"]'), null);

    // 3. the excluded counts, and quiet=1
    assert.equal(await text(page, "#quiet-count"), "(세션 9개 제외됨)");
    await page.check("#quiet"); await settle(page);
    assert.ok(gets(/quiet=1/).length >= 1, "the toggle reads quiet=1");
    assert.deepEqual((await ids(page)).filter((i) => /qp|q\d|gone/.test(i)), ["g:session:qp", "s:q1", "s:q2", "s:q3", "s:gone1"]);
    assert.equal(await text(page, "#quiet-count"), "");
    assert.equal(await page.$('[data-bundle="g:session:qp"]'), null, "one summarized child: no summary is offered (R8)");
    assert.ok(await page.$('[data-bundle="g:user:1"]'), "two summarized children: it is offered");
    await page.uncheck("#quiet"); await settle(page);
    assert.equal(await page.$('.row[data-id="g:session:qp"]'), null);

    // 4. arrows: a pruned branch opens from prune=0, bundles fold, the walk
    await pick(page, "g:topic:2");
    assert.equal(gets(/prune=0/).length, 0);
    await page.keyboard.press("ArrowRight"); await page.waitForSelector('.row[data-id="s:old1"]');
    assert.ok(gets(/prune=0/).length >= 1, "opening a pruned branch reads the unpruned tree");
    assert.ok((await text(page, '.row[data-id="s:old1"]')).includes("옛 작업 1"));
    await page.keyboard.press("ArrowRight");
    assert.equal(await sel(page), "s:old1", "→ on an open branch steps into it");
    await page.keyboard.press("ArrowLeft");
    assert.equal(await sel(page), "g:topic:2", "← on a leaf goes to its parent");
    await page.keyboard.press("ArrowLeft"); await page.waitForSelector('.row[data-id="s:old1"]', { state: "detached" });
    await pick(page, "g:session:lead");
    await page.keyboard.press("ArrowLeft");
    assert.equal(await page.$('.row[data-id="s:w1"]'), null, "← folds a bundle");
    await page.keyboard.press("ArrowRight");
    assert.ok(await page.$('.row[data-id="s:w1"]'), "→ unfolds it");
    await page.keyboard.press("ArrowDown"); assert.equal(await sel(page), "s:w1");
    await page.keyboard.press("j"); assert.equal(await sel(page), "s:solo");
    await page.keyboard.press("ArrowUp"); await page.keyboard.press("k"); assert.equal(await sel(page), "g:session:lead");

    // 5. bundle summaries: asked for only when one that has none is opened
    assert.equal(posts("tree/bundles").length, 0, "drawing the tree asks for no summary");
    await page.click('[data-bundle="g:session:lead"]');
    assert.ok((await text(page, '.row[data-id="g:session:lead"]')).includes("원장 형식과 API를 함께 정한다"));
    assert.equal(posts("tree/bundles").length, 0, "a bundle that has a summary posts nothing");
    await page.click('[data-bundle="g:user:1"]'); await settle(page);
    assert.deepEqual(posts("tree/bundles").map((r) => r.body), [{ node: "g:user:1", view: "unified" }]);
    assert.ok((await text(page, '.row[data-id="g:user:1"]')).includes("요청으로 만든 공통 요약"));
    await page.click('[data-bundle="g:user:1"]'); await page.click('[data-bundle="g:user:1"]'); await settle(page);
    assert.equal(posts("tree/bundles").length, 1, "re-opening it does not ask again");

    // 6. the views
    await page.click('.view-btn[data-view="spawn"]'); await settle(page);
    assert.ok(gets(/view=spawn/).length >= 1);
    assert.deepEqual(await ids(page), ["g:session:lead", "s:w1", "s:solo", "s:pend"]);
    assert.equal(await page.$eval('.view-btn[data-view="spawn"]', (e) => e.getAttribute("aria-checked")), "true");
    await pick(page, "s:pend"); await page.keyboard.press("m");
    assert.equal(await page.$eval("#movebar", (e) => e.hidden), true, "moves are recorded in the unified view only");
    assert.ok((await text(page, "#notice")).includes("통합 보기에서만"));
    await page.click('.view-btn[data-view="issue"]'); await settle(page);
    assert.deepEqual(await ids(page), ["g:issue:x-1", "s:lead", "s:w1", "g:noissue", "s:solo", "s:pend"]);
    await page.click('[data-bundle="g:issue:x-1"]'); await settle(page);
    const refused = await text(page, '.row[data-id="g:issue:x-1"]');
    assert.ok(refused.includes("요약이 있는 자식이 2개 미만이어서") && !refused.includes("not_enough_members"), `a refusal is a sentence (R8): ${refused}`);
    await page.click('.view-btn[data-view="unified"]'); await settle(page);
    assert.equal((await ids(page)).length, 9);
    assert.equal(posts("tree/move").length, 0);

    // 7. the stack area
    const entry = await text(page, '.entry[data-entry="w1"]');
    for (const part of ["w1", "10분 전 떠남", "→ lead", "멈춘 지점", "원장 형식 확정", "원장 형식을 정한다", "형식 초안을 올림", "형식 확정 대기",
      "대기 중인 질문", "게이트", "ask2-x", "진행해도 됩니까", "미응답", "이미 답한 질문", "해결됨"])
      assert.ok(entry.includes(part), `the stack entry shows ${part}: ${entry}`);
    const focusCard = await text(page, "#focus-card");
    for (const part of ["lead", "x-1 상위 이슈", "리드 세션의 목표", "워커를 기다리는 중"]) assert.ok(focusCard.includes(part), `the focus card shows ${part}: ${focusCard}`);
    assert.equal(await text(page, "#stack-count"), "1");
    // the buttons are on the selected card only: the focus card until another is picked (A7)
    assert.ok(await page.$("#focus-card .eacts"));
    assert.equal(await page.$('.entry[data-entry="w1"] .eacts'), null);
    await page.click('.entry[data-entry="w1"] .stop');
    assert.ok(await page.$('.entry[data-entry="w1"] .eacts') && !(await page.$("#focus-card .eacts")), "a click on a card selects it");
    assert.equal(await sel(page), "s:w1", "and selects its session in the tree");

    // 7b. the latest-first list
    const recentIds = () => page.$$eval("#recent-list .entry", (els) => els.map((e) => e.dataset.recent));
    assert.deepEqual(await recentIds(), ["solo", "q1", "aged", "late", "broke", "r1"],
      "the API's order, without the focus and the stack, six of them");
    assert.equal(await text(page, '[data-more="recent"]'), "더 보기 (4개 더)");
    await page.click('[data-more="recent"]');
    assert.deepEqual((await recentIds()).slice(6), ["r2", "r3", "r4", "r5"]);
    await page.click('[data-more="recent"]');
    assert.equal((await recentIds()).length, 6);
    assert.equal(await text(page, '.entry[data-recent="r1"] .issue'), "x-1", "an issue title the task already says is left out of the head (A1)");
    // never-touched live sessions are one line under the list, unfolded newest first
    assert.equal(await text(page, '#fresh [data-more="fresh"]'), "▸ 닿은 적 없는 세션 2개");
    assert.equal(await text(page, "#fresh .fresh-names"), ": newb, pend", "the folded line names them (REVIEW NOTE 4)");
    // a card's head is one line: a long issue title is cut, not wrapped (REVIEW NOTE 4)
    const heads = await page.$$eval("#recent-list .ehead", (els) => els.map((e) => [e.getBoundingClientRect().height, e.scrollWidth > e.clientWidth + 1]));
    assert.ok(heads.every(([h]) => h < 26), `every card head is one line high (a second line would be over 30px): ${JSON.stringify(heads)}`);
    assert.equal(await page.$(".fresh-item"), null);
    await page.click('[data-more="fresh"]');
    assert.deepEqual(await page.$$eval(".fresh-item", (els) => els.map((e) => e.dataset.fresh)), ["newb", "pend"]);
    assert.ok((await text(page, '.fresh-item[data-fresh="newb"]')).includes("막 만든 세션"));
    await page.click('[data-more="fresh"]');
    const solo = await text(page, '.entry[data-recent="solo"]');
    assert.ok(solo.includes("혼자 도는 조사") && solo.includes("측정 중") && solo.includes("1시간 전"), `the summary is open without a click (R4): ${solo}`);
    const late = await text(page, '.entry[data-recent="late"]');
    assert.ok(late.includes("예산을 기다리는 세션") && late.includes("요약 보류 · 예산 초과"), late);
    const broke = await text(page, '.entry[data-recent="broke"]');
    assert.ok(broke.includes("요약이 실패한 세션") && broke.includes("요약 실패 · 제한 시간을 넘었습니다"), broke);
    assert.ok((await page.$eval('.entry[data-recent="broke"] .sumstate', (e) => e.title)).includes("LLM call timed out after 60s"));
    // R5: a session touched just now and one touched three days ago differ by the name's weight;
    // the orange left edge is for what waits on the person, unanswered or in the stack (A6)
    const edge = (q) => page.$eval(q, (e) => { const c = getComputedStyle(e.matches(".row") ? e.querySelector(".card") : e); const n = getComputedStyle(e.querySelector(".name")); return [c.borderLeftWidth, n.fontWeight, n.opacity]; });
    const hot = await edge('#focus-card .entry'), aged = await edge('.entry[data-recent="aged"]');
    assert.equal(await page.$eval('.entry[data-recent="aged"]', (e) => e.dataset.heat), "3");
    assert.ok(hot[1] !== aged[1] && hot[2] !== aged[2], `name weight and opacity differ: ${hot} / ${aged}`);
    assert.deepEqual([hot[0], aged[0]], ["1px", "1px"], "recency draws no left edge");
    assert.equal((await edge('.entry[data-entry="w1"]'))[0], "4px", "a stack entry waits");
    assert.equal((await edge('.row[data-id="s:w1"]'))[0], "4px", "an unanswered row waits");
    assert.equal((await edge('.row[data-id="s:solo"]'))[0], "1px");
    assert.equal(await page.$eval('.row[data-id="g:session:lead"]', (e) => e.dataset.heat), "0");
    assert.equal(await page.$eval('.row[data-id="s:pend"]', (e) => e.dataset.heat), "3");
    assert.equal(await page.$$eval('.row[data-id="s:w1"] .freq i.on', (els) => els.length), 3, "twelve touches in three days: three bars");
    const freqTip = await page.$eval('.row[data-id="s:w1"] .freq', (e) => e.title);
    assert.ok(freqTip.startsWith("최근 닿은 정도: ") && freqTip.includes("기준") && freqTip.includes("12회"), freqTip);
    await page.click('.entry[data-recent="solo"] [data-select]');
    assert.equal(await sel(page), "s:solo", "a card's name selects the session in the tree");

    // 8. o: the item panel
    await pick(page, "s:w1");
    assert.equal(await page.$eval("#panel", (e) => e.hidden), true);
    await page.keyboard.press("o");
    await page.waitForSelector(".seg.open .seg-sum");
    assert.deepEqual(posts("touch").map((r) => r.body), [{ session: "w1", kind: "panel" }]);
    const panel = await text(page, "#panel");
    for (const part of ["원장 형식을 정한다", "미응답 질문 2건", "구간 2개", "#2 둘째 구간 제목", "#1 첫 구간 제목", "둘째 구간의 요약 본문",
      "표 형식으로 정함", "확정 대기", "qa-1", "설계를 확인해 주세요", "ask2-x", "구간에 붙지 않은 사건 1건", "d-a", "answered — A안"])
      assert.ok(panel.includes(part), `the panel shows ${part}: ${panel}`);
    assert.ok(!panel.includes("형식은 표로 정리해 주세요"), "a folded segment's events stay folded");
    await page.click('[data-seg-toggle="11"]'); await settle(page);
    assert.ok((await text(page, '.seg[data-seg="11"]')).includes("형식은 표로 정리해 주세요"), "a segment opens to its event quotes");
    await page.waitForSelector('.entry[data-entry="lead"]');
    assert.equal(await page.$eval("#focus-card .entry", (e) => e.dataset.focus), "w1", "the focus is the one the touch answered with");
    assert.equal(await sel(page), "s:w1", "the reload keeps the selection");

    // 9. an event id opens the session window on its pane
    assert.equal(await frameState(page), null, "no dashboard frame before the first window");
    await page.click('.seg[data-seg="12"] .ev[data-event="qa-1"] .ev-link');
    await page.waitForFunction(() => { const b = document.querySelector("#win-backdrop"); return b && !b.classList.contains("win-off") && b.querySelector("iframe").contentWindow.location.hash === "#/s/w1"; });
    let fs1 = await frameState(page);
    assert.deepEqual(fs1.calls, [["qa", "w1", "qa-1"], ["layout", "w1", "qa"]]);
    assert.ok((await text(page, "#win-bar")).includes("QA 패널"));
    assert.deepEqual(posts("touch").map((r) => r.body).slice(1), [{ session: "w1", kind: "open" }]);
    await page.keyboard.press("Escape");
    fs1 = await frameState(page);
    assert.deepEqual([fs1.off, fs1.hash], [true, "#/"], "Escape closes the window and sends the frame home");
    assert.equal(await page.$eval("#panel", (e) => e.hidden), false, "the first Escape leaves the panel");
    await page.click('.seg[data-seg="11"] .ev[data-event="m-1"] .ev-link');
    await page.waitForFunction(() => !document.querySelector("#win-backdrop").classList.contains("win-off"));
    assert.deepEqual((await frameState(page)).calls.slice(2), [["thread", "w1", "th-a"], ["layout", "w1", "threads"]]);
    await page.click("#win-close");
    await page.keyboard.press("Escape");
    assert.equal(await page.$eval("#panel", (e) => e.hidden), true, "Escape closes the panel");

    // 10. Shift+O: the session window, no pane
    await pick(page, "g:session:lead");
    const before = (await frameState(page)).calls.length;
    await page.keyboard.press("Shift+O");
    await page.waitForFunction(() => document.querySelector("#win-frame").contentWindow.location.hash === "#/s/lead");
    assert.equal((await frameState(page)).calls.length, before, "Shift+O opens no pane");
    assert.deepEqual(posts("touch").map((r) => r.body).slice(-1), [{ session: "lead", kind: "open" }], "a bundle opens its anchor session");
    assert.equal(await page.$eval("#panel", (e) => e.hidden), true, "Shift+O does not open the panel");
    await page.keyboard.press("o");
    assert.equal(await page.$eval("#panel", (e) => e.hidden), true, "o is ignored while the window is open");
    await page.keyboard.press("Escape"); await settle(page);
    assert.equal((await frameState(page)).off, true);
    await page.keyboard.press("o"); await settle(page);
    assert.equal(await text(page, "#panel .ptitle"), "lead", "o on the row a session's bundle hosts opens that session (A3)");
    assert.deepEqual(posts("touch").map((r) => r.body).slice(-1), [{ session: "lead", kind: "panel" }]);
    await page.keyboard.press("Escape");

    // 11. moving a node
    await pick(page, "s:pend");
    await page.keyboard.press("m");
    assert.ok((await text(page, "#movebar")).includes("pend"));
    await page.keyboard.press("ArrowUp"); await page.keyboard.press("ArrowUp"); await page.keyboard.press("ArrowUp");
    assert.equal(await sel(page), "g:user:1");
    await page.keyboard.press("Enter"); await settle(page);
    assert.deepEqual(posts("tree/move").map((r) => r.body), [{ node: "s:pend", parent: "g:user:1" }]);
    assert.ok((await text(page, "#notice")).includes("s:pend → g:user:1"));
    assert.equal(await page.$eval("#movebar", (e) => e.hidden), true);
    await pick(page, "s:solo");
    await page.keyboard.press("m");
    await page.fill("#move-label", "새 주제"); await page.click("#move-new"); await settle(page);
    assert.deepEqual(posts("tree/move")[1].body, { node: "s:solo", new_group: "새 주제" });
    await pick(page, "g:session:lead"); await page.keyboard.press("m");
    assert.ok((await text(page, "#movebar")).includes("lead"), "the row a session's bundle hosts moves the session");
    assert.ok(await page.$('.row[data-id="g:session:lead"].moving'));
    await page.keyboard.press("Enter");
    assert.ok(await page.$eval("#movebar", (e) => !e.hidden), "Enter on its own row moves nothing");
    await page.keyboard.press("Escape");
    await pick(page, "s:u1"); await page.keyboard.press("m"); await page.keyboard.press("Escape");
    assert.equal(await page.$eval("#movebar", (e) => e.hidden), true, "Escape leaves move mode");
    assert.equal(posts("tree/move").length, 2);
    await page.click('.entry[data-entry="w1"] .ehead');
    await page.click('[data-remove="w1"]'); await settle(page);
    assert.deepEqual(posts("stack/remove").map((r) => r.body), [{ session: "w1" }]);
    assert.equal(await page.$('.entry[data-entry="w1"]'), null);

    // 11b. a touch re-sorts the tree; the selected row stays in view when
    // it was in view, and the scroll position stays when it was not
    fx.tall = true; fx.top = "";
    await open();
    const rowTop = (id) => page.evaluate((i) => {
      const el = document.querySelector(`.row[data-id="${i}"]`), box = document.querySelector("#page");
      const a = el.getBoundingClientRect(), b = box.getBoundingClientRect();
      return { top: a.top - b.top, bottom: a.bottom - b.top, height: b.height, scroll: box.scrollTop };
    }, id);
    await page.click('.row[data-id="s:t39"] .name');
    let at = await rowTop("s:t39");
    assert.ok(at.scroll > 0 && at.top >= 0 && at.bottom <= at.height + 1, `the last row is selected in view: ${JSON.stringify(at)}`);
    const far = at.scroll;
    await page.keyboard.press("o");
    await page.waitForFunction(() => document.querySelector(".row").dataset.id === "s:t39");
    await settle(page);
    at = await rowTop("s:t39");
    assert.ok(at.top >= -1 && at.bottom <= at.height + 1, `after o the selected row is still in view: ${JSON.stringify(at)}`);
    assert.ok(at.scroll < far, `it moved to the top of the tree and the page followed it: ${at.scroll} < ${far}`);
    // scrolled away from the selection: the redraw leaves the scroll alone
    await page.keyboard.press("Escape");
    await page.evaluate(() => { const t = document.querySelector("#page"); t.scrollTop = t.scrollHeight; });
    const away = (await rowTop("s:t39")).scroll;
    assert.ok(away > 0);
    await page.click("#reload"); await settle(page);
    assert.equal((await rowTop("s:t39")).scroll, away, "a redraw does not pull the view back to an off-screen selection");
    fx.tall = false; fx.top = "";

    // 11c. every branch open, every branch folded
    await open();
    const before0 = gets(/prune=0/).length;
    assert.equal(await page.$('.row[data-id="s:old1"]'), null);
    await page.click("#expand-all"); await settle(page);
    assert.ok(gets(/prune=0/).length > before0, "expanding everything reads the tree unpruned");
    assert.ok(await page.$('.row[data-id="s:old1"]'), "the pruned branch is open");
    await page.click("#collapse-all"); await settle(page);
    assert.deepEqual(await ids(page), ["g:session:lead", "s:solo", "s:q1", "g:topic:2", "g:user:1", "s:pend"], "only the roots are left");
    await page.focus("#tree"); await page.keyboard.press("e"); await settle(page);
    assert.ok(await page.$('.row[data-id="s:old1"]') && await page.$('.row[data-id="s:w1"]'), "e opens every branch");
    await page.keyboard.press("c"); await settle(page);
    assert.equal((await ids(page)).length, 6, "c folds every branch");
    
    // 11d. the first screen at 1400×900 (REVIEW NOTE 3): with three stack entries
    // and one more behind 「더 보기」, six latest-first cards and the fresh line,
    // the tree's first row is on the first screen
    fx.focus = "lead"; fx.stack = ["w1", "solo", "q1", "aged"];
    await open();
    assert.equal(await page.$$eval("#stack-list .entry", (els) => els.length), 3);
    assert.equal(await text(page, "#stack-count"), "4");
    assert.equal(await text(page, '[data-more="stack"]'), "더 보기 (1개 더)");
    assert.equal(await page.$$eval("#recent-list .entry", (els) => els.length), 6);
    assert.ok(await page.$('#fresh [data-more="fresh"]'));
    const firstRow = await page.evaluate(() => {
      const r = document.querySelector("#tree .row").getBoundingClientRect(), b = document.querySelector("#page").getBoundingClientRect();
      return { top: r.top, bottom: r.bottom, page: b.bottom, scroll: document.querySelector("#page").scrollTop };
    });
    assert.ok(firstRow.scroll === 0 && firstRow.bottom <= firstRow.page, `the first tree row is on the first screen: ${JSON.stringify(firstRow)}`);
    await page.click('[data-more="stack"]');
    assert.equal(await page.$$eval("#stack-list .entry", (els) => els.length), 4);

    // 11e. stale entries (claunch-5cijd.9 R2) are never among the first cards:
    // two fresh ones are shown and the two stale ones wait behind 「더 보기」
    fx.stale = ["solo", "q1"];
    await open();
    assert.deepEqual(await page.$$eval("#stack-list .entry", (els) => els.map((e) => e.dataset.entry)), ["w1", "aged"]);
    assert.equal(await text(page, '[data-more="stack"]'), "더 보기 (2개 더)");
    await page.click('[data-more="stack"]');
    assert.deepEqual(await page.$$eval("#stack-list .entry", (els) => els.map((e) => [e.dataset.entry, e.classList.contains("stale")])),
      [["w1", false], ["aged", false], ["solo", true], ["q1", true]]);
    assert.ok((await page.$eval('[data-entry="solo"]', (e) => e.title)).includes("2시간 넘게 멈춘"));
    // only stale entries: no card first, a line that says where they are
    fx.stack = ["solo", "q1"];
    await open();
    assert.equal(await page.$$eval("#stack-list .entry", (els) => els.length), 0);
    assert.equal(await text(page, "#stack-list .note"), "대기 중인 것이 없고 2시간 넘게 멈춘 항목 2개는 「더 보기」에 있습니다.");
    assert.equal(await text(page, '[data-more="stack"]'), "더 보기 (2개 더)");
    assert.equal(await text(page, "#stack-count"), "2");
    fx.stack = ["w1"]; fx.stale = [];

    // 12. off, no summaries, nothing to show
    fx.enabled = false; fx.bare = true;
    await open();
    const notice = await text(page, "#notice");
    assert.ok(notice.includes("요약 생성이 꺼져 있습니다") && notice.includes("stack과 최근순 목록은 동작") && notice.includes("맨 위의 설정 영역"), notice);
    assert.equal((await ids(page)).length, 9, "the tree still draws");
    assert.ok(!(await text(page, "#page")).includes("배치 대기"), "off: no pending placement is shown (R7)");
    assert.ok(!(await text(page, "#page")).includes("요약 대기 중"), "off: nothing waits for a summary");
    assert.equal(await page.$('[data-bundle="g:user:1"]'), null, "off: no summary request is offered");
    assert.ok(await page.$('.entry[data-entry]') && await page.$("#focus-card .entry"), "off: the focus and the stack are drawn");
    assert.ok((await text(page, '.row[data-id="s:pend"]')).includes("대기 세션의 태스크"));
    // no summary, task or issue: the briefing's one-line, marked as such (claunch-5cijd.9 R4)
    assert.equal(await text(page, '.row[data-id="s:solo"] .briefing'), "브리핑혼자 도는 조사의 브리핑 한 줄");
    assert.equal(await text(page, '[data-recent="solo"] .briefing'), "브리핑혼자 도는 조사의 브리핑 한 줄");
    assert.ok(!(await text(page, '.row[data-id="s:pend"]')).includes("브리핑"), "a task comes before the briefing");
    fx.empty = true;
    await page.click("#reload"); await settle(page);
    assert.ok((await text(page, "#tree")).includes("표시할 세션이 없습니다"));
    assert.ok((await text(page, "#tree")).includes("종료된 가지 4개"));

    assert.deepEqual(missing.filter((u) => !/favicon/.test(u)), [], "no fixture path is missing");
    assert.deepEqual(errors, []);
    console.log("ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
