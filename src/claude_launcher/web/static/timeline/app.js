/* Decision timeline (claunch-al7b9).

   X = time (left -> right). Y = topic lanes. The default 묶음 is 세션 위상 ·
   카테고리: a lane is a session, ordered inside its band by the spawn tree
   (a child under the session that spawned it), and the band is the session's
   category node (미분류 when nothing is filed). The 이슈 · project · mesh and
   이슈 · 카테고리 options keep the beads issue tree as lanes instead (D2).
   On top, one serialized main timeline of the user's decisions (D1):

   - a decision sits at x = its occurrence time;
   - a decision closer than DELTA px to the previous one is pushed right to
     prev + DELTA (linear probing), so the order never changes; the projection
     line from its lane diamond leans by the offset, which shows it was moved;
   - state is a glyph: ◇ open, ● closed by the user, ○ closed by someone else;
   - a run of more than BUNDLE_MAX decisions packed together is drawn as one
     bundle with its count, expandable;
   - the cursor is the leftmost open decision: the panel shows it, and acting
     on it moves the cursor to the next.

   Everything the page fetches is a relative URL (works under /t/<name>/). */
"use strict";

const DELTA = 14;          // min px between two main-line glyphs
const BUNDLE_MAX = 10;     // more than this packed -> bundle
const GUTTER = 330;        // lane label column (px)
const BACKLOG_W = 84;      // 「표시 기간 이전부터 대기」 block, drawn inside the gutter
const AXIS_H = 26;
const MAIN_H = 96;
const LANE_H = 26;
const BAND_H = 24;
// Decisions taken in the session's own panes (plan, wrapup): the card's
// button opens that pane in the session window. Approval requests (kill,
// spawn, restart) are answered here since th-4c735a 2026-11-10, adopt since
// claunch-v5cav.2.1 (no deadline: the daemon's adopt gate has no timer).
const DISPLAY_ONLY = new Set(["plan", "wrapup"]);
// The answers an approval request offers, as the dashboard's notice cards
// do (app.js killGate/spawnGateButtons/restart/adopt card): [value, label, note, green]
function approvalOpts(d) {
  const p = d.payload || {};
  if (d.source === "kill") return [
    ["approve", "Approve — 세션 종료", `${d.session}을 지금 끝냅니다(보드 이슈를 쥐고 있으면 정리 요청 뒤). 되돌릴 수 없습니다`, true],
    ["reject", "Reject", "아무것도 끝내지 않고, 요청한 세션에 거절을 알립니다", false]];
  if (d.source === "adopt") return [
    ["approve", "Approve — 입양", `${d.session}을 ${p.requester || "요청한 세션"}의 자식으로 옮깁니다. 이전 부모와 입양된 세션에 알립니다`, true],
    ["reject", "Reject", "아무것도 옮기지 않고, 요청한 세션에 거절을 알립니다", false]];
  if (d.source === "spawn") return [
    ...(p.kind === "resume"
      ? [["approve", "Resume", "세션을 자기 대화로 지금 다시 띄웁니다", true],
         ["spawn", "New session", "종료된 채 두고 대체 명세로 새 세션을 만듭니다", false]]
      : [["approve", "Approve — 생성", p.scope === "child" ? `${d.session}의 자식 세션을 요청대로 지금 만듭니다` : "최상위 세션을 요청대로 지금 만듭니다", true]]),
    ["reject", "Reject", "아무것도 만들지 않습니다", false],
    ["extend", "+5분", "결정이 아닙니다: 마감을 5분 늦추고 요청은 열린 채 남습니다", false]];
  if (d.source === "restart") return [
    ["approve", "Approve — 데몬 재기동", "데몬과 모든 터미널이 재기동됩니다. 이 페이지도 잠시 끊깁니다", true],
    ["reject", "Reject", "재기동하지 않습니다. 요청한 세션은 계속 진행합니다", false],
    ["extend", "+5분", "결정이 아닙니다: 마감을 늦춥니다", false]];
  return [];
}
const SOURCE_LABEL = {
  gate: "cflow 게이트", qa: "QA 질문", ask: "thread 질문", kill: "kill 승인 요청",
  adopt: "adopt 승인 요청", spawn: "spawn 승인 요청", restart: "데몬 재기동 승인", plan: "plan 결정", wrapup: "wrapup 검토",
  transcript: "에이전트 보고", thread: "thread 메시지", session: "세션", nudge: "응답 재촉",
  // The two lane-mark kinds also reach the session detail feed
  // (`/api/timeline/session/<name>` reads every kind of that session), so
  // they are labelled there instead of showing the raw source key.
  landing: "착지 큐", window: "테스트 창",
};
const STATE_LABEL = { open: "대기", user: "사용자가 처리", other: "다른 경로로 닫힘" };

/* ---------- landing queue + test window (claunch-mlarx) ----------
   Two lane marks the person asked for on 2026-11-12:
   · a leader's landing-queue transition (요청 → 대기 → 큐 → 완료/거절), one
     glyph per transition on the leader's lane, coloured by status;
   · every session's wait for, and hold of, the machine's test window, drawn
     as a band across that session's lane (wait = hatched, hold = solid).
   Both are lane-only marks: nobody answers them, so they never touch the
   main decision line. Each can be switched off from the header toggles. */
const LANDING_LABEL = {
  requested: "요청", waiting: "대기", deferred: "보류", landed: "완료", rejected: "거절",
  removed: "철회",
};
const LANDING_COLOR = {
  requested: "var(--land-req, #1971c2)", waiting: "var(--land-wait, #d9480f)",
  deferred: "var(--land-defer, #8a93a3)", landed: "var(--land-done, #2b8a3e)",
  rejected: "var(--land-rej, #c92a2a)", removed: "var(--land-defer, #8a93a3)",
};
function landingMark(e, x, y) {
  const st = (e.payload || {}).status || "requested";
  const fill = LANDING_COLOR[st] || "var(--other)";
  const title = `착지 ${LANDING_LABEL[st] || st}: ${(e.payload || {}).issue || ""}`
    + `${(e.payload || {}).branch ? `\n브랜치 ${(e.payload || {}).branch}` : ""}`
    + `${(e.payload || {}).pr_number ? `\nPR #${(e.payload || {}).pr_number}` : ""}`
    + `${(e.payload || {}).note ? `\n${(e.payload || {}).note}` : ""}`
    + `\n${fmtTime(Date.parse(e.t), true)}`;
  // a small square whose border carries the status colour: legible at lane
  // height, and distinct from the round decision glyphs
  return `<rect class="landing-mark hit" data-land="${esc(e.key)}" x="${x - 4}" y="${y - 4}" width="8" height="8" rx="1.5" style="stroke:${fill};fill:${st === "landed" ? fill : "var(--surface)"}" opacity="${st === "landed" || st === "rejected" ? .55 : 1}"><title>${esc(title)}</title></rect>`;
}
// How long a span lasted, in ms. The band's pixel width is a drawing
// length, not a duration -- 5 minutes at a 24-hour zoom is 4px, and the
// tooltip read it as "0분" (claunch-mlarx review). Kept as its own
// function so a test can pin the value rather than the markup.
function spanMs(s, nowMs) {
  const t = Date.parse(s.t);
  const end = s.state === "open" || !s.t_close ? nowMs : Date.parse(s.t_close);
  return end - t;
}
// How a grant-less wait that did NOT run into the ceiling is named on the
// page (claunch-d4klf.1). The ledger carries the raw `end` in payload.end;
// this is only what the reader is shown, and an unmapped reason falls back
// to itself. Only `timeout` is a give-up: the red dashes and the word 「포기」
// belong to that one reasoning alone, so a reaped or cancelled wait is drawn
// with its own word instead of silently looking like an ordinary wait.
//
// This table duplicates the four words in collect.py's GRANTLESS_END_LABEL.
// It has to: a span's payload carries only the raw `end`, so the page must
// know the label. But a reason added to one side and not the other shows up
// as the raw English value here (`|| end`) -- the same two-copies-drift
// accident this repo hit with the workflow canon and the project layer.
const GRANTLESS_END_LABEL = {
  reaped: "회수됨",
  disconnected: "연결 끊김",
  cancelled: "취소됨",
  unreported: "사유 미기록",
};
/** What a wait ended by, for the bands/cards that draw it. "" for none.
 *
 * A reason is drawn only for a row that has one, and `payload.grantless`
 * is what says so (claunch-d4klf.1 review). Two other kinds of span carry
 * `payload.end` and must NOT be drawn with it:
 *
 * - a `hold`, whose `end` is why the hold ended. About 97% of them end in
 *   `released`, a value this table does not know, so it would fall through
 *   to the raw English past `|| end`. Measured on
 *   `~/.claude-launcher/daemon/window-history.jsonl` (the ledger keeps
 *   10,000 rows, so a window has to be named): 7-day window ending
 *   2026-12-02T18:38Z, 9,417 hold rows, 9,091 `released` = 96.5%.
 * - a grant-ACQUIRED wait, whose `end` is also the hold's end for the same
 *   grant. These are nearly all of the rows the page reads: the collector
 *   asks for `WINDOW_HISTORY_LIMIT` (400) of them, and grant-acquired waits
 *   outnumber grant-less ones by roughly two orders of magnitude there. The
 *   first version of this fix guarded only `hold`, so the hover printed
 *   `· released` on nearly every wait band -- far more rows than the
 *   grant-less population this issue set out to fix.
 *
 *   No count is pinned here on purpose. The ledger moves, so a number
 *   written down today stops reproducing within the hour -- this comment
 *   has already been corrected twice for exactly that. To measure it:
 *   take the newest 400 rows of `window-history.jsonl` and compare
 *   `acquired_at` set against unset. The ratio is what matters, not the
 *   pair.
 *
 * The guard lives HERE rather than at each caller. Three call sites each
 * remembering the same condition is what let the hold leak through the
 * hover first, and then the granted-wait leak through all three.
 *
 * `timeout` is the other "": the band's red dashes and the hover's 「포기」
 * draw it, and a second copy of that word in a facts row would be noise. */
function endLabel(p) {
  const payload = p || {};
  if (payload.phase === "hold") return "";
  if (!payload.grantless) return "";
  const end = payload.end;
  if (!end || end === "timeout") return "";
  return GRANTLESS_END_LABEL[end] || end;
}
function spanBand(s, x0, x1, y) {
  const p = s.payload || {};
  const cls = p.phase === "hold" ? "span-hold" : "span-wait";
  const open = s.state === "open";
  const why = endLabel(p);
  const title = `${p.cls || ""} 창 ${p.phase === "hold" ? "점유" : (p.queued ? "대기열" : "대기")}`
    + ` · ${fmtDur(spanMs(s, Date.now()))}${open ? " (진행 중)" : ""}${why ? ` · ${why}` : ""}`
    + `\n${(s.body || "").slice(0, 160)}\n${fmtTime(Date.parse(s.t), true)} ~ ${open ? "지금" : fmtTime(Date.parse(s.t_close), true)}`;
  const cls2 = `${cls}${open ? " span-open" : ""}${p.gave_up ? " span-gave-up" : ""}`;
  return `<rect class="${cls2} hit" data-span="${esc(s.key)}" x="${x0}" y="${y - 3}" width="${Math.max(2, x1 - x0)}" height="6" rx="2"><title>${esc(title)}</title></rect>`;
}

// One gutter row: the hit area, the id, the leader badge, the title.
//
// Kept as a function of (lane, y) alone so it can run with no DOM, no layout
// and no fetch -- tests/timeline_lanerow.test.mjs lifts it out of this file
// and asserts what it emits. It used to be inlined in render(), and when a
// duplicate leader badge was deleted there the `tx` the title reads went with
// it: render() threw on the first row and the canvas drew no lanes at all,
// while every test stayed green because nothing executed this code
// (claunch-mlarx review, s6535-rev).
function laneRowHtml(l, y, sel, isLeader) {
  const G = [];
  const ix = 10 + l.depth * 14;
  const id = l.kind === "issue" ? l.ref : l.kind === "session" ? l.ref : "";
  // Where the title starts: past the id, and past the leader badge when this
  // lane has one. The title line below reads it unconditionally, so removing
  // this declaration takes the whole canvas down rather than one label.
  const tx = ix + Math.min(150, 7 * Math.min(22, id.length) + 8);
  G.push(`<g class="lane-row${sel} hit" data-lane="${esc(l.id)}"><rect class="lane-hit" x="0" y="${y}" width="${GUTTER}" height="${LANE_H}"/>`);
  if (l.depth > 0) G.push(`<path class="lane-tree" d="M${ix - 8} ${y - 4}V${y + LANE_H / 2}H${ix - 2}"/>`);
  G.push(`<text class="lane-id" x="${ix}" y="${y + 17}">${esc(trunc(id, 22))}</text>`);
  // A leader lane says so in its label: the landing queue the header toggle
  // draws lives on this lane, and the person must find it
  // (claunch-mlarx, leader-role is what the ask named first). Exactly one
  // badge per lane -- it used to be pushed twice at the same x.
  if (isLeader) G.push(`<text class="lane-leader" x="${tx}" y="${y + 17}">leader</text>`);
  G.push(`<text class="lane-text" x="${tx + (isLeader ? 40 : 0)}" y="${y + 17}">${esc(fitPx((l.members && l.members.length ? `+${l.members.length} ` : "") + l.title, GUTTER - tx - (isLeader ? 40 : 0) - (l.open ? 42 : 10)))}<title>${esc(l.title)}${l.members && l.members.length ? `\n함께 묶인 이슈 ${l.members.length}개: ${esc(l.members.map((m) => m.id).join(", "))}` : ""}${l.status ? ` (${esc(l.status)})` : ""}\n세션: ${esc(l.sessions.join(", "))}</title></text>`);
  if (l.open) G.push(`<text class="band-sub" x="${GUTTER - 8}" y="${y + 17}" text-anchor="end" style="fill:var(--open);font-weight:700">◇${l.open}</text>`);
  G.push(`</g>`);
  return G.join("");
}

const $ = (s) => document.querySelector(s);
const svg = $("#canvas");
const tip = $("#tip");
/* The cursor is reopened where the reader left it (user, th-b8af04
   2026-11-12: "항상 마지막 커서 위치를 local-storage 에 저장해줘"). The key of
   the selected decision (or the lane when no decision was picked), saved on
   every move; a key no longer in the view falls through to entry focus. */
const CURSOR_KEY = "claunch.timeline.cursor";
function saveCursor() {
  try {
    localStorage.setItem(CURSOR_KEY, JSON.stringify(
      { key: st.selected, backlog: st.selBacklog, lane: st.selectedLane, idx: st.cursorIdx, at: Date.now() }));
  } catch { /* storage blocked or full: the page still works, it just forgets */ }
}
function restoreCursor() {
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(CURSOR_KEY) || "null"); } catch { saved = null; }
  if (!saved || typeof saved !== "object") return false;
  if (saved.backlog) {
    // the walk was left on the 「표시 기간 이전부터 대기」 block (th-e526d4)
    if (!walkList(false).backlog) return false;
    st.selBacklog = true; st.selected = null; st.selectedLane = null;
    st.walkAnchorLane = null;
    renderPanel(); render();
    return true;
  }
  if (saved.key) {
    const d = (st.layout.decisions || []).find((x) => x.key === saved.key)
      || (st.view.events || []).find((x) => x.key === saved.key);
    if (d) {
      const oi = st.layout.open.findIndex((x) => x.key === saved.key);
      if (oi >= 0) st.cursorIdx = oi;
      st.selected = saved.key;
      st.selectedLane = d.lane;
      st.walkAnchorLane = null;   // a restored cursor starts a fresh walk
      renderPanel(); render();
      revealLane(d.lane);
      return true;
    }
  }
  if (saved.lane && laneLabel(saved.lane)) {
    st.selected = null; st.selectedLane = saved.lane;
    st.walkAnchorLane = null;
    renderPanel(); render();
    revealLane(saved.lane);
    return true;
  }
  return false;
}
/* Bring a lane into sight by scrolling the lane area only: reopening the page
   must not undo the fresh time window with a glide to an old decision. */
function revealLane(lane) {
  const ly = st.layout.laneY[lane];
  if (ly === undefined || ly === null) return;
  const viewH = st.height - AXIS_H - MAIN_H;
  st.scrollY = Math.max(0, Math.min(ly - viewH * 0.4, Math.max(0, st.layout.total - viewH + 40)));
  render();
}
/* Where keyboard focus belongs after an interaction (user, th-b8af04
   2026-11-12): a click on a control left it on a <select>/<button> or in the
   panel, and the arrow and o keys stopped reaching the page. The session
   window (st.win) is the exception -- it is a dialog over the page. */
function focusTimeline(force = false) {
  if (!force && st.win) return;
  const a = document.activeElement;
  if (!force && a && a.closest && a.closest("textarea,#thread-text,#input-text,#reason")) return;
  try { svg.focus({ preventScroll: true }); } catch { /* older engine */ }
}
const st = {
  view: null, hours: 24, t0: 0, t1: 0, scrollY: 0, width: 0, height: 0,
  selected: null, selectedLane: null, selBacklog: false, expanded: new Set(), cursorIdx: 0,
  ov: { project: true, mesh: false, reports: true, window: true, landing: true }, version: -1, staticHash: null,
  focus: true, active: 24, group: "session", cap: 40, showFolded: false,
  hidden: false,   // the selection is not in the view the current filter returns
  layout: null, drag: null,
  walkAnchorLane: null,  // the lane the walk in progress measures from (pinned at its first move)
};

/* ---------- the walk (user, th-e526d4 2026-11-15) ----------
   「표시 기간」 is a filter, not only a way to look further back: the arrow
   keys do not leave it. The walk's stops are the decisions that started
   inside the range, plus one stop for everything that started before it —
   the 「표시 기간 이전부터 대기」 block the main line already draws. The
   block's card lists those decisions one by one, so nothing that waits is
   out of reach; the walk just does not stitch them to the range's items as
   if the gap were not there. Both ends of the walk hold still instead of
   wrapping around: an edge you can feel is an edge you can trust. */
function inRange(d) { return Date.parse(d.t) >= Date.parse(st.view.from); }
/* openOnly is the waiting walk (Shift+←/→, the ◀ ▶ buttons, the entry
   focus): open decisions that were not ignored. The full walk (←/→) keeps
   answered ones and ignored ones (user, m-25571392). */
function walkList(openOnly = false) {
  const ok = (d) => !openOnly || (d.state === "open" && !d.ignored);
  const decs = (st.layout ? st.layout.decisions : (st.view ? st.view.decisions : [])).filter(ok);
  return { backlog: decs.filter((d) => !inRange(d)), inside: decs.filter(inRange) };
}
function walkStops(openOnly = false) {
  const { backlog, inside } = walkList(openOnly);
  const lanes = walkLanes();
  const dist = walkDistances();
  const keyed = inside.map((d) => ({ s: { k: "dec", d }, key: walkKey(d, dist, lanes.row) }));
  keyed.sort((a, b) => cmpWalk(a.key, b.key));
  return (backlog.length ? [{ k: "backlog" }] : []).concat(keyed.map((x) => x.s));
}

/* ---------- the tier walk's rules (user, th-352803 2026-11-16) ----------
   The order inside the range is the distance from one anchor lane: one
   distance value is one group, groups run nearest first, and inside a group
   the display row then time decide. The user picked each of these while
   designing it and said they will change them while testing, so they live in
   one object: a changed decision is one value and its test. */
const WALK = {
  metric: "session+cat",   // "session" | "session+cat" -- what the distance is made of
  catStep: 1,              // one category-path step counts as one spawn step
  group: "ring",           // "ring" (one group per distance) | "time" (before claunch-rtkda)
  inner: ["row", "time"],  // inside a group: display row, then time
};
const WALK_FAR = 1000;     // the distance of a lane no spawn path reaches

/* The lane table the walk reads. `spawn_parent` (the spawn parent whatever
   band it sits in) and `category_path` come from projection._session_bands; a
   daemon that does not send them yet leaves `ready` false and the walk keeps
   the time order it had before (user picked a new order 2026-11-16). */
function walkLanes() {
  const v = st.view || {};
  const cached = walkLanes.cache;
  if (cached && cached.version === v.version && cached.layout === st.layout) return cached;
  const spawn = {}, path = {}, row = {}, ids = new Set();
  let ready = false;
  for (const b of v.bands || []) for (const l of b.lanes || []) {
    ids.add(l.id);
    spawn[l.id] = l.spawn_parent || null;
    path[l.id] = Array.isArray(l.category_path) ? l.category_path : null;
    if ("spawn_parent" in l) ready = true;
  }
  let r = 0;
  for (const line of (st.layout && st.layout.rows) || []) {
    if (line.type === "lane") row[line.lane.id] = r++;
  }
  walkLanes.cache = { version: v.version, layout: st.layout, spawn, path, row, ids, ready,
                      seq: (walkLanes.seq = (walkLanes.seq || 0) + 1) };
  return walkLanes.cache;
}

/* Where the distance is measured from: the lane this walk pinned when it
   moved, else the selected item's lane, else the lane the reader picked, else
   the entry focus. The pin is what makes the walk a walk: measuring again
   after every move changes what "next" means, so the cursor ping-pongs between
   two lanes and never reaches the far ones (reviewer, 2026-11-16 — the anchor
   used to be re-read from `st.selected`, which the move itself had just
   changed). A selection made outside the arrows clears the pin, so the next
   walk is measured from there. */
function walkAnchor() {
  const pinned = st.walkAnchorLane;
  if (pinned && walkLanes().ids.has(pinned)) return pinned;
  const d = (st.layout ? st.layout.decisions : []).find((x) => x.key === st.selected);
  if (d) return d.lane;
  if (st.selectedLane) return st.selectedLane;
  const first = (st.layout && st.layout.open) || [];
  return first.length ? first[0].lane : null;
}

/* Steps outside the common prefix of two category paths. */
function catGap(a, b) {
  if (WALK.metric === "session") return 0;
  let n = 0;
  while (n < a.length && n < b.length && a[n] === b[n]) n += 1;
  return (a.length - n) + (b.length - n);
}

/* Distance from the anchor lane to every lane: the shortest spawn path
   (siblings and grandparents included) plus WALK.catStep per category step.
   null when the page cannot know it, which keeps the time order. */
function walkDistances() {
  const lanes = walkLanes();
  const anchor = walkAnchor();
  if (WALK.group !== "ring" || !lanes.ready || !anchor || !lanes.ids.has(anchor)) return null;
  const key = `${lanes.seq}|${anchor}|${WALK.metric}|${WALK.catStep}`;
  const cached = walkDistances.cache;
  if (cached && cached.key === key) return cached.dist;
  const adj = {};
  const link = (a, b) => {
    if (!a || !b || a === b || !lanes.ids.has(a) || !lanes.ids.has(b)) return;
    (adj[a] = adj[a] || []).push(b);
    (adj[b] = adj[b] || []).push(a);
  };
  for (const id of lanes.ids) link(lanes.spawn[id], id);
  const hops = { [anchor]: 0 };
  const queue = [anchor];
  for (let i = 0; i < queue.length; i += 1) {
    for (const nx of adj[queue[i]] || []) {
      if (nx in hops) continue;
      hops[nx] = hops[queue[i]] + 1;
      queue.push(nx);
    }
  }
  const ap = lanes.path[anchor] || [];
  const dist = {};
  for (const id of lanes.ids) {
    const hop = id in hops ? hops[id] : WALK_FAR;
    dist[id] = hop + WALK.catStep * catGap(ap, lanes.path[id] || []);
  }
  walkDistances.cache = { key, dist };
  return dist;
}

/* Where a decision sits in the walk: [group, row, time, key]. Without a
   distance the first two are 0, which leaves the plain time order. */
function walkKey(d, dist, row) {
  if (!dist) return [0, 0, Date.parse(d.t), d.key];
  const g = d.lane in dist ? dist[d.lane] : WALK_FAR;
  const r = row[d.lane] === undefined ? Number.MAX_SAFE_INTEGER : row[d.lane];
  return WALK.inner[0] === "time" ? [g, 0, Date.parse(d.t), d.key] : [g, r, Date.parse(d.t), d.key];
}
function cmpWalk(a, b) {
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] < b[i]) return -1;
    if (a[i] > b[i]) return 1;
  }
  return 0;
}
function selSig() {
  const sel = st.selBacklog ? "backlog" : (st.selected || (st.selectedLane ? `lane:${st.selectedLane}` : ""));
  const f = st.view ? `${st.view.hours}/${st.focus ? 1 : 0}/${st.active}/${st.group}` : "";
  return `${sel}|${f}|${st.hidden ? "hidden" : ""}`;
}
function panelKey() { return `${selSig()}|${st.view ? st.view.version : ""}`; }

// focusable: the keyboard shortcuts are on window, but a click that leaves
// the caret in no control still reads as "the page has focus" (see
// focusTimeline)
svg.setAttribute("tabindex", "0");

/* ---------- data ---------- */
// The page is /timeline/ on the daemon; its API is the dashboard's /api/ gate
// (login cookie), relative so the same page works under a relay prefix.
const API = "../api/timeline/";
/* A daemon restart forgets every login cookie (api.py keeps them in memory),
   so the page's next read is 401 while the dashboard around it still holds
   its token. The dashboard's own answer is used here: the token it stored
   for its path (app.js TOKEN_KEY, shared storage on one origin) mints a new
   cookie, and the read is sent again. Without it the 401 sent this frame to
   "../" and the whole dashboard was drawn inside the Timeline page
   (th-4c735a 2026-11-10). With no stored token the login page is the
   top window's, never this frame's. */
const DASH_PATH = new URL("../", location.href).pathname;
let relogging = null;
function relogin() {
  if (!relogging) {
    relogging = (async () => {
      let token = null;
      try { token = localStorage.getItem(`claunch_token:${DASH_PATH}`); } catch { token = null; }
      if (!token) return false;
      const r = await fetch("../api/auth/session", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token }),
      }).catch(() => null);
      return !!(r && r.ok);
    })().finally(() => { setTimeout(() => { relogging = null; }, 0); });
  }
  return relogging;
}
function toLogin() {
  let top = window;
  try { if (window.top.location.origin === location.origin) top = window.top; } catch { top = window; }
  top.location.href = new URL("../", location.href).href;
}
async function getJSON(url, opts) {
  let r = await fetch(url, opts);
  if (r.status === 401 && await relogin()) r = await fetch(url, opts);
  if (r.status === 401) { toLogin(); throw new Error("login"); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok && !("ok" in d)) throw new Error(d.error || r.status);
  return d;
}

async function load(fit, why = "refresh") {
  const v = await getJSON(`${API}view?hours=${st.hours}&focus=${st.focus ? 1 : 0}&active=${st.active}&group=${st.group}`);
  st.view = v;
  st.version = v.version;
  if (st.staticHash && st.staticHash !== v.static) { location.reload(); return; }
  st.staticHash = v.static;
  const nowMs = Date.parse(v.now);
  const entry = fit || !st.t1;
  if (entry) fitWindow();
  else if (st.nowMs && st.t1 >= st.nowMs) {
    // "now" was in view: move with it by the time that passed, keeping the
    // user's pan and zoom. Snapping the right edge back to now+4% undid any
    // drag that left now in view (th-4c735a 2026-11-10 14:40).
    const d = nowMs - st.nowMs;
    st.t0 += d; st.t1 += d;
  }
  st.nowMs = nowMs;
  computeLayout();
  renderStatus();
  render();
  // the entry focus moves the lanes; a refresh after entry never does
  if (entry && !st.selected && !st.selectedLane && !st.selBacklog) {
    if (!restoreCursor()) focusOnEntry();
    return;
  }
  // A filter the reader changed re-places the selection in the new view; a
  // poll (3s) and the refresh after an answer only check that the selection
  // still exists — the page must not move under a reader who did not move it.
  if (why === "filter") reanchor();
  else { st.hidden = false; verifySelection(); }
  if (st.panelFor !== panelKey()) renderPanel();
}

/* Does anything the selection names still exist in the view just loaded?
   Decisions, reports, landing transitions, test-window spans and lanes are
   looked at, because each is something the reader can select (th-e526d4). */
function selectionInView() {
  if (st.selBacklog) return walkList(false).backlog.length > 0;
  if (st.selected) {
    const k = st.selected;
    return (st.view.decisions || []).some((d) => d.key === k)
      || (st.view.events || []).some((e) => e.key === k)
      || (st.view.landings || []).some((e) => e.key === k)
      || (st.view.spans || []).some((e) => e.key === k);
  }
  return !st.selectedLane || !!laneLabel(st.selectedLane);
}

/* The selection stayed; the waiting-list cursor follows it (a decision that
   closed leaves no index) and a lane the 묶음 rewrote is re-read. */
function verifySelection() {
  if (st.selected) {
    const d = (st.view.decisions || []).find((x) => x.key === st.selected);
    if (d && d.lane !== st.selectedLane && d.lane) { st.selectedLane = d.lane; revealLane(d.lane); }
    const oi = st.layout.open.findIndex((x) => x.key === st.selected);
    if (oi >= 0) st.cursorIdx = oi;
  }
}

/* A filter change re-places the selection in the view that filter returns
   (user, th-e526d4 2026-11-15: 「설정에 따라 캔버스 화면의 위치가 다시
   그려져도 포커스가 제대로 이동하지 않는 문제」). Still there → follow it;
   a 묶음 change moves it to another lane, and the lane highlight moves too.
   Gone → move to the first waiting item inside the new range, or to the
   「표시 기간 이전부터 대기」 block, or to nothing. Text the reader is
   writing is never thrown away: the move waits and the card says the item
   fell outside the filter. The move is the filter's, not the reader's, so it
   is not written as the saved cursor. */
function reanchor() {
  if (st.selected) {
    const d = (st.view.decisions || []).find((x) => x.key === st.selected);
    if (d && d.lane !== st.selectedLane && d.lane) { st.selectedLane = d.lane; revealLane(d.lane); }
  }
  if (selectionInView()) { st.hidden = false; verifySelection(); renderPanel(); render(); return; }
  const typing = [...document.querySelectorAll("#detail textarea")].some((t) => t.value.trim());
  if (typing) { st.hidden = true; renderPanel(); render(); return; }
  refocusInRange();
}
function refocusInRange() {
  const { backlog, inside } = walkList(true);
  if (inside.length) selectStop({ k: "dec", d: inside[0] }, false);
  else if (backlog.length) selectStop({ k: "backlog" }, false);
  else selectStop(null, false);
}

/* On entry the view is the selected range up to now (fitWindow), and the
   focus is the first waiting decision inside that range -- the point the
   eye lands on is the one the panel shows (th-4c735a 2026-11-10). Only when
   none waits inside it does the focus go to the newest one before it (the
   "구간 이전부터 대기" block). The view is not moved in time; the lanes
   scroll so the focused lane is in sight. */
function focusOnEntry() {
  const from = Date.parse(st.view.from);
  const open = st.layout.open;
  const i = open.findIndex((d) => Date.parse(d.t) >= from && !d.ignored);
  if (i < 0) {
    // nothing waits inside the range: the 「표시 기간 이전부터 대기」 block is
    // the one stop left, and it is what the eye should land on (th-e526d4)
    if (open.some((d) => !d.ignored)) { st.walkAnchorLane = null; st.selBacklog = true; st.selected = null; st.selectedLane = null; renderPanel(); render(); saveCursor(); return; }
    st.cursorIdx = Math.max(0, open.length - 1);
    selectCursor();
    return;
  }
  st.selBacklog = false;
  st.cursorIdx = i;
  selectCursor();
  const d = open[st.cursorIdx];
  const ly = d && st.layout.laneY[d.lane];
  if (ly !== undefined && ly !== null) {
    const viewH = st.height - AXIS_H - MAIN_H;
    st.scrollY = Math.max(0, Math.min(ly - viewH * 0.4, Math.max(0, st.layout.total - viewH + 40)));
    render();
  }
}

function fitWindow() {
  const nowMs = Date.parse(st.view.now);
  const from = Date.parse(st.view.from);
  const w = nowMs - from;
  st.t0 = from - w * 0.01;
  st.t1 = nowMs + w * 0.04;
}

async function poll() {
  try {
    const v = await getJSON(API + "version");
    if (st.staticHash && v.static !== st.staticHash) { location.reload(); return; }
    if (v.version !== st.version) await load(false);
  } catch (e) { /* status shows staleness */ }
  setTimeout(poll, 3000);
}

/* ---------- layout ---------- */
/* Which open decisions the main line shows: sorted by tier (0 urgent/expiring,
   1 blocking, 2 deferrable) then age, the first `cap` are shown; the rest are
   folded into one counted block. Shown ones keep D1's occurrence order. */
function computeLayout() {
  const v = st.view;
  const openAll = v.decisions.filter((d) => d.state === "open");
  const ranked = [...openAll].sort((a, b) => (a.tier - b.tier) || (a.t < b.t ? -1 : a.t > b.t ? 1 : 0));
  const cap = st.showFolded ? Infinity : st.cap;
  const folded = new Set(ranked.slice(cap).map((d) => d.key));
  const decisions = v.decisions.filter((d) => !folded.has(d.key));
  const open = decisions.filter((d) => d.state === "open");
  // lanes: keep a lane when it has a shown decision or any activity; ancestors stay for the tree
  const keep = new Set();
  for (const d of decisions) keep.add(d.lane);
  for (const e of v.events) keep.add(e.lane);
  // a landing mark or a window span can be the only thing on its lane: keep
  // those lanes too, or the mark has nowhere to be drawn (claunch-mlarx)
  for (const e of v.landings || []) keep.add(e.lane);
  for (const e of v.spans || []) keep.add(e.lane);
  const parentOf = {};
  for (const b of v.bands) for (const l of b.lanes) parentOf[l.id] = l.parent;
  for (const id of [...keep]) { let p = parentOf[id]; let n = 0; while (p && n++ < 12) { keep.add(p); p = parentOf[p]; } }
  const rows = [];
  const laneY = {};
  let y = 0;
  let hiddenLanes = 0;
  for (const b of v.bands) {
    const lanes = b.lanes.filter((l) => keep.has(l.id));
    hiddenLanes += b.lanes.length - lanes.length;
    if (!lanes.length) continue;
    const bOpen = lanes.reduce((n, l) => n + open.filter((d) => d.lane === l.id).length, 0);
    rows.push({ type: "band", y, band: { ...b, lanes, open: bOpen } });
    y += BAND_H;
    for (const l of lanes) {
      const lo = open.filter((d) => d.lane === l.id).length;
      rows.push({ type: "lane", y, lane: { ...l, open: lo }, band: b.name });
      laneY[l.id] = y + LANE_H / 2;
      y += LANE_H;
    }
  }
  const foldedList = ranked.slice(cap);
  st.layout = { rows, laneY, total: y, decisions, open, folded: foldedList, openAll, hiddenLanes };
  st.cursorIdx = Math.min(st.cursorIdx, Math.max(0, open.length - 1));
}

function xOf(ms) { return GUTTER + (ms - st.t0) / (st.t1 - st.t0) * (st.width - GUTTER); }
function tOf(x) { return st.t0 + (x - GUTTER) / (st.width - GUTTER) * (st.t1 - st.t0); }

/* D1: main-line positions with linear probing, bundles for dense runs. */
function mainPositions() {
  const out = [];       // {kind:'one', d, x, xo} | {kind:'bundle', items, x, w, id}
  const fromMs = Date.parse(st.view.from);
  const all = st.layout.decisions;
  // decisions that started before the window: one explicit block at the left edge
  const before = all.filter((d) => Date.parse(d.t) < fromMs);
  const ds = all.filter((d) => Date.parse(d.t) >= fromMs);
  let i = 0;
  let prevX = -Infinity;
  const left = GUTTER + 4;
  if (before.length) {
    /* The block sits in the lane-label column, left of the time axis. An
       automatic move stops at the range's own from (rangeFloor), so the axis's
       left edge is where the range begins and anything drawn inside it covers
       the range's first decisions (claunch-ue1q6.3.2). Panning is unaffected:
       a drag only starts at x >= GUTTER. */
    out.push({ kind: "backlog", items: before, x: GUTTER - 6 - BACKLOG_W, w: BACKLOG_W, id: "backlog" });
  }
  while (i < ds.length) {
    // a run: consecutive decisions whose occurrence x are within DELTA of each other
    let j = i;
    const xs = [];
    while (j < ds.length) {
      const xo = Math.max(left, xOf(Date.parse(ds[j].t)));
      if (j > i && xo - xs[xs.length - 1] >= DELTA) break;
      xs.push(xo); j++;
    }
    const run = ds.slice(i, j);
    const id = `${run[0].key}~${run.length}`;
    if (run.length > BUNDLE_MAX && !st.expanded.has(id)) {
      const x = Math.max(xs[0], prevX + DELTA);
      out.push({ kind: "bundle", items: run, x, w: 46, id, xo: xs[0] });
      prevX = x + 46;
    } else {
      run.forEach((d, k) => {
        const x = Math.max(xs[k], prevX + DELTA);
        out.push({ kind: "one", d, x, xo: xs[k], id: run.length > BUNDLE_MAX ? id : null });
        prevX = x;
      });
    }
    i = j;
  }
  return out;
}

/* ---------- render ---------- */
const NS = "http://www.w3.org/2000/svg";
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function trunc(s, n) { s = String(s || ""); return s.length > n ? s.slice(0, n - 1) + "…" : s; }
/* truncate to an estimated pixel width (CJK ~12px, others ~7px at 12px font) */
function fitPx(s, px) {
  s = String(s || "");
  let w = 0, i = 0;
  for (; i < s.length; i++) { w += s.charCodeAt(i) > 0x2e80 ? 12 : 7; if (w > px) break; }
  return i < s.length ? s.slice(0, Math.max(0, i - 1)) + "…" : s;
}

function hashHue(s) { let h = 0; for (const c of String(s)) h = (h * 31 + c.charCodeAt(0)) >>> 0; return h % 360; }
function projectFill(p) { return `hsla(${hashHue(p)}, 60%, 55%, 0.10)`; }

function glyph(d, x, y, r, extra = "") {
  const ext = DISPLAY_ONLY.has(d.source);
  const ig = d.ignored ? " d-ignored" : "";
  if (d.state === "open") {
    const cls = ext ? "d-ext" : "d-open";
    return `<path class="${cls}${ig} hit" ${extra} d="M${x} ${y - r}L${x + r} ${y}L${x} ${y + r}L${x - r} ${y}Z"/>`;
  }
  const cls = d.state === "user" ? "d-user" : "d-other";
  return `<circle class="${cls}${ig} hit" ${extra} cx="${x}" cy="${y}" r="${r * 0.72}"/>`;
}

function ticks() {
  const span = st.t1 - st.t0;
  const pxPerMs = (st.width - GUTTER) / span;
  const steps = [5, 15, 30, 60, 180, 360, 720, 1440].map((m) => m * 60e3);
  const step = steps.find((s) => s * pxPerMs >= 80) || steps[steps.length - 1];
  const out = [];
  const tzOff = new Date().getTimezoneOffset() * 60e3;
  let t = Math.ceil((st.t0 - tzOff) / step) * step + tzOff;
  for (; t <= st.t1; t += step) out.push(t);
  return { out, step };
}

function fmtTime(ms, withDay) {
  const d = new Date(ms);
  const hm = d.toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", hour12: false });
  return withDay ? `${d.getMonth() + 1}/${d.getDate()} ${hm}` : hm;
}
function fmtDur(ms) {
  const m = Math.round(ms / 60e3);
  if (m < 60) return `${m}분`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h}시간 ${m % 60}분`;
  return `${Math.floor(h / 24)}일 ${h % 24}시간`;
}

function render() {
  if (!st.view) return;
  const rect = svg.getBoundingClientRect();
  st.width = rect.width; st.height = rect.height;
  const W = st.width, H = st.height;
  const lanesTop = AXIS_H + MAIN_H;
  const viewH = H - lanesTop;
  st.scrollY = Math.max(0, Math.min(st.scrollY, Math.max(0, st.layout.total - viewH + 40)));
  const sy = st.scrollY;
  const v = st.view;
  const nowMs = Date.parse(v.now);
  const fromMs = Date.parse(v.from);
  const parts = [];
  // the cursor is the leftmost waiting decision; it is drawn twice -- the
  // main-line ring and the lane row it belongs to (user, th-b8af04
  // 2026-11-12: make the current cursor easier to see)
  const cursor = st.layout.open[st.cursorIdx] || null;

  parts.push(`<defs><clipPath id="clip-lanes"><rect x="0" y="${lanesTop}" width="${W}" height="${viewH}"/></clipPath>
    <clipPath id="clip-draw"><rect x="${GUTTER}" y="0" width="${W - GUTTER}" height="${H}"/></clipPath></defs>`);

  // ---- lanes layer (scrolls) ----
  const L = [];
  const { out: tk, step } = ticks();
  for (const t of tk) {
    const x = xOf(t);
    L.push(`<line class="grid" x1="${x}" x2="${x}" y1="${lanesTop}" y2="${H}"/>`);
  }
  const vis = (y) => y + lanesTop - sy > lanesTop - 40 && y + lanesTop - sy < H + 40;
  const Y = (y) => y + lanesTop - sy;
  const laneY = st.layout.laneY;

  // overlays first (under everything)
  if (st.ov.project || st.ov.mesh) {
    for (const s of v.segments) {
      const ly = laneY[s.lane];
      if (ly === undefined || !vis(ly)) continue;
      const x0 = Math.max(GUTTER, xOf(Date.parse(s.start)));
      const x1 = Math.min(W, xOf(Date.parse(s.end)));
      if (x1 <= x0) continue;
      if (st.ov.project && s.project)
        L.push(`<rect x="${x0}" y="${Y(ly) - LANE_H / 2 + 1}" width="${x1 - x0}" height="${LANE_H - 2}" fill="${projectFill(s.project)}"><title>project: ${esc(s.project)} · ${esc(s.session)}</title></rect>`);
      if (st.ov.mesh) (s.meshes || []).slice(0, 3).forEach((m, k) => {
        const inset = 2 + k * 3;
        L.push(`<rect class="ov-mesh" x="${x0 + inset}" y="${Y(ly) - LANE_H / 2 + inset}" width="${Math.max(2, x1 - x0 - 2 * inset)}" height="${LANE_H - 2 * inset}" style="stroke:hsl(${hashHue(m)},55%,45%)"><title>mesh: ${esc(m)} · ${esc(s.session)}</title></rect>`);
        if (k === 0 && x1 - x0 > 60) L.push(`<text class="ov-mesh-text" x="${x0 + 4}" y="${Y(ly) - LANE_H / 2 + 9}" style="fill:hsl(${hashHue(m)},55%,45%)">${esc(trunc(m, 18))}</text>`);
      });
    }
  }

  // band backgrounds + lane rows
  for (const r of st.layout.rows) {
    if (!vis(r.y)) continue;
    if (r.type === "band") {
      L.push(`<rect class="band-bg" x="0" y="${Y(r.y)}" width="${W}" height="${BAND_H}"/>`);
    }
  }
  // the strip left of 「표시 기간」: decisions that started there are shown
  // (the ones still waiting), everything else is outside what the reader
  // asked to see (user, th-e526d4 2026-11-15)
  const xFrom = Math.max(GUTTER, Math.min(W, xOf(fromMs)));
  if (xFrom > GUTTER + 1) {
    L.push(`<rect class="outrange" x="${GUTTER}" y="${lanesTop}" width="${xFrom - GUTTER}" height="${viewH}"><title>표시 기간 밖 — 이 구간에 시작한 항목은 그리지 않고, 아직 대기 중인 결정만 남깁니다</title></rect>`);
    if (xFrom - GUTTER > 150) L.push(`<text class="outrange-text" x="${GUTTER + 8}" y="${lanesTop + 13}">표시 기간 밖 — 대기 결정만 표시</text>`);
  }
  // session segments (lane lines), forks/joins
  for (const s of v.segments) {
    const ly = laneY[s.lane];
    if (ly === undefined || !vis(ly)) continue;
    const x0 = Math.max(GUTTER, xOf(Date.parse(s.start)));
    const x1 = Math.min(W, xOf(Date.parse(s.end)));
    if (x1 <= x0) continue;
    const alive = s.status !== "exited";
    L.push(`<line class="${alive ? "seg-alive" : "seg"}" x1="${x0}" x2="${x1}" y1="${Y(ly)}" y2="${Y(ly)}"><title>${esc(s.session)} (${esc(s.status)})</title></line>`);
  }
  for (const e of v.edges) {
    const a = laneY[e.from], b = laneY[e.to];
    if (a === undefined || b === undefined) continue;
    const x = xOf(Date.parse(e.t));
    if (x < GUTTER) continue;
    const ya = Y(a), yb = Y(b), dx = 18;
    const cls = e.type === "fork" ? "fork" : "join";
    const involved = st.selectedLane && (e.from === st.selectedLane || e.to === st.selectedLane);
    if (!involved) {
      // a stub at the child lane only: the full curve is drawn for the selected lane
      const yc = e.type === "fork" ? yb : ya;
      L.push(`<path class="${cls}" d="M${x} ${yc - 7}V${yc + 7}" style="opacity:.5"><title>${e.type === "fork" ? "분화" : "합류"}: ${esc(e.session)} (레인을 선택하면 연결선이 보입니다)</title></path>`);
      continue;
    }
    L.push(`<path class="${cls}" d="M${x - (e.type === "fork" ? dx : 0)} ${ya} C ${x} ${ya}, ${x - dx} ${yb}, ${x + (e.type === "fork" ? 0 : dx)} ${yb}"><title>${e.type === "fork" ? "분화" : "합류"}: ${esc(e.session)}</title></path>`);
  }
  // reports & life events
  if (st.ov.reports) for (const ev of v.events) {
    const ly = laneY[ev.lane];
    if (ly === undefined || !vis(ly)) continue;
    const x = xOf(Date.parse(ev.t));
    if (x < GUTTER || x > W) continue;
    const y = Y(ly);
    const at = `data-ev="${esc(ev.key)}"`;
    if (ev.source === "transcript") L.push(`<line class="rep hit" ${at} x1="${x}" x2="${x}" y1="${y - 7}" y2="${y + 7}"/>`);
    else if (ev.kind === "user") L.push(`<path class="rep-user hit" ${at} d="M${x} ${y - 6}L${x + 5} ${y + 4}L${x - 5} ${y + 4}Z"/>`);
    else if (ev.source === "thread") L.push(`<rect class="rep-thread hit" ${at} x="${x - 3}" y="${y - 3}" width="6" height="6" rx="1"/>`);
    else if (ev.source === "nudge") L.push(`<circle class="rep-nudge hit" ${at} cx="${x}" cy="${y}" r="5"/>`);
    else if (ev.kind === "life") {
      const end = ev.key.endsWith(":end");
      L.push(`<path class="seg-cap hit" ${at} d="M${x} ${y - 6}V${y + 6}${end ? `M${x - 4} ${y}H${x}` : `M${x} ${y}H${x + 4}`}"/>`);
    }
  }
  // test-window bands first (under the decisions of the same lane), then the
  // landing marks: a span is a background interval, a transition is a point.
  if (st.ov.window) for (const s of v.spans || []) {
    const ly = laneY[s.lane];
    if (ly === undefined || !vis(ly)) continue;
    const startMs = Date.parse(s.t);
    const endMs = s.state === "open" || !s.t_close ? nowMs : Date.parse(s.t_close);
    // the whole interval left of the view: nothing of it is on screen
    if (endMs < st.t0) continue;
    const x0 = Math.max(GUTTER, xOf(startMs));
    const x1 = Math.min(W, xOf(endMs));
    if (x1 <= GUTTER || x0 > W) continue;
    L.push(spanBand(s, x0, Math.max(x0 + 2, x1), Y(ly)));
  }
  // decisions in lanes: diamond at occurrence + wait bar
  for (const d of st.layout.decisions) {
    const ly = laneY[d.lane];
    if (ly === undefined || !vis(ly)) continue;
    const t = Date.parse(d.t);
    const x = Math.max(GUTTER + 2, xOf(t));
    const y = Y(ly);
    const xe = d.state === "open" ? xOf(nowMs) : (d.t_close ? xOf(Date.parse(d.t_close)) : x);
    if (xe > x + 1) L.push(`<line class="${d.state === "open" ? "wait-open" : "wait-closed"}" x1="${x}" x2="${Math.min(W, xe)}" y1="${y}" y2="${y}"/>`);
    L.push(glyph(d, x, y, 6, `data-dec="${esc(d.key)}"`));
    if (st.selected === d.key) L.push(`<circle class="sel-ring" cx="${x}" cy="${y}" r="11"/>`);
  }
  // landing-queue transitions: one mark per status change on the leader lane
  if (st.ov.landing) for (const e of v.landings || []) {
    const ly = laneY[e.lane];
    if (ly === undefined || !vis(ly)) continue;
    const x = Math.max(GUTTER + 2, xOf(Date.parse(e.t)));
    if (x > W) continue;
    L.push(landingMark(e, x, Y(ly)));
  }
  parts.push(`<g clip-path="url(#clip-lanes)"><g clip-path="url(#clip-draw)">${L.join("")}</g>`);

  // gutter (labels), drawn over the drawing area's left edge
  const G = [`<rect class="gutter-bg" x="0" y="${lanesTop}" width="${GUTTER}" height="${viewH}"/>`];
  for (const r of st.layout.rows) {
    if (!vis(r.y)) continue;
    if (r.type === "band") {
      const b = r.band;
      G.push(`<rect class="band-bg" x="0" y="${Y(r.y)}" width="${GUTTER}" height="${BAND_H}"/>`);
      G.push(`<text class="band-text" x="8" y="${Y(r.y) + 16}">${esc(trunc(b.name, 34))}</text>`);
      G.push(`<text class="band-sub" x="${GUTTER - 8}" y="${Y(r.y) + 16}" text-anchor="end">${b.lanes.length}레인${b.open ? ` · 대기 ${b.open}` : ""}${b.categorized ? "" : ""}</text>`);
    } else {
      const l = r.lane;
      const isLeader = l.kind === "session" && (v.leaders || []).includes(l.ref);
      const sel = st.selectedLane === l.id ? " lane-sel" : "";
      G.push(laneRowHtml(l, Y(r.y), sel, isLeader));
    }
  }
  G.push(`<line class="gutter-edge" x1="${GUTTER}" x2="${GUTTER}" y1="${lanesTop}" y2="${H}"/>`);
  parts.push(G.join("") + `</g>`);

  // ---- axis + main timeline (fixed) ----
  const M = [`<rect class="main-bg" x="0" y="0" width="${W}" height="${lanesTop}"/>`];
  let lastDay = "";
  for (const t of tk) {
    const x = xOf(t);
    if (x < GUTTER) continue;
    const d = new Date(t);
    const day = `${d.getMonth() + 1}/${d.getDate()}`;
    const showDay = day !== lastDay && (d.getHours() === 0 && d.getMinutes() === 0 || !lastDay);
    M.push(`<line class="grid" x1="${x}" x2="${x}" y1="${AXIS_H - 6}" y2="${lanesTop}"/>`);
    M.push(`<text class="${showDay ? "axis-day" : "axis-text"}" x="${x + 3}" y="15">${showDay ? fmtTime(t, true) : fmtTime(t, false)}</text>`);
    lastDay = day;
  }
  const my = AXIS_H + MAIN_H / 2 + 6;
  M.push(`<text class="main-label" x="10" y="${AXIS_H + 26}">나의 결정 (메인 타임라인)</text>`);
  M.push(`<text class="main-sub" x="10" y="${AXIS_H + 44}">발생 시각 순 · 겹치면 오른쪽으로 ${DELTA}px씩</text>`);
  M.push(`<text class="main-sub" x="10" y="${AXIS_H + 60}">표시 대기 ${st.layout.open.filter((d) => !d.ignored).length}건 · 접힘 ${st.layout.folded.length}건</text>`);
  if (xFrom > GUTTER + 1) {
    M.push(`<rect class="outrange" x="${GUTTER}" y="${AXIS_H}" width="${xFrom - GUTTER}" height="${MAIN_H}"><title>표시 기간 밖 — 아직 대기 중인 결정만 하나의 블록으로 남깁니다</title></rect>`);
    M.push(`<text class="outrange-text" x="${GUTTER + 8}" y="${AXIS_H + 76}">표시 기간 밖</text>`);
  }
  M.push(`<line class="gutter-edge" x1="${GUTTER}" x2="${GUTTER}" y1="${AXIS_H}" y2="${lanesTop}"/>`);
  M.push(`<line class="main-line" x1="${GUTTER}" x2="${W}" y1="${my}" y2="${my}"/>`);
  if (xOf(fromMs) > GUTTER + 2) M.push(`<line class="grid" x1="${xOf(fromMs)}" x2="${xOf(fromMs)}" y1="${AXIS_H}" y2="${lanesTop}" style="stroke-dasharray:2 3"/>`);

  const pos = mainPositions();
  st.mainPos = pos;
  const P = [];   // projection lines (drawn above lanes, below main glyphs)
  for (const p of pos) {
    if (p.kind === "backlog") {
      const nOpen = p.items.filter((d) => d.state === "open" && !d.ignored).length;
      const oldest = p.items[0];
      M.push(`<g class="hit" data-backlog="1"><rect class="bundle" x="${p.x}" y="${my - 13}" width="${p.w}" height="26" rx="6" style="stroke-dasharray:4 2"/>
        <text class="bundle-text" x="${p.x + p.w / 2}" y="${my + 4}" text-anchor="middle">◇ ${nOpen}건</text></g>`);
      if (st.selBacklog) M.push(`<rect class="sel-ring" x="${p.x - 4}" y="${my - 16}" width="${p.w + 8}" height="32" rx="8"/>`);
      M.push(`<text class="main-sub" x="${p.x + p.w}" y="${my + 28}" text-anchor="end" style="fill:var(--open)">표시 기간 이전부터 대기</text>`);
      M.push(`<text class="main-sub" x="${p.x + p.w}" y="${my + 42}" text-anchor="end">${fmtTime(Date.parse(oldest.t), true)}부터</text>`);
      continue;
    }
    if (p.kind === "bundle") {
      const nOpen = p.items.filter((d) => d.state === "open").length;
      M.push(`<g class="hit" data-bundle="${esc(p.id)}"><rect class="${nOpen ? "bundle" : "bundle-done"}" x="${p.x}" y="${my - 11}" width="${p.w}" height="22" rx="6"/>
        <text class="bundle-text" x="${p.x + p.w / 2}" y="${my + 4}" text-anchor="middle">${p.items.length}건</text>
        <title>${p.items.length}건이 ${DELTA}px 안에 몰려 있어 묶었습니다 (대기 ${nOpen}건). 누르면 펼칩니다.</title></g>`);
      if (nOpen) M.push(`<text class="main-sub" x="${p.x + p.w / 2}" y="${my + 26}" text-anchor="middle" style="fill:var(--open)">대기 ${nOpen}</text>`);
      continue;
    }
    const d = p.d;
    if (cursor && cursor.key === d.key) M.push(`<circle class="cursor-halo" cx="${p.x}" cy="${my}" r="12"/>`);
    else if (st.selected === d.key) M.push(`<circle class="sel-halo" cx="${p.x}" cy="${my}" r="11"/>`);
    M.push(glyph(d, p.x, my, 8, `data-dec="${esc(d.key)}"`));
    const ly = laneY[d.lane];
    const showProj = d.state === "open" || st.selected === d.key;
    if (showProj && ly !== undefined) {
      const yl = Y(ly);
      const ylc = Math.max(lanesTop, Math.min(H, yl));
      const xl = Math.max(GUTTER + 2, xOf(Date.parse(d.t)));
      P.push(`<path class="${st.selected === d.key ? "proj proj-sel" : "proj"}" d="M${p.x} ${my + 8} L${p.x} ${lanesTop - 4} L${xl} ${Math.min(ylc, lanesTop + 6)} L${xl} ${ylc - (yl === ylc ? 7 : 0)}"/>`);
    }
    if (st.selected === d.key) M.push(`<circle class="sel-ring" cx="${p.x}" cy="${my}" r="13"/>`);
    if (cursor && cursor.key === d.key) {
      M.push(`<circle class="cursor-ring" cx="${p.x}" cy="${my}" r="16"/>`);
      M.push(`<text class="cursor-text" x="${p.x}" y="${my - 22}" text-anchor="middle">다음 결정</text>`);
    }
  }
  // the bundle holding the cursor gets the ring too
  if (cursor) for (const p of pos) if ((p.kind === "bundle" || p.kind === "backlog") && p.items.some((d) => d.key === cursor.key)) {
    M.push(`<rect class="cursor-ring" x="${p.x - 4}" y="${my - 15}" width="${p.w + 8}" height="30" rx="8"/>`);
    M.push(`<text class="cursor-text" x="${p.x + p.w / 2}" y="${my - 22}" text-anchor="middle">다음 결정</text>`);
  }
  // the folded block: lower-priority decisions the cap left out, counted, at the right edge
  const fl = st.layout.folded;
  if (fl.length) {
    const fx = W - 128;
    const byTier = [0, 1, 2].map((t) => fl.filter((d) => d.tier === t).length);
    M.push(`<g class="hit" data-folded="1"><rect class="bundle-done" x="${fx}" y="${my - 13}" width="120" height="26" rx="6" style="stroke-dasharray:4 2"/>
      <text class="bundle-text" x="${fx + 60}" y="${my + 4}" text-anchor="middle">접힘 ${fl.length}건</text></g>`);
    M.push(`<text class="main-sub" x="${fx}" y="${my + 28}">우선순위 낮음${byTier[2] ? ` · 미뤄도 됨 ${byTier[2]}` : ""}</text>`);
  }
  // now line across everything
  const xn = xOf(nowMs);
  const N = [`<line class="now-line" x1="${xn}" x2="${xn}" y1="${AXIS_H - 6}" y2="${H}"/>`,
    `<text class="now-text" x="${xn - 4}" y="${AXIS_H + 12}" text-anchor="end">지금</text>`];

  // order: main background, projection lines, main glyphs. The background is
  // M[0]; drawing it after the lines cut them off at the lane area's top edge.
  parts.push(M.shift());
  parts.push(`<g clip-path="url(#clip-draw)">${P.join("")}</g>`);
  parts.push(M.join(""));
  parts.push(`<g clip-path="url(#clip-draw)">${N.join("")}</g>`);
  svg.innerHTML = parts.join("");
  renderScroll();
}

/* ---------- time scrollbar (th-4c735a 2026-11-10) ----------
   A horizontal scrollbar under the lanes for the time axis: the track is the
   selected range up to now (widened to wherever the view has been panned),
   the thumb is the part on screen. Drag the thumb to move through time; a
   press on the track centres the view there. Width (zoom) is Ctrl+wheel. */
function timeDomain() {
  const now = Date.parse(st.view.now), from = Date.parse(st.view.from);
  const pad = (now - from) * 0.04;
  return [Math.min(from - pad, st.t0), Math.max(now + pad, st.t1)];
}
function renderScroll() {
  const bar = $("#hscroll"), th = $("#hthumb");
  if (!bar || !th || !st.view) return;
  bar.style.left = `${GUTTER}px`;
  const [d0, d1] = st.scrollDrag ? st.scrollDrag.dom : timeDomain();
  const W = bar.clientWidth;
  if (!W) return;
  const w = Math.max(28, (st.t1 - st.t0) / (d1 - d0) * W);
  const l = Math.max(0, Math.min(W - w, (st.t0 - d0) / (d1 - d0) * W));
  th.style.left = `${l}px`;
  th.style.width = `${w}px`;
}
(function wireScroll() {
  const bar = $("#hscroll"), th = $("#hthumb");
  if (!bar || !th) return;
  th.addEventListener("mousedown", (e) => {
    e.preventDefault(); e.stopPropagation();
    st.glideTok = (st.glideTok || 0) + 1;
    st.scrollDrag = { x: e.clientX, t0: st.t0, dom: timeDomain() };
    th.classList.add("on");
  });
  window.addEventListener("mousemove", (e) => {
    const g = st.scrollDrag;
    if (!g) return;
    const [d0, d1] = g.dom;
    const span = st.t1 - st.t0;
    const t0 = g.t0 + (e.clientX - g.x) / bar.clientWidth * (d1 - d0);
    st.t0 = Math.max(d0, Math.min(d1 - span, t0)); st.t1 = st.t0 + span;
    render();
  });
  window.addEventListener("mouseup", () => {
    if (!st.scrollDrag) return;
    st.scrollDrag = null; th.classList.remove("on");
    renderScroll();
  });
  bar.addEventListener("mousedown", (e) => {
    if (e.target !== bar) return;
    const [d0, d1] = timeDomain();
    const r = bar.getBoundingClientRect();
    const t = d0 + (e.clientX - r.left) / r.width * (d1 - d0);
    const span = st.t1 - st.t0;
    glide({ t0: Math.max(d0, Math.min(d1 - span, t - span / 2)), y: st.scrollY });
  });
})();

function renderStatus() {
  const v = st.view;
  const bad = Object.entries(v.collectors || {}).filter(([, s]) => !s.ok);
  const last = Object.values(v.collectors || {}).map((s) => s.at).sort().pop();
  $("#status").innerHTML = `수집 ${last ? fmtTime(Date.parse(last)) : "–"}${bad.length ? ` · <span class="bad" title="${esc(bad.map(([k, s]) => `${k}: ${s.error}`).join("\n"))}">수집 실패 ${bad.length}</span>` : ""}`;
  const openAll = st.layout.openAll.filter((d) => !d.ignored);
  const ignored = st.layout.openAll.length - openAll.length;
  const byCat = {};
  for (const d of openAll) { const c = (v.sessions[d.session] || {}).category || "기록 없음"; byCat[c] = (byCat[c] || 0) + 1; }
  const tiers = [0, 1, 2].map((t) => openAll.filter((d) => d.tier === t).length);
  $("#n-open").textContent = `${openAll.length}`;
  $("#n-split").textContent = `긴급 ${tiers[0]} · 기본 ${tiers[1]} · 미뤄도 됨 ${tiers[2]}${ignored ? ` · 무시 ${ignored}` : ""}`;
  $("#chip-open").title = `보이는 세션의 대기 ${openAll.length}건${ignored ? ` (무시 ${ignored}건 제외)` : ""}\n세션 상태별: ${Object.entries(byCat).map(([k, n]) => `${k} ${n}`).join(", ")}\n메인 줄 표시: ${st.layout.open.filter((d) => !d.ignored).length}건 · 접힘 ${st.layout.folded.length}건`;
  if (!st.warm) setTimeout(ensureWarm, 1500);  // boot the dashboard frame in the background
  const h = v.hidden;
  const why = (k) => k === "비활성" ? `최근 활동 없음` : k;
  $("#hidden-note").textContent = h ? `숨김: 세션 ${h.sessions}개${Object.keys(h.open_by_category).length ? ` (대기 결정 ${Object.entries(h.open_by_category).map(([k, n]) => `${why(k)} ${n}`).join(", ")})` : ""} · 레인 ${st.layout.hiddenLanes}개` : `레인 숨김 ${st.layout.hiddenLanes}개`;
  $("#hidden-note").title = h ? `숨긴 세션의 사유별 수: ${Object.entries(h.sessions_by_reason || {}).map(([k, n]) => `${why(k)} ${n}`).join(", ")}` : "";
  $("#n-dec").textContent = `${st.layout.decisions.filter(inRange).length}`;
}

/* ---------- panel ---------- */
function mdLite(src) {
  const lines = String(src || "").replace(/\r/g, "").split("\n");
  const out = [];
  let i = 0;
  const inline = (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  while (i < lines.length) {
    const ln = lines[i];
    if (/^```/.test(ln)) {
      const buf = []; i++;
      while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
      i++; out.push(`<pre>${esc(buf.join("\n"))}</pre>`); continue;
    }
    if (/^\s*\|.*\|\s*$/.test(ln)) {
      const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(lines[i++]);
      const cells = rows.filter((r) => !/^\s*\|[\s:|-]+\|\s*$/.test(r)).map((r) => r.trim().slice(1, -1).split("|"));
      out.push(`<table>${cells.map((c, k) => `<tr>${c.map((x) => `<${k ? "td" : "th"}>${inline(x.trim())}</${k ? "td" : "th"}>`).join("")}</tr>`).join("")}</table>`);
      continue;
    }
    const h = /^(#{1,4})\s+(.*)/.exec(ln);
    if (h) { out.push(`<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`); i++; continue; }
    if (/^\s*([-*]|\d+\.)\s+/.test(ln)) {
      const buf = [];
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) buf.push(lines[i++].replace(/^\s*([-*]|\d+\.)\s+/, ""));
      out.push(`<ul>${buf.map((b) => `<li>${inline(b)}</li>`).join("")}</ul>`); continue;
    }
    if (!ln.trim()) { i++; continue; }
    // The first line always goes in: a line the stop pattern matches but no
    // branch above took (e.g. "| a | b" with no closing pipe) used to leave
    // `i` where it was and loop forever, freezing the page (th-4c735a).
    const buf = [lines[i++]];
    while (i < lines.length && lines[i].trim() && !/^(```|#{1,4}\s|\s*\||\s*([-*]|\d+\.)\s)/.test(lines[i])) buf.push(lines[i++]);
    out.push(`<p>${buf.map(inline).join("<br>")}</p>`);
  }
  return out.join("");
}

function laneLabel(laneId) {
  for (const b of st.view.bands) for (const l of b.lanes) if (l.id === laneId) return { ...l, band: b.name };
  return null;
}

function selectCursor() {
  const c = st.layout.open[st.cursorIdx];
  st.selBacklog = false;
  st.selected = c ? c.key : null;
  st.selectedLane = c ? c.lane : null;
  st.walkAnchorLane = null;   // chosen outside the arrows: the next walk re-anchors
  renderPanel();
  render();
  saveCursor();
}

/* Arrow keys (th-4c735a 2026-11-10 11:20; narrowed to the range 2026-11-15,
   th-e526d4):
   ←/→ (j/k)        every decision of the range in time order, the answered
                    and closed ones included, plus the one stop before it
                    (「표시 기간 이전부터 대기」);
   Shift+←/→ (J/K)  only the ones waiting for an answer, every tier (0-2),
                    ignored ones left out.
   Both start from the selected item, so switching between them does not
   jump back to where the other one left off. The ends of the walk hold
   still: a filter you can walk out of is not a filter. */
function moveCursor(delta, openOnly = false) {
  // the first move pins the lane this whole walk is measured from; later moves
  // reuse it, so "next" keeps the same meaning all the way to an end. A pin the
  // current view no longer has (a 묶음 change replaces the lanes) is re-taken
  // rather than reused: silently measuring from the selection again would bring
  // back the drift the pin exists to stop.
  if (!st.walkAnchorLane || !walkLanes().ids.has(st.walkAnchorLane)) {
    st.walkAnchorLane = walkAnchor();
  }
  const stops = walkStops(openOnly);
  if (!stops.length) return;
  const lanes = walkLanes();
  const dist = walkDistances();
  const keyOf = (s) => (s.k === "backlog" ? [-Infinity, 0, 0, ""] : walkKey(s.d, dist, lanes.row));
  let i = (st.selBacklog && stops[0].k === "backlog")
    ? 0 : stops.findIndex((s) => s.k === "dec" && s.d.key === st.selected);
  if (i < 0) {
    // the selection is not a stop of this walk (a closed item when only the
    // waiting ones walk, an event, a landing, a lane): start from where it
    // sits in the same key, so the move reads as "the next one after this"
    const cur = (st.layout.decisions || []).find((d) => d.key === st.selected)
      || (st.view.events || []).find((e) => e.key === st.selected)
      || (st.view.landings || []).find((e) => e.key === st.selected)
      || (st.view.spans || []).find((e) => e.key === st.selected);
    const at = cur ? walkKey(cur, dist, lanes.row)
      : (delta > 0 ? [-Infinity, 0, 0, ""] : [Infinity, 0, 0, ""]);
    i = delta > 0
      ? stops.filter((s) => cmpWalk(keyOf(s), at) <= 0).length - 1
      : stops.filter((s) => cmpWalk(keyOf(s), at) < 0).length;
  }
  const j = i + delta;
  if (j < 0 || j >= stops.length) return;   // the end of the walk holds still
  selectStop(stops[j], true, true);
}
/* Put the selection on one stop of the walk (a decision, or the backlog
   block) and let the view follow it. `save` is false when a filter moved the
   cursor: the saved cursor is where the reader left it, and the next entry
   should not be moved by a re-anchor the reader did not ask for. `fromWalk`
   keeps the walk's pinned anchor: a selection made any other way (a click, a
   goto, the entry focus) drops it so the next walk measures from there. */
function selectStop(s, save = true, fromWalk = false) {
  if (!fromWalk) st.walkAnchorLane = null;
  st.hidden = false;
  if (!s) {
    st.selBacklog = false; st.selected = null; st.selectedLane = null;
  } else if (s.k === "backlog") {
    st.selBacklog = true; st.selected = null; st.selectedLane = null;
  } else {
    st.selBacklog = false;
    st.selected = s.d.key;
    st.selectedLane = s.d.lane;
    const oi = st.layout.open.findIndex((x) => x.key === s.d.key);
    if (oi >= 0) st.cursorIdx = oi;
  }
  renderPanel();
  render();
  if (save) saveCursor();
  revealSelected();
}

/* Moving the cursor glides the view so the selected point lands on a fixed
   anchor: 45% across the time axis and 40% down the lane area. Every move
   re-anchors, so consecutive moves read as one continuous pan (th-4c735a).
   Since th-e526d4 the glide never puts the range's left edge off-screen: it
   stops at t0 == 「표시 기간」's from, so no automatic move — a walk, a chip,
   the entry focus — shows time the filter excludes. Panning and zooming by
   hand are not limited: dragging past the range shades and names the strip
   to its left, because looking further back is a different act from walking
   (s6535-rev, claunch-ue1q6.3: the floor is from itself, not a margin). */
const GLIDE_MS = 480;
function rangeFloor() { return Date.parse(st.view.from); }
function revealSelected() {
  const w = st.t1 - st.t0;
  const viewH = st.height - AXIS_H - MAIN_H;
  const floor = rangeFloor();
  if (st.selBacklog) { glide({ t0: floor, y: st.scrollY }); return; }
  const d = st.layout.decisions.find((x) => x.key === st.selected);
  if (!d) return;
  const ly = st.layout.laneY[d.lane];
  const t = Date.parse(d.t);
  const to = {
    t0: Math.max(t - w * 0.45, floor),
    y: ly === undefined ? st.scrollY : Math.max(0, Math.min(ly - viewH * 0.4, Math.max(0, st.layout.total - viewH + 40))),
  };
  glide(to);
}
function glide(to) {
  const from = { t0: st.t0, y: st.scrollY };
  const w = st.t1 - st.t0;
  const tok = (st.glideTok = (st.glideTok || 0) + 1);
  const start = performance.now();
  const ease = (x) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);
  const step = (now) => {
    if (st.glideTok !== tok) return; // the user took over (wheel, drag, a newer move)
    const k = ease(Math.min(1, (now - start) / GLIDE_MS));
    st.t0 = from.t0 + (to.t0 - from.t0) * k; st.t1 = st.t0 + w;
    st.scrollY = from.y + (to.y - from.y) * k;
    render();
    if (k < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

function facts(d) {
  const s = st.view.sessions[d.session] || {};
  const lane = laneLabel(d.lane);
  const t = Date.parse(d.t);
  const end = d.state === "open" ? Date.parse(st.view.now) : (d.t_close ? Date.parse(d.t_close) : t);
  return `<dl class="facts">
    <dt>세션</dt><dd>${esc(d.session || "–")} ${winBtn(d.session)} ${panelBtn(d)} ${s.category ? `<span class="badge">${esc(s.category)}</span>` : ""}${s.run ? ` <span class="badge" title="워크플로 런 진행 중">${esc(s.run.workflow)} · ${esc(s.run.status)}</span>` : ""}${s.role ? ` <span class="badge">${esc(s.role)}</span>` : ""}</dd>
    <dt>레인</dt><dd>${lane ? `${esc(lane.ref)} · ${esc(trunc(lane.title, 60))}` : esc(d.lane)}</dd>
    ${lane ? `<dt>밴드</dt><dd>${esc(lane.band)}</dd>` : ""}
    ${s.project ? `<dt>project</dt><dd>${esc(s.project)}</dd>` : ""}
    <dt>발생</dt><dd>${fmtTime(t, true)}</dd>
    <dt>${d.state === "open" ? "대기" : "처리까지"}</dt><dd>${fmtDur(end - t)}</dd>
    ${d.state !== "open" ? `<dt>닫힘</dt><dd>${d.t_close ? fmtTime(Date.parse(d.t_close), true) : "–"} · ${esc(d.closer || "")}</dd>` : ""}
    ${d.state !== "open" && d.session ? `<dt>지금 대기</dt><dd>${waitingNow(d)}</dd>` : ""}
  </dl>`;
}

/* A closed decision's panel says what its session waits on now, with a way
   there: the session's badges are its current state, so next to a closed
   gate they read as if that gate still waited (th-43d76f 2026-11-10). */
function waitingNow(d) {
  const open = st.view.decisions.filter((x) => x.session === d.session && x.state === "open" && x.key !== d.key);
  if (!open.length) return `<span class="note">이 세션에 대기 중인 결정 없음</span>`;
  return open.slice(-4).reverse().map((x) =>
    `<button class="opt go" data-goto="${esc(x.key)}">${esc(SOURCE_LABEL[x.source] || x.source)} · ${esc(trunc(x.title, 48))}<span class="od">${fmtTime(Date.parse(x.t), true)}부터 대기 · 이동</span></button>`).join("")
    + (open.length > 4 ? `<span class="note">외 ${open.length - 4}건</span>` : "");
}
function gotoDecision(key) {
  const d = st.view.decisions.find((x) => x.key === key);
  if (!d) return;
  if (!st.layout.decisions.some((x) => x.key === key)) {
    // folded past the main line's cap: unfold, as a press on the folded block does
    st.showFolded = true; $("#cap").value = "all"; computeLayout(); renderStatus();
  }
  const oi = st.layout.open.findIndex((x) => x.key === key);
  if (oi >= 0) st.cursorIdx = oi;
  st.selBacklog = false;
  st.hidden = false;
  st.selected = key;
  st.selectedLane = d.lane;
  st.walkAnchorLane = null;   // a goto is not a walk move: measure from here next time
  renderPanel();
  render();
  saveCursor();
  revealSelected();
}
document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest("[data-goto]");
  if (!b) return;
  e.preventDefault();
  gotoDecision(b.dataset.goto);
});

function renderPanel() {
  const el = $("#detail");
  // a refresh must not wipe what the user is typing: keep the panel while a textarea holds text
  const typing = [...el.querySelectorAll("textarea")].some((t) => t.value.trim());
  const sig = selSig();
  const same = st.panelSel === sig;
  st.panelFor = panelKey();
  if (typing && same) return;
  st.panelSel = sig;
  // The panel is rebuilt only when its HTML changes; when it is rebuilt for the
  // same selection the scroll positions (panel and feed) are carried over.
  // The comparison key is the card rendered without the parts filled in later
  // (feed, context, full body), so a feed update alone never rebuilds the panel;
  // those parts refresh themselves in place via `loads`.
  const paint = (card, after, loads = () => {}) => {
    st.skipCache = true;
    const key = card();
    st.skipCache = false;
    if (same && key === st.panelKey) { loads(); return; }
    st.panelKey = key;
    const html = (st.hidden ? staleNote() : "") + card();
    const top = same ? el.scrollTop : 0;
    const feed = $("#feed");
    const feedPos = same && feed ? { top: feed.scrollTop, atEnd: feed.scrollHeight - feed.scrollTop - feed.clientHeight < 8 } : null;
    el.innerHTML = html;
    // the session's context sits right under the facts, above the decision body
    const ctx = el.querySelector(".ctx"), fdl = el.querySelector("dl.facts");
    if (ctx && fdl) fdl.after(ctx);
    after();
    loads();
    const f2 = $("#feed");
    if (f2) f2.scrollTop = !feedPos || feedPos.atEnd ? f2.scrollHeight : feedPos.top;
    el.scrollTop = top;
  };
  // where the walk stands: the full walk's position, and the waiting one's
  // when the selection is a waiting stop (the backlog block counts as one)
  const stops = walkStops(false);
  const wait = walkStops(true);
  const pos = stops.findIndex((s) => (s.k === "backlog" ? st.selBacklog : s.d.key === st.selected));
  const wpos = wait.findIndex((s) => (s.k === "backlog" ? st.selBacklog : s.d.key === st.selected));
  const backlogN = walkList(true).backlog.length;
  // the group the cursor stands in, when the walk goes by distance (th-352803)
  const ringDist = walkDistances();
  const selDec = st.layout.decisions.find((x) => x.key === st.selected);
  const ring = ringDist && selDec && selDec.lane in ringDist ? `링 ${ringDist[selDec.lane]} · ` : "";
  $("#cursor-pos").textContent = st.selBacklog
    ? `표시 기간 이전부터 대기 ${backlogN}건 · 화살표는 표시 기간 안에서 움직입니다`
    : wpos >= 0 ? `${ring}대기 결정 ${wpos + 1} / ${wait.length}`
      : pos >= 0 ? `${ring}결정 ${pos + 1} / ${stops.length} · 대기 ${wait.length}건`
        : wait.length ? `대기 ${wait.length}건 · 선택한 항목은 대기 아님` : "대기 결정 없음";
  const d = st.layout.decisions.find((x) => x.key === st.selected);
  if (d) { paint(() => decisionCard(d), () => wireDecision(d), () => { loadFeed(d.session); loadContext(d.session); if (threadRef(d)) loadThreadCtx(d); else loadBody(d); }); return; }
  const ev = st.view.events.find((x) => x.key === st.selected);
  if (ev) { paint(() => eventCard(ev), () => wireSession(ev.session, ev), () => { loadFeed(ev.session); loadContext(ev.session); if (threadRef(ev)) loadThreadCtx(ev); }); return; }
  // a landing transition or a test-window span: same card shape as a report,
  // filled from its own record (claunch-mlarx)
  const mark = (st.view.landings || []).find((x) => x.key === st.selected)
    || (st.view.spans || []).find((x) => x.key === st.selected);
  if (mark) { paint(() => markCard(mark), () => wireSession(mark.session), () => { loadFeed(mark.session); loadContext(mark.session); }); return; }
  // the walk's first stop: everything that started before the range and still
  // waits, listed one by one (user, th-e526d4)
  if (st.selBacklog) { paint(() => backlogCard(), () => wireBacklog(), () => {}); return; }
  if (st.selectedLane) { const l = laneLabel(st.selectedLane); const sname = l && l.sessions[l.sessions.length - 1]; paint(() => laneCard(st.selectedLane), () => { if (sname) wireSession(sname); }, () => { if (sname) { loadFeed(sname); loadContext(sname); } }); return; }
  paint(() => emptyCard(), () => wireEmpty(), () => {});
}

/* The selection stayed in the panel store but the filter the view now
   returns does not contain it (th-e526d4): say so instead of showing a card
   for something that is not on the canvas. */
function staleNote() {
  return `<div class="stale">이 항목은 지금 필터에서 보이지 않습니다. 필터를 되돌리면 다시 나타납니다.</div>`;
}

/* The 「표시 기간 이전부터 대기」 block is one stop of the walk and its own
   card: every waiting decision before the range, ranked the way the main
   line ranks them (tier, then age), each row a way to that decision. */
function backlogCard() {
  const { backlog } = walkList(false);
  const open = backlog.filter((d) => d.state === "open");
  const shown = open.filter((d) => !d.ignored);
  const ignored = open.length - shown.length;
  const ranked = [...shown].sort((a, b) => (a.tier - b.tier) || (a.t < b.t ? -1 : a.t > b.t ? 1 : 0));
  const foldedN = st.layout.openAll.filter((d) => !inRange(d) && d.state === "open"
    && !st.layout.decisions.some((x) => x.key === d.key)).length;
  const nowMs = Date.parse(st.view.now);
  const rows = ranked.map((d) => {
    const s = st.view.sessions[d.session] || {};
    return `<button class="opt go" data-goto="${esc(d.key)}">${esc(SOURCE_LABEL[d.source] || d.source)} · ${esc(trunc(d.title, 60))}<span class="od">세션 ${esc(d.session)}${s.category ? ` · ${esc(s.category)}` : ""} · ${fmtTime(Date.parse(d.t), true)}부터 대기 ${fmtDur(nowMs - Date.parse(d.t))} · 이동</span></button>`;
  }).join("");
  const oldest = ranked[0];
  return `<div class="card-head"><span class="badge">표시 기간 이전</span><span class="badge badge-open">대기 ${shown.length}건</span></div>
    <div class="title">표시 기간(${st.hours}시간) 이전에 생겨 아직 대기 중인 결정</div>
    <dl class="facts">
      <dt>구간</dt><dd>${esc(fmtTime(Date.parse(st.view.from), true))} 이전</dd>
      ${oldest ? `<dt>가장 오래된 것</dt><dd>${esc(fmtTime(Date.parse(oldest.t), true))} · ${fmtDur(nowMs - Date.parse(oldest.t))} 대기</dd>` : ""}
      ${ignored ? `<dt>무시됨</dt><dd>${ignored}건 (Shift+←/→ 순회에서 빠져 있습니다)</dd>` : ""}
      ${foldedN ? `<dt>접힘</dt><dd>${foldedN}건 별도 (메인 표시 한도 밖 — 「접힘」 블록에서 펼칩니다)</dd>` : ""}
    </dl>
    <p class="note">등급(긴급·마감 임박 → 기본 → 미뤄도 됨) 다음 오래된 순입니다. 한 줄을 누르면 그 결정으로 이동하며, 화면은 표시 기간의 시작에서 멈춥니다.</p>
    <div class="opts">${rows || `<p class="note">이 블록에 대기 중인 결정이 없습니다.</p>`}</div>`;
}
function wireBacklog() { /* each row is a [data-goto] button, wired by the document handler */ }

/* Nothing is selected and nothing waits in the filter the view was asked
   for: name the cause and offer the way back that the cause has
   (user, th-e526d4 2026-11-15: 빈 화면이 이유를 말하게). */
function emptyCard() {
  const h = st.view.hidden;
  const byCat = (h && h.open_by_category) || {};
  const n = Object.values(byCat).reduce((a, b) => a + b, 0);
  const { backlog, inside } = walkList(false);
  const openBefore = backlog.filter((d) => d.state === "open" && !d.ignored).length;
  const cause = n ? "filter" : st.focus ? "range" : "focus-off";
  const byReason = (h && h.sessions_by_reason) || {};
  const reasonText = Object.entries(byReason).map(([k, v]) => `${k === "비활성" ? "최근 활동 없음" : k} 세션 ${v}개`).join(" · ");
  const head = cause === "filter"
    ? `지금 필터가 대기 결정 ${n}건을 숨기고 있습니다.`
    : cause === "range"
      ? "표시 기간 안에 대기 중인 결정이 없습니다."
      : "「내가 볼 세션만」이 꺼져 있어, 이 범위의 세션을 모두 그리고 있습니다.";
  const detail = cause === "filter"
    ? `${reasonText ? `${reasonText}. ` : ""}숨김 사유별 대기: ${Object.entries(byCat).map(([k, v]) => `${k === "비활성" ? "최근 활동 없음" : k} ${v}`).join(", ")}`
    : cause === "range"
      ? (openBefore ? `표시 기간 이전부터 대기 중인 결정이 ${openBefore}건 있습니다.` : "필터를 넓히면 더 오래된 결정이 보입니다.")
      : "「내가 볼 세션만」을 켜면 실행 중인 세션으로 좁힙니다.";
  const buttons = [
    cause === "filter" && st.focus && Object.prototype.hasOwnProperty.call(byCat, "비활성")
      ? `<button class="opt go" id="empty-active">세션 활동 기준을 제한 없음으로<span class="od">최근 활동이 오래된 세션까지 봅니다</span></button>` : "",
    cause === "filter" && Object.keys(byCat).some((k) => k !== "비활성")
      ? `<button class="opt" id="empty-focus">「내가 볼 세션만」 끄기<span class="od">카테고리로 가려진 세션까지 봅니다</span></button>` : "",
    cause === "range" && openBefore
      ? `<button class="opt go" id="empty-backlog">표시 기간 이전부터 대기 ${openBefore}건 보기<span class="od">블록을 선택해 목록을 엽니다</span></button>` : "",
    `<button class="opt" id="empty-hours">표시 기간 늘리기<span class="od">지금 ${st.hours}시간 — 7일까지</span></button>`,
  ].filter(Boolean).join("");
  return `<div class="card-head"><span class="badge">선택 없음</span></div>
    <div class="title">${esc(head)}</div>
    <p class="note">${esc(detail)}</p>
    <div class="opts">${buttons}</div>
    <p class="note">캔버스에서 결정·보고·레인을 누르면 여기에 표시됩니다. ←/→는 표시 기간 안의 결정만 순회합니다.</p>`;
}
function wireEmpty() {
  const a = $("#empty-active");
  if (a) a.onclick = () => { const el = $("#active"); const opt = [...el.options].find((o) => o.value === "0"); if (opt) { el.value = "0"; } st.active = 0; $("#active").disabled = !st.focus; load(true, "filter").then(() => focusTimeline()); };
  const f = $("#empty-focus");
  if (f) f.onclick = () => { st.focus = false; $("#focus").checked = false; $("#active").disabled = true; load(false, "filter").then(() => focusTimeline()); };
  const b = $("#empty-backlog");
  if (b) b.onclick = () => { st.walkAnchorLane = null; st.selBacklog = true; st.selected = null; st.selectedLane = null; renderPanel(); render(); saveCursor(); revealSelected(); focusTimeline(); };
  const h = $("#empty-hours");
  if (h) h.onclick = () => { const el = $("#hours"); const bigger = { 6: "24", 24: "72", 72: "168", 168: "168" }[String(st.hours)] || "24"; el.value = bigger; st.hours = Number(bigger); load(true, "filter").then(() => focusTimeline()); };
}

const TIER_LABEL = ["긴급·마감 임박", "기본", "미뤄도 됨"];
function tierBadge(d) {
  if (d.tier === undefined) return "";
  return `<span class="badge" title="criteria: ${esc((d.words || []).join(", "))}${d.tier_rule ? `\n규칙: ${esc(d.tier_rule)}` : ""}">등급 ${TIER_LABEL[d.tier]}</span>`;
}
function stateBadge(d) {
  return `<span class="badge badge-${d.state}">${d.state === "open" ? "◇" : d.state === "user" ? "●" : "○"} ${STATE_LABEL[d.state] || d.state}</span>`;
}

function decisionCard(d) {
  const p = d.payload || {};
  let actions = "";
  if (d.state === "open" && DISPLAY_ONLY.has(d.source)) {
    const f = panelFocus(d);
    actions = `<div class="section"><h3>처리</h3><p class="note">${d.source === "plan" ? "계획 미결 항목" : "wrapup 검토"}은 세션의 ${PANEL_LABEL[d.source]}에서 처리합니다. 아래 버튼이 그 패널을 창으로 엽니다.</p>
      <div class="opts">${f ? `<button class="opt go win-btn win-panel" data-win="${esc(d.session)}" data-focus="${esc(JSON.stringify(f))}">${PANEL_LABEL[f.pane]} 열기<span class="od">세션 ${esc(d.session)}의 ${PANEL_LABEL[f.pane]}을 크게 엽니다 (o)</span></button>` : ""}</div></div>`;
  } else if (d.state === "open" && approvalOpts(d).length) {
    const p = d.payload || {};
    const who = d.source === "kill" ? `요청: ${p.requester || "?"} → 대상: ${d.session}${p.target_role ? ` (${p.target_role})` : ""}`
      : d.source === "adopt" ? `요청: ${p.requester || "?"} → 대상: ${d.session}${p.target_role ? ` (${p.target_role})` : ""}${p.target_parent ? ` · 현재 부모: ${p.target_parent}` : " · 현재 부모 없음"}`
      : d.source === "spawn" ? `요청: ${d.session}${p.spec && (p.spec.name || p.spec.handle) ? ` → ${p.spec.name || p.spec.handle}` : ""}${p.spec && p.spec.workflow ? ` · ${p.spec.workflow}` : ""}`
      : `요청: ${d.session}`;
    actions = `<div class="section"><h3>응답 (${esc(SOURCE_LABEL[d.source] || d.source)})</h3><p class="note">${esc(who)}${p.deadline ? ` · 마감 ${esc(fmtTime(Date.parse(p.deadline), true))}` : " · 마감 없음"}</p>
      <div class="opts">${approvalOpts(d).map(([v, label, note, go]) => `<button class="opt${go ? " go" : ""}" data-appr="${esc(v)}" data-label="${esc(label)}">${esc(label)}<span class="od">${esc(note)}</span></button>`).join("")}</div><div id="confirm"></div></div>`;
  } else if (d.state === "open" && d.source === "gate") {
    const card = p.card || {};
    const kind = card.kind || p.gate_kind;
    let opts = [];
    // Colours follow the dashboard's gate strip and notice cards
    // (app.js termCflow2Answers, cf2LimitPresses): an ask's answers are green
    // except decline and reframe, a move's approve and a limit's extension are
    // green, a choice's options and stop/deny keep the plain face, and the
    // recommended answer gets the gold edge.
    if (kind === "ask" || kind === "choose") opts = (card.options || []).map((o) => { const v = o.name || String(o); return { v, d: o.description || "", rec: card.recommended === v, go: kind === "ask" && v !== "decline" && v !== "reframe" }; });
    else if (kind === "loop_limit" || kind === "visit_limit") opts = kind === "visit_limit" ? [{ v: "1", d: "한 번 더 방문 허용", go: true }, { v: "stop", d: "여기서 멈춤 (outcome fail)" }] : [{ v: "5", d: "5회 더", go: true }, { v: "15", d: "15회 더", go: true }, { v: "stop", d: "루프 멈춤 (outcome fail)" }];
    else if (kind === "move") opts = [{ v: "approve", d: `이동 승인: ${card.label || ""}`, go: true }, { v: "deny", d: "거절" }];
    actions = opts.length ? `<div class="section"><h3>응답 (${esc(kind)})</h3><div class="opts">${opts.map((o) => `<button class="opt${o.go ? " go" : ""}${o.rec ? " rec" : ""}" data-opt="${esc(o.v)}">${esc(o.v)}<span class="od">${esc(o.d)}</span></button>`).join("")}</div>
      <div class="section"><h3>이유 (선택, reframe는 필수)</h3><textarea id="reason"></textarea></div><div id="confirm"></div></div>`
      : `<div class="section"><h3>처리</h3><p class="note">'${esc(kind)}' 게이트는 세션의 run 패널에서 답합니다.</p><div class="opts">${panelFocus(d) ? `<button class="opt go win-btn win-panel" data-win="${esc(d.session)}" data-focus="${esc(JSON.stringify(panelFocus(d)))}">run 패널 열기<span class="od">세션 ${esc(d.session)}의 run 패널을 크게 엽니다 (o)</span></button>` : `<a href="${esc(st.view.dashboard)}" target="_blank" rel="noopener">대시보드 ↗</a>`}</div></div>`;
  } else if (d.state === "open" && d.source === "qa") {
    const opts = (p.options || []).map((o) => o.label);
    if (p.rediscuss && p.rediscuss.label) opts.push(p.rediscuss.label);
    actions = `<div class="section"><h3>답 (${p.multi ? "여러 개 선택" : "하나 선택"} · 메모)</h3><div class="opts">${opts.map((o) => `<button class="opt" data-choice="${esc(o)}">${esc(o)}</button>`).join("")}</div>
      <div class="section"><h3>메모</h3><textarea id="reason"></textarea></div><button id="send-qa" class="primary">보내기 전 확인</button><div id="confirm"></div></div>`;
  } else if (d.state === "open" && d.source === "thread") {
    actions = `<div class="section"><h3>처리</h3><p class="note">thread 보고는 읽을 글입니다(등급 미뤄도 됨). thread에 답하면 닫히고, 답할 것이 없으면 읽음으로 닫습니다. 읽음 표시는 타임라인 원장에만 기록되고 세션에는 전달되지 않습니다.</p>
      <button id="send-ack" class="primary">읽음 처리</button></div>`;
  } else if (d.state === "open" && d.source === "ask") {
    const t = p.ask_type;
    const opts = t === "approve" ? ["approve", "deny"] : t === "choice" ? (p.choices || []) : [];
    actions = `<div class="section"><h3>답 (${esc(t)})</h3><div class="opts">${opts.map((o) => `<button class="opt${t === "approve" && o === "approve" ? " go" : ""}" data-opt="${esc(o)}">${esc(o)}</button>`).join("")}</div>
      <div class="section"><h3>${t === "text" ? "답변 (필수)" : "메모 (선택)"}</h3><textarea id="reason"></textarea></div>${t === "text" ? `<button id="send-ask" class="primary">보내기 전 확인</button>` : ""}<div id="confirm"></div></div>`;
  }
  return `<div class="card-head"><span class="badge">${esc(SOURCE_LABEL[d.source] || d.source)}</span>${stateBadge(d)}${d.state === "open" ? tierBadge(d) : ""}${d.ignored ? `<span class="badge badge-ignored">무시됨</span>` : ""}</div>
    <div class="title">${esc(d.title)}</div>${facts(d)}
    ${threadRef(d) ? threadCtxBox(d.key, d.body) : d.body || d.body_more ? `<div class="body" id="dec-body">${!st.skipCache && bodyCache.has(d.key) ? bodyCache.get(d.key) : `${mdLite(d.body)}${d.body_more ? `<p class="note">…전문을 불러오는 중</p>` : ""}`}</div>` : ""}
    ${actions}
    ${ignoreBox(d)}
    <div id="result"></div>
    ${sessionTools(d.session, p.thread ? { thread: p.thread, title: p.thread_title } : null)}`;
}

/* An ignored decision keeps its place on the canvas and in the ←/→ walk and
   leaves the waiting one (user, th-e526d4 2026-11-15: 「무시하고 싶은 '결정'도
   쉬프트+화살표에 선택되지 않도록 ignore 버튼」, and 「전체 순회에는
   남겨줘」 m-25571392). Ignoring is about the waiting list; what happened
   stays where it happened. A new message in the same thread is a new decision
   with a new key, so it comes back on its own. */
function ignoreBox(d) {
  if (d.state !== "open") return "";
  return `<div class="section"><h3>대기 순회</h3><p class="note">${d.ignored
    ? "지금 무시되어 있습니다. Shift+←/→ 순회와 「대기 결정」 수에서 빠져 있고, 캔버스와 ←/→(전체 순회)에는 그대로 남아 있습니다."
    : "무시하면 Shift+←/→ 순회와 「대기 결정」 수에서 빠집니다. 캔버스와 ←/→(전체 순회)에는 그대로 남습니다."}</p>
    <button class="opt dim" id="toggle-ignore">${d.ignored ? "무시 해제" : "이 결정 무시"}</button></div>`;
}

function eventCard(ev) {
  const t = Date.parse(ev.t);
  return `<div class="card-head"><span class="badge">${esc(SOURCE_LABEL[ev.source] || ev.source)}</span></div>
    <div class="title">${esc(trunc(ev.title, 120))}</div>
    <dl class="facts"><dt>세션</dt><dd>${esc(ev.session)} ${winBtn(ev.session)} ${panelBtn(ev)}</dd><dt>시각</dt><dd>${fmtTime(t, true)}</dd></dl>
    ${threadRef(ev) ? threadCtxBox(ev.key, ev.excerpt) : `<div class="body" id="ev-body">${mdLite(ev.excerpt)}</div>`}<div id="result"></div>
    ${sessionTools(ev.session, ev.key.startsWith("tmsg:") || ev.key.startsWith("umsg:") ? { thread: ev.key.split(":")[1], title: ev.title } : null)}`;
}

/** The body line of a mark card: the span's pytest command, or a landing's
 * note. Pulled out of markCard so a test can read the one expression that
 * decides it without lifting a function that builds DOM (claunch-d4klf.1
 * review). `body` wins for both kinds -- the card's title line already
 * carries the title, so preferring it here would drop the command. */
function markBody(e) {
  return e.body || e.title || "";
}

function markCard(e) {
  const p = e.payload || {};
  const t = Date.parse(e.t);
  const isSpan = e.kind === "span";
  const end = isSpan ? (e.state === "open" || !e.t_close ? Date.parse(st.view.now) : Date.parse(e.t_close)) : null;
  const head = isSpan
    ? `${esc(p.cls || "")} 테스트 창 ${p.phase === "hold" ? "점유" : (p.queued ? "대기열" : "대기")}`
    : `착지 ${esc(LANDING_LABEL[p.status] || p.status || "")}`;
  // The card's own title line already prints the span's title (the `head`
  // above), so the body keeps `e.body` -- the pytest command. An earlier
  // version of this fix put the title first for spans and dropped that
  // command from every span card (claunch-d4klf.1 review). The reason goes
  // in a facts row instead, and only when there is one: `endLabel` returns
  // "" for a plain wait, for a timeout, and for every hold, so an
  // unconditional row would draw an empty <dd> on most cards.
  const endWhy = isSpan ? endLabel(p) : "";
  return `<div class="card-head"><span class="badge">${isSpan ? "테스트 창" : "leader 착지 큐"}</span>${isSpan && e.state === "open" ? `<span class="badge badge-open">진행 중</span>` : ""}</div>
    <div class="title">${head} · ${esc(isSpan ? (e.session || "(세션 없음)") : (p.issue || ""))}</div>
    <dl class="facts">
      <dt>세션</dt><dd>${esc(e.session || "–")} ${winBtn(e.session)}</dd>
      <dt>${isSpan ? "구간" : "시각"}</dt><dd>${fmtTime(t, true)}${isSpan ? ` ~ ${e.state === "open" || !e.t_close ? "지금" : fmtTime(end, true)} · ${fmtDur(end - t)}` : ""}</dd>
      ${isSpan && p.workers ? `<dt>워커</dt><dd>${p.workers}</dd>` : ""}
      ${isSpan && p.result ? `<dt>결과</dt><dd>${esc(p.result)}</dd>` : ""}
      ${endWhy ? `<dt>종료</dt><dd>${esc(endWhy)}</dd>` : ""}
      ${!isSpan && p.branch ? `<dt>브랜치</dt><dd>${esc(p.branch)}</dd>` : ""}
      ${!isSpan && p.pr_number ? `<dt>PR</dt><dd>${esc(String(p.pr_number))}${p.pr_url ? ` · <a href="${esc(p.pr_url)}" target="_blank" rel="noopener">링크 ↗</a>` : ""}</dd>` : ""}
      ${!isSpan && p.by ? `<dt>기록</dt><dd>${esc(p.by)}${p.principal ? ` (${esc(p.principal)})` : ""}</dd>` : ""}
      ${!isSpan && p.run ? `<dt>런</dt><dd>${esc(p.workflow || "")} · ${esc(p.scope || "")}</dd>` : ""}
    </dl>
    <div class="body">${mdLite(markBody(e))}</div><div id="result"></div>
    ${sessionTools(e.session)}`;
}

function laneCard(laneId) {
  const l = laneLabel(laneId);
  if (!l) return "";
  const decs = st.layout.decisions.filter((d) => d.lane === laneId);
  return `<div class="card-head"><span class="badge">${l.kind === "issue" ? "beads 이슈" : "세션"}</span>${l.status ? `<span class="badge">${esc(l.status)}</span>` : ""}</div>
    <div class="title">${esc(l.ref)} · ${esc(l.title)}</div>
    <dl class="facts"><dt>밴드</dt><dd>${esc(l.band)}</dd><dt>세션</dt><dd>${l.sessions.length ? l.sessions.map((n) => `${esc(n)} ${winBtn(n)}`).join(" ") : "–"}</dd>
    <dt>결정</dt><dd>대기 ${decs.filter((d) => d.state === "open").length} · 구간 안 ${decs.length}</dd>
    ${l.members && l.members.length ? `<dt>묶인 이슈</dt><dd>같은 세션이 함께 다루는 이슈 ${l.members.length}개<ul class="members">${l.members.map((m) => `<li>${esc(m.id)}${m.status ? ` (${esc(m.status)})` : ""} · ${esc(trunc(m.title, 60))}</li>`).join("")}</ul></dd>` : ""}</dl>
    <div id="result"></div>${sessionTools(l.sessions[l.sessions.length - 1])}`;
}

function sessionTools(session, thread) {
  if (!session) return "";
  return `${thread ? `<div class="section"><h3>thread 답장 · ${esc(trunc(thread.title || thread.thread, 50))}</h3><textarea id="thread-text" placeholder="이 thread에 사용자로 답장합니다"></textarea><button id="send-thread" data-thread="${esc(thread.thread)}">보내기 전 확인</button></div>` : ""}
    <div class="section"><h3>세션 ${esc(session)}에 텍스트 입력</h3><textarea id="input-text" placeholder="세션 터미널에 사용자 입력으로 전달됩니다"></textarea><button id="send-input" data-session="${esc(session)}">보내기 전 확인</button></div>
    <div id="confirm2"></div>
    <div class="section ctx"><div id="ctx" class="${ctxFoldClass()}">${(!st.skipCache && ctxCache.get(session)) || `<span class="note">세션 맥락 불러오는 중…</span>`}</div></div>
    <div class="section"><h3>세션 ${esc(session)}의 최근 보고 (사용자에게 보낸 글, 오래된 것부터)</h3><div class="feed" id="feed">${(!st.skipCache && feedCache.get(session)) || `<span class="note">불러오는 중…</span>`}</div></div>`;
}

const bodyCache = new Map(), feedCache = new Map(), ctxCache = new Map();

/* ---------- thread context (th-4c735a 2026-11-10) ----------
   A thread message (a report, a thread report decision, an ask) is shown
   with the messages around it: THREAD_BEFORE before and THREAD_AFTER after,
   from the thread as the daemon has it now. The message itself is the
   highlighted one, at full length; the others are context, dimmed and cut. */
const THREAD_BEFORE = 3, THREAD_AFTER = 2, THREAD_TTL = 15000;
const threadDocs = new Map();   // tid -> {at, doc}
const threadCtxCache = new Map();   // item key -> rendered html
function threadRef(x) {
  const m = /^(?:tmsg|umsg|ask):(th-[^:]+):(\d+)/.exec(x.key || "");
  if (m) return { tid: m[1], seq: Number(m[2]) };
  const p = x.payload || {};
  if (x.source === "thread" && p.thread && p.seq != null) return { tid: p.thread, seq: Number(p.seq) };
  return null;
}
function threadCtxBox(key, fallback) {
  const html = (!st.skipCache && threadCtxCache.get(key)) || `<div class="tmsg tmsg-focus">${mdLite(fallback || "")}</div><p class="note">앞뒤 메시지를 불러오는 중…</p>`;
  return `<div class="section"><h3>thread 맥락 <span class="note">앞 ${THREAD_BEFORE} · 뒤 ${THREAD_AFTER}개, 강조한 글이 이 항목</span></h3><div class="tctx" id="tctx">${html}</div></div>`;
}
async function loadThreadCtx(x, retried) {
  const ref = threadRef(x);
  if (!ref) return;
  const now = Date.now();
  let hit = threadDocs.get(ref.tid);
  const cached = !!hit && now - hit.at <= THREAD_TTL;
  if (!cached) {
    hit = null;
    // the daemon pages a thread from its start (500 a page); read on until
    // the page past the item's neighbours, a few pages at most
    const all = [];
    let after = 0;
    try {
      for (let page = 0; page < 8; page++) {
        const doc = await getJSON(`${API}thread/${encodeURIComponent(ref.tid)}${after ? `?after=${after}` : ""}`);
        all.push(...(doc.messages || []));
        if (!doc.more || !all.length) { hit = { at: now, doc: { ...doc, messages: all } }; break; }
        after = Number(all[all.length - 1].seq);
        if (after > ref.seq && all.filter((m) => Number(m.seq) > ref.seq).length > THREAD_AFTER) { hit = { at: now, doc: { ...doc, messages: all } }; break; }
      }
    } catch { return; }
    if (!hit) return;
    threadDocs.set(ref.tid, hit);
  }
  const msgs = (hit.doc.messages || []).filter((m) => m.kind === "message" || m.kind === "ask");
  const i = msgs.findIndex((m) => Number(m.seq) === ref.seq);
  if (i < 0) {
    // a cached read that stops short of this item: read the thread again once
    if (cached && !retried) { threadDocs.delete(ref.tid); return loadThreadCtx(x, true); }
    return;
  }
  const win = msgs.slice(Math.max(0, i - THREAD_BEFORE), i + THREAD_AFTER + 1);
  const owner = hit.doc.session || (hit.doc.thread && hit.doc.thread.session) || "";
  const html = win.map((m) => {
    const focus = Number(m.seq) === ref.seq;
    const who = m.author === "user" ? "사용자" : (m.author === "agent" ? (owner || "에이전트") : m.author || "");
    const body = focus ? m.body || "" : trunc((m.body || "").replace(/\s+/g, " "), 240);
    return `<div class="tmsg ${focus ? "tmsg-focus" : "tmsg-ctx"} tmsg-${m.author === "user" ? "user" : "agent"}"><div class="tmsg-head"><b>${esc(who)}</b>${m.kind === "ask" ? ` <span class="badge">ask</span>` : ""} <span class="note">${m.at ? fmtTime(Date.parse(m.at), true) : ""} · #${esc(m.seq)}</span></div>${mdLite(body)}</div>`;
  }).join("") + (i + THREAD_AFTER + 1 < msgs.length ? `<p class="note">뒤로 ${msgs.length - (i + THREAD_AFTER + 1)}개 더</p>` : "");
  threadCtxCache.set(x.key, html);
  const el = $("#tctx");
  if (el && st.selected === x.key && el.innerHTML !== html) el.innerHTML = html;
}
async function loadBody(d) {
  if (!d.body_more) return;
  if (bodyCache.has(d.key)) { const el = $("#dec-body"); if (el && st.selected === d.key && el.dataset.full !== "1") { el.innerHTML = bodyCache.get(d.key); el.dataset.full = "1"; } return; }
  let full;
  try { full = await getJSON(`${API}event/${encodeURIComponent(d.key)}`); } catch { return; }
  const html = full.body ? mdLite(full.body) : `<p class="note">본문 없음</p>`;
  bodyCache.set(d.key, html);
  const el = $("#dec-body");
  if (el && st.selected === d.key) { el.innerHTML = html; el.dataset.full = "1"; }
}

let feedFor = null;
async function loadFeed(session) {
  if (!session) return;
  feedFor = session;
  let d;
  try { d = await getJSON(`${API}session/${encodeURIComponent(session)}`); } catch { return; }
  if (feedFor !== session) return;
  const el = $("#feed");
  if (!el) return;
  const items = d.events.filter((e) => e.kind !== "life").slice(-25);
  const html = items.length ? items.map((e) => `<div class="feed-item ${e.kind === "user" ? "user" : e.kind === "decision" ? "decision" : ""}">
    <div class="ft">${fmtTime(Date.parse(e.t), true)} · ${esc(SOURCE_LABEL[e.source] || e.source)}${e.kind === "decision" ? ` · ${esc(STATE_LABEL[e.state] || "")}` : ""}</div>
    <div class="fb">${esc(trunc(e.body || e.title, 600))}</div></div>`).join("") : `<span class="note">원장에 이 세션의 보고가 아직 없습니다.</span>`;
  const first = !el.querySelector(".feed-item") && !el.dataset.filled;
  if (feedCache.get(session) === html && !first) return; // same content: leave the DOM and its scroll alone
  feedCache.set(session, html);
  const atEnd = el.scrollHeight - el.scrollTop - el.clientHeight < 8;
  const top = el.scrollTop;
  el.innerHTML = html;
  el.dataset.filled = "1";
  el.scrollTop = first || atEnd ? el.scrollHeight : top; // newest is at the bottom; follow it only if already there
}

let ctxFor = null;
// fold state of the context block, kept across selections and refreshes;
// applied as classes on #ctx so the cached HTML never changes with it
const ctxFold = { brief: false, task: false };
function ctxFoldClass() { return `${ctxFold.brief ? "brief-open" : ""} ${ctxFold.task ? "task-open" : ""}`.trim(); }
document.addEventListener("click", (e) => {
  const f = e.target.closest && e.target.closest("#ctx [data-fold]");
  if (!f) return;
  if (f.classList.contains("ctx-task") && window.getSelection && String(window.getSelection()).length) return; // selecting text
  ctxFold[f.dataset.fold] = !ctxFold[f.dataset.fold];
  const el = $("#ctx");
  if (el) el.className = ctxFoldClass();
});
const CTX_FIELDS = [["one-line-job-description", "한 줄 요약"], ["goal", "목표"], ["now", "지금"], ["progress", "진행"], ["state", "상태"]];
async function loadContext(session) {
  if (!session) return;
  ctxFor = session;
  let c;
  try { c = await getJSON(`${API}session/${encodeURIComponent(session)}/context`); } catch { return; }
  if (ctxFor !== session) return;
  const b = c.briefing || {};
  const brief = CTX_FIELDS.filter(([k]) => b[k]).map(([k, label]) => `<dt>${label}</dt><dd>${esc(b[k])}</dd>`).join("");
  // Folded by default so the decision body stays near the top (th-4c735a):
  // briefing folds to its one-line summary, the opening task to three lines.
  const oneLine = b["one-line-job-description"] || b.goal || b.now || "";
  const html = `<div class="ctx-part ctx-brief"><button class="ctx-h" data-fold="brief" title="briefing 펼치기/접기">briefing${c.briefing_at ? ` · ${fmtTime(Date.parse(c.briefing_at), true)}` : ""}</button>
      ${brief ? `<div class="ctx-one">${esc(oneLine)}</div><dl class="facts ctx-full">${brief}</dl>` : `<p class="note">briefing 없음${c.briefing_error ? ` (${esc(c.briefing_error)})` : ""}</p>`}</div>
    <div class="ctx-part ctx-taskp"><button class="ctx-h" data-fold="task" title="opening task 펼치기/접기">opening task${c.opening_at ? ` · ${fmtTime(Date.parse(c.opening_at), true)} 세션 생성` : ""}${c.task_source === "opening" ? " · 기록된 opening에서 추출" : ""}</button>
      ${c.task ? `<div class="ctx-task" data-fold="task">${esc(c.task)}</div>` : `<p class="note">opening task 없음</p>`}</div>`;
  const prev = ctxCache.get(session);
  ctxCache.set(session, html);
  const el = $("#ctx");
  if (!el) return;
  // what the block shows now: set by this function, or painted from the cache with the panel
  const shown = el.dataset.html !== undefined ? el.dataset.html : (el.querySelector(".ctx-part") ? prev : undefined);
  if (shown !== html) { el.innerHTML = html; el.dataset.html = html; }
}

function confirmBox(target, what, run) {
  const box = $(target);
  box.innerHTML = `<div class="confirm"><b>이 내용을 보냅니다</b><div class="what">${esc(what)}</div>
    <div class="row"><button class="primary" id="c-go">보내기</button><button id="c-cancel">취소</button></div></div>`;
  $("#c-cancel").onclick = () => { box.innerHTML = ""; focusTimeline(); };
  $("#c-go").onclick = async () => {
    $("#c-go").disabled = true;
    const res = await run();
    box.innerHTML = "";
    focusTimeline();
    const r = $("#result") || box;
    if (res.ok) {
      r.className = "result ok";
      r.textContent = `전송됨 (${res.command}, 기록 #${res.seq}). 원장을 다시 읽는 중…`;
    } else {
      r.className = "result bad";
      r.textContent = `실패: ${res.error || JSON.stringify(res.response)}`;
    }
    loadCmdLog();
    setTimeout(() => load(false).then(() => { if (res.ok && res.decision) advanceAfter(res.decision); }), 600);
  };
}

async function sendCmd(name, body) {
  try {
    const send = () => fetch(`${API}cmd/${name}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    let r = await send();
    // 401 is refused before any handler runs, so sending again cannot answer twice
    if (r.status === 401 && await relogin()) r = await send();
    const d = await r.json().catch(() => ({}));
    return { ...d, ok: r.ok && d.ok !== false };
  } catch (e) { return { ok: false, error: String(e) }; }
}

function advanceAfter(key) {
  // the answered decision left the waiting list: the walk moves to the next
  // waiting one after it, else the one before it, else the backlog block
  if (st.selBacklog) return;
  const answered = (st.view.decisions || []).find((d) => d.key === key);
  const t = answered ? Date.parse(answered.t) : -Infinity;
  const { backlog, inside } = walkList(true);
  const pick = inside.find((d) => Date.parse(d.t) > t) || inside[inside.length - 1] || null;
  if (pick) selectStop({ k: "dec", d: pick });
  else if (backlog.length) selectStop({ k: "backlog" });
  else selectStop(null);
}

function wireDecision(d) {
  const p = d.payload || {};
  const reason = () => ($("#reason") || {}).value || "";
  if (d.source === "gate") document.querySelectorAll(".opt[data-opt]").forEach((b) => b.onclick = () => {
    const opt = b.dataset.opt;
    confirmBox("#confirm", `대상: 세션 ${d.session} · 게이트 ${d.title}\n응답: ${opt}${reason() ? `\n이유: ${reason()}` : ""}`,
      async () => ({ ...(await sendCmd("gate.answer", { key: d.key, option: opt, reason: reason() })), decision: d.key }));
  });
  if (d.source === "ask") {
    document.querySelectorAll(".opt[data-opt]").forEach((b) => b.onclick = () => {
      const opt = b.dataset.opt;
      confirmBox("#confirm", `대상: 세션 ${d.session} · ${p.thread_title || p.thread} 질문\n응답: ${opt}${reason() ? `\n메모: ${reason()}` : ""}`,
        async () => ({ ...(await sendCmd("ask.answer", { key: d.key, decision: opt, text: reason() })), decision: d.key }));
    });
    const s = $("#send-ask");
    if (s) s.onclick = () => confirmBox("#confirm", `대상: 세션 ${d.session} · ${p.thread_title || p.thread} 질문\n답변: ${reason()}`,
      async () => ({ ...(await sendCmd("ask.answer", { key: d.key, text: reason() })), decision: d.key }));
  }
  if (approvalOpts(d).length) document.querySelectorAll(".opt[data-appr]").forEach((b) => b.onclick = () => {
    const v = b.dataset.appr;
    confirmBox("#confirm", `대상: ${d.title}\n응답: ${b.dataset.label}`,
      async () => ({ ...(await sendCmd(`${d.source}.answer`, { key: d.key, decision: v })), decision: d.key }));
  });
  if (d.source === "thread") {
    const a = $("#send-ack");
    if (a) a.onclick = async () => {
      a.disabled = true;
      const res = await sendCmd("thread.ack", { key: d.key });
      $("#result").innerHTML = res.ok ? `<p class="note">읽음으로 닫았습니다(타임라인 원장에만 기록).</p>` : `<p class="note err">실패: ${esc(res.error || "")}</p>`;
      if (res.ok) { await load(false); advanceAfter(d.key); } else a.disabled = false;
    };
  }
  if (d.source === "qa") {
    const picked = new Set();
    document.querySelectorAll(".opt[data-choice]").forEach((b) => b.onclick = () => {
      const c = b.dataset.choice;
      if (!p.multi) { picked.clear(); document.querySelectorAll(".opt[data-choice]").forEach((x) => x.classList.remove("picked")); }
      if (picked.has(c)) { picked.delete(c); b.classList.remove("picked"); } else { picked.add(c); b.classList.add("picked"); }
    });
    $("#send-qa").onclick = () => confirmBox("#confirm", `대상: 세션 ${d.session} · QA ${p.id}\n선택: ${[...picked].join(", ") || "(없음)"}\n메모: ${reason() || "(없음)"}`,
      async () => ({ ...(await sendCmd("qa.answer", { key: d.key, choices: [...picked], text: reason() })), decision: d.key }));
  }
  const ig = $("#toggle-ignore");
  if (ig) ig.onclick = async () => {
    ig.disabled = true;
    const res = await sendCmd("decision.ignore", { key: d.key, ignored: !d.ignored });
    if (res.ok) { await load(false); return; }
    ig.disabled = false;
    const r = $("#result");
    if (r) { r.className = "result bad"; r.textContent = `실패: ${res.error || JSON.stringify(res.response)}`; }
  };
  wireSession(d.session);
}

function wireSession(session) {
  const ti = $("#send-thread");
  if (ti) ti.onclick = () => {
    const text = $("#thread-text").value.trim();
    if (!text) return;
    confirmBox("#confirm2", `대상: thread ${ti.dataset.thread} (세션 ${session})\n내용:\n${text}`,
      () => sendCmd("thread.reply", { thread: ti.dataset.thread, text }));
  };
  const si = $("#send-input");
  if (si) si.onclick = () => {
    const text = $("#input-text").value.trim();
    if (!text) return;
    confirmBox("#confirm2", `대상: 세션 ${si.dataset.session} 터미널 (사용자 입력으로 전달)\n내용:\n${text}`,
      () => sendCmd("session.input", { session: si.dataset.session, text }));
  };
}

async function loadCmdLog() {
  try {
    const d = await getJSON(API + "commands");
    $("#cmdlog").innerHTML = d.commands.length ? d.commands.map((c) => `<div class="cmd-row"><span class="${c.ok ? "ok" : "bad"}">${c.ok ? "성공" : "실패"}</span> #${c.seq} ${esc(c.command)} → ${esc(c.target)} · ${fmtTime(Date.parse(c.at + (c.at.endsWith("Z") ? "" : "Z")), true)}<br><span class="note">${esc(trunc(c.body, 160))}</span></div>`).join("") : `<div class="note">아직 보낸 명령이 없습니다.</div>`;
  } catch { /* ignore */ }
}

/* ---------- interaction ---------- */
function eventAt(target) {
  const g = target.closest("[data-dec],[data-ev],[data-bundle],[data-backlog],[data-folded],[data-lane],[data-land],[data-span]");
  return g;
}

/* A click on the canvas picks a decision, an event, a landing, a span or a
   whole lane by writing the selection straight into the state. That is a
   selection made outside the arrows, so it drops the walk's pinned anchor
   (`st.walkAnchorLane`) exactly as a goto or a restored cursor does: the next
   arrow measures from what was clicked. It is lifted out of the handler and
   measured by tests/timeline_walk.test.mjs, because a click is the most
   common way into this page and the browser harness picks that way. */
function pickOnCanvas(g) {
  st.walkAnchorLane = null;
  st.selBacklog = false;
  st.hidden = false;
  if (g.dataset.dec) {
    st.selected = g.dataset.dec;
    const d = st.layout.decisions.find((x) => x.key === st.selected);
    st.selectedLane = d && d.lane;
    const oi = st.layout.open.findIndex((x) => x.key === st.selected);
    if (oi >= 0) st.cursorIdx = oi;
  } else if (g.dataset.ev) {
    st.selected = g.dataset.ev;
    const ev = st.view.events.find((x) => x.key === st.selected);
    st.selectedLane = ev && ev.lane;
  } else if (g.dataset.land) {
    // a landing transition and a window span are not decisions: selecting one
    // shows its lane's detail, the way a report does
    st.selected = g.dataset.land;
    const e = (st.view.landings || []).find((x) => x.key === st.selected);
    st.selectedLane = e && e.lane;
  } else if (g.dataset.span) {
    st.selected = g.dataset.span;
    const e = (st.view.spans || []).find((x) => x.key === st.selected);
    st.selectedLane = e && e.lane;
  } else if (g.dataset.lane) {
    st.selected = null; st.selectedLane = g.dataset.lane;
  }
}

svg.addEventListener("click", (e) => {
  if (st.drag && st.drag.moved) return;
  const g = eventAt(e.target);
  if (!g) return;
  if (g.dataset.bundle) { st.expanded.add(g.dataset.bundle); render(); return; }
  if (g.dataset.backlog) { selectStop({ k: "backlog" }); focusTimeline(true); return; }
  if (g.dataset.folded) { st.showFolded = true; $("#cap").value = "all"; computeLayout(); renderStatus(); render(); return; }
  pickOnCanvas(g);
  renderPanel(); render();
  saveCursor();
  focusTimeline(true);  // a click on the canvas leaves focus on the page itself
});

svg.addEventListener("mousemove", (e) => {
  if (st.drag) {
    const dx = e.clientX - st.drag.x;
    if (Math.abs(dx) > 3) st.drag.moved = true;
    const msPerPx = (st.t1 - st.t0) / (st.width - GUTTER);
    st.t0 = st.drag.t0 - dx * msPerPx; st.t1 = st.drag.t1 - dx * msPerPx;
    render(); return;
  }
  const g = eventAt(e.target);
  if (!g || g.dataset.lane) { tip.hidden = true; return; }
  let html = "";
  if (g.dataset.dec) {
    const d = st.layout.decisions.find((x) => x.key === g.dataset.dec);
    if (d) {
      const t = Date.parse(d.t);
      const end = d.state === "open" ? Date.parse(st.view.now) : d.t_close ? Date.parse(d.t_close) : t;
      html = `<b>${esc(SOURCE_LABEL[d.source] || d.source)} · ${esc(STATE_LABEL[d.state])}</b>\n${esc(trunc(d.title, 140))}\n세션 ${esc(d.session)} · 발생 ${fmtTime(t, true)}\n${d.state === "open" ? "대기" : "처리까지"} ${fmtDur(end - t)}${d.state !== "open" ? ` · ${esc(d.closer || "")}` : ""}`;
    }
  } else if (g.dataset.ev) {
    const ev = st.view.events.find((x) => x.key === g.dataset.ev);
    if (ev) html = `<b>${esc(SOURCE_LABEL[ev.source] || ev.source)}</b> · ${esc(ev.session)} · ${fmtTime(Date.parse(ev.t), true)}\n${esc(trunc(ev.excerpt || ev.title, 260))}`;
  } else if (g.dataset.land) {
    const e = (st.view.landings || []).find((x) => x.key === g.dataset.land);
    if (e) {
      const p = e.payload || {};
      html = `<b>착지 ${esc(LANDING_LABEL[p.status] || p.status || "")}</b> · ${esc(p.issue || "")} · ${fmtTime(Date.parse(e.t), true)}`
        + `${p.branch ? `\n브랜치 ${esc(p.branch)}` : ""}${p.pr_number ? ` · PR #${p.pr_number}` : ""}`
        + `${p.note ? `\n${esc(trunc(p.note, 200))}` : ""}`
        + `\n세션 ${esc(e.session)}${p.by ? ` · 기록 ${esc(p.by)}` : ""}`;
    }
  } else if (g.dataset.span) {
    const s = (st.view.spans || []).find((x) => x.key === g.dataset.span);
    if (s) {
      const p = s.payload || {};
      const end = s.state === "open" || !s.t_close ? Date.parse(st.view.now) : Date.parse(s.t_close);
      html = `<b>${esc(p.cls || "")} 테스트 창 ${p.phase === "hold" ? "점유" : (p.queued ? "대기열" : "대기")}</b>`
        + `${s.state === "open" ? " · 진행 중" : ""}`
        + `${p.gave_up ? " · 포기" : (endLabel(p) ? ` · ${esc(endLabel(p))}` : "")}\n`
        + `${esc(trunc(s.body || "", 160))}\n`
        + `세션 ${esc(s.session || "(세션 없음)")} · ${fmtTime(Date.parse(s.t), true)} ~ ${s.state === "open" || !s.t_close ? "지금" : fmtTime(end, true)}\n`
        + `${fmtDur(end - Date.parse(s.t))}${p.workers ? ` · 워커 ${p.workers}` : ""}${p.result ? ` · 결과 ${esc(p.result)}` : ""}`;
    }
  } else if (g.dataset.folded) {
    const fl = st.layout.folded;
    const rules = [...new Set(fl.map((d) => d.tier_rule).filter(Boolean))];
    html = `메인 줄 표시 한도(${st.cap}건)를 넘어 접은 대기 결정 ${fl.length}건\n정렬: 등급(긴급·마감 임박 → 기본 → 미뤄도 됨) 다음 오래된 순\n미뤄도 됨: ${fl.filter((d) => d.tier === 2).length}건${rules.length ? `\n규칙: ${rules.join(" / ")}` : ""}\n누르면 모두 펼칩니다`;
  } else if (g.dataset.backlog) {
    const b = st.mainPos.find((p) => p.kind === "backlog");
    if (b) {
      const ex = b.items.filter((d) => (st.view.sessions[d.session] || {}).status === "exited").length;
      html = `표시 기간(${st.hours}시간) 이전에 시작해 아직 대기 중인 결정 ${b.items.length}건\n가장 오래된 것: ${fmtTime(Date.parse(b.items[0].t), true)}\n종료된 세션의 결정 ${ex}건 · 실행 중 세션 ${b.items.length - ex}건\n누르면 이 블록이 선택되고, 패널에 결정 목록이 열립니다`;
    }
  } else if (g.dataset.bundle) {
    const b = st.mainPos.find((p) => p.id === g.dataset.bundle && p.kind === "bundle");
    if (b) html = `${b.items.length}건 묶음 · 대기 ${b.items.filter((d) => d.state === "open").length}건\n${fmtTime(Date.parse(b.items[0].t), true)} ~ ${fmtTime(Date.parse(b.items[b.items.length - 1].t), true)}\n누르면 펼칩니다`;
  }
  if (!html) { tip.hidden = true; return; }
  tip.innerHTML = html;
  tip.hidden = false;
  const r = svg.getBoundingClientRect();
  let x = e.clientX - r.left + 14, y = e.clientY - r.top + 14;
  if (x + 380 > r.width) x = e.clientX - r.left - 390;
  tip.style.left = `${Math.max(4, x)}px`; tip.style.top = `${y}px`;
});
svg.addEventListener("mouseleave", () => { tip.hidden = true; });
svg.addEventListener("mousedown", (e) => { st.glideTok = (st.glideTok || 0) + 1;
  if (e.button !== 0 || e.offsetX < GUTTER) return;
  st.drag = { x: e.clientX, t0: st.t0, t1: st.t1, moved: false };
  svg.classList.add("dragging");
});
window.addEventListener("mouseup", () => {
  if (!st.drag) return;
  const moved = st.drag.moved;
  svg.classList.remove("dragging");
  setTimeout(() => { st.drag = null; }, moved ? 0 : 0);
  if (!moved) st.drag = null;
});
svg.addEventListener("wheel", (e) => { st.glideTok = (st.glideTok || 0) + 1;
  e.preventDefault();
  if (e.ctrlKey || e.metaKey) {
    const r = svg.getBoundingClientRect();
    const x = Math.max(GUTTER, e.clientX - r.left);
    const t = tOf(x);
    const k = Math.exp(e.deltaY * 0.0015);
    const minSpan = 10 * 60e3, maxSpan = 15 * 864e5;
    const span = Math.max(minSpan, Math.min(maxSpan, (st.t1 - st.t0) * k));
    const f = (t - st.t0) / (st.t1 - st.t0);
    st.t0 = t - f * span; st.t1 = st.t0 + span;
  } else if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
    const msPerPx = (st.t1 - st.t0) / (st.width - GUTTER);
    const d = (e.shiftKey ? e.deltaY : e.deltaX) * msPerPx;
    st.t0 += d; st.t1 += d;
  } else {
    st.scrollY += e.deltaY;
  }
  render();
}, { passive: false });

// the ◀ ▶ buttons are the waiting-decision walk (Shift+←/→)
$("#prev").onclick = () => { moveCursor(-1, true); focusTimeline(); };
$("#next").onclick = () => { moveCursor(1, true); focusTimeline(); };
$("#chip-open").onclick = () => { selectStop(walkStops(true)[0] || null); focusTimeline(); };
$("#fit").onclick = () => { fitWindow(); render(); focusTimeline(); };
$("#hours").onchange = (e) => { st.hours = Number(e.target.value); load(true, "filter").then(() => focusTimeline()); };
$("#focus").onchange = (e) => { st.focus = e.target.checked; $("#active").disabled = !st.focus; load(false, "filter").then(() => focusTimeline()); };
$("#group").onchange = (e) => { st.group = e.target.value; load(false, "filter").then(() => focusTimeline()); };
$("#active").onchange = (e) => { st.active = Number(e.target.value); load(false, "filter").then(() => focusTimeline()); };
$("#cap").onchange = (e) => { const v = e.target.value; st.showFolded = v === "all"; if (v !== "all") st.cap = Number(v); computeLayout(); renderStatus(); render(); focusTimeline(); };
for (const k of ["project", "mesh", "reports", "window", "landing"]) { const el = $(`#ov-${k}`); if (el) el.onchange = (e) => { st.ov[k] = e.target.checked; render(); focusTimeline(); }; }
window.addEventListener("resize", () => render());
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && st.win) { closeWin(); return; }
  if (e.target instanceof Element && e.target.closest("textarea,input,select")) return;
  if ((e.key === "o" || e.key === "O") && !st.win) {
    // o: the selected item's panel (QA, thread, run …) when it has one, else the session; Shift+O: the session
    if (st.selBacklog) return;   // the block is not a session; its rows move the selection
    const d = st.layout.decisions.find((x) => x.key === st.selected) || (st.view.events || []).find((x) => x.key === st.selected);
    const l = st.selectedLane && laneLabel(st.selectedLane);
    const n = d ? d.session : l && l.sessions[l.sessions.length - 1];
    if (n) openWin(n, e.key === "o" ? panelFocus(d) : null);
    return;
  }
  if (e.key === "j" || e.key === "J" || e.key === "ArrowRight") { e.preventDefault(); moveCursor(1, e.shiftKey); }
  if (e.key === "k" || e.key === "K" || e.key === "ArrowLeft") { e.preventDefault(); moveCursor(-1, e.shiftKey); }
});

load(true).then(() => { loadCmdLog(); poll(); });

/* ---------- session window (th-4c735a 2026-11-10) ----------
   The dashboard's own session page (#/s/<name>: header buttons, terminal,
   bottom/right panes, input form) in an iframe over the timeline. Nothing is
   re-implemented: the frame is the dashboard, with the dashboard's auth.
   The timeline is served by the daemon (/timeline/, claunch-al7b9.3), so the
   frame is on the same origin and its left session rail is hidden by a style
   injected into it; a cross-origin dashboard address (the code keeps the
   path) shows the page as it is and the window says so.
   Closing: Escape, a click outside the window, or ✕. Escape typed inside the
   frame closes only when the key is not going to the terminal or a text
   field there, because Escape in the terminal is the session's interrupt. */
function winBtn(session) {
  if (!session) return "";
  return `<button class="win-btn" data-win="${esc(session)}" title="세션 ${esc(session)}을 창으로 엽니다 (Shift+O)">창으로 열기</button>`;
}

/* What a decision or event opens as a panel: the session page with that
   pane enlarged and the item focused. */
const PANEL_LABEL = { qa: "QA 패널", threads: "thread 패널", run: "run 패널", wrapup: "wrapup 패널", plan: "plan 패널" };
function panelFocus(x) {
  if (!x || !x.session) return null;
  const p = x.payload || {};
  if (x.source === "qa" && p.id) return { pane: "qa", qid: p.id };
  if (x.source === "ask" && p.thread) return { pane: "threads", tid: p.thread };
  const tm = /^(?:tmsg|umsg):(th-[^:]+)/.exec(x.key || "");
  if (tm) return { pane: "threads", tid: tm[1] };
  if (x.source === "gate" && p.cwd) return { pane: "run", wf: `${p.scope || "default"}|${p.cwd}` };
  if (x.source === "wrapup") return { pane: "wrapup" };
  if (x.source === "plan") return { pane: "plan" };
  return null;
}
function panelBtn(x) {
  const f = panelFocus(x);
  if (!f) return "";
  return `<button class="win-btn win-panel" data-win="${esc(x.session)}" data-focus="${esc(JSON.stringify(f))}" title="세션 페이지에서 ${PANEL_LABEL[f.pane]}을 크게 열고 이 항목으로 이동합니다 (o)">${PANEL_LABEL[f.pane]} 열기</button>`;
}
function dashBase() { return st.view.dashboard.replace(/#.*$/, ""); }
function dashUrl(session) { return `${dashBase()}#/s/${encodeURIComponent(session)}`; }
function sameOrigin() {
  try { return new URL(dashBase(), location.href).origin === location.origin; } catch { return false; }
}
/* Where the frame goes. Same origin: always the session page, the pane is
   opened from inside. Cross-origin nothing inside can be driven, so the
   dashboard's own standalone page is used where one exists (the thread page,
   the run page); QA has none and stays on the session page. */
function frameUrl(session, focus) {
  if (!focus || sameOrigin()) return dashUrl(session);
  if (focus.pane === "threads") return `${dashBase()}#/threads/tree/${encodeURIComponent(focus.tid)}`;
  if (focus.pane === "run") return `${dashBase()}#/wf/${encodeURIComponent(focus.wf)}`;
  return dashUrl(session);
}
function expandUrl(session, focus) {
  if (focus && focus.pane === "run") return `${dashBase()}#/wf/${encodeURIComponent(focus.wf)}`;
  return dashUrl(session);
}
// #notices: the dashboard's floating notice cards are about every session and
// would cover this one; the timeline itself is where those decisions are shown.
// #session-tabs: the dashboard's recent/pinned session tab strip (th-4c735a).
const FRAME_STYLE = `#sidebar, #rail-split, #mobile-top, #mobile-bottom, #mobile-tabs, #notices, #session-tabs { display: none !important; }
#main { width: 100% !important; }`;

/* The dashboard keeps each session's pane layout in its localStorage, which
   this frame shares with the person's own dashboard tabs. A panel opened here
   writes that layout, so closing the window writes the previous one back.
   「확대」 leaves it as opened, since that is the view being expanded into. */
/* The dashboard's per-browser state this frame touches, by its storage keys
   (app.js: BASE is the dashboard's path): the session tab strip, which every
   visit to #/s/<name> appends to, and each session's pane layout. Both are
   read before the frame loads and written back when the window closes, so a
   look through the window leaves the person's dashboard tabs as they were.
   The layout is also written BEFORE the frame loads when a panel is asked
   for: the page then boots with the panel already open and enlarged, instead
   of drawing the session first and switching after. */
function dashKeys() {
  const path = new URL(dashBase(), location.href).pathname.replace(/[^/]*$/, "");
  return { tabs: `claunch_session_tabs:${path}`, lay: `claunch_sesslayout:${path}` };
}
function readJSON(k, dflt) { try { return JSON.parse(localStorage.getItem(k) || "null") ?? dflt; } catch { return dflt; } }
function snapshotDash(session) {
  try {
    const k = dashKeys();
    const lay = readJSON(k.lay, {});
    return { k, tabs: localStorage.getItem(k.tabs), session, hadLay: Object.prototype.hasOwnProperty.call(lay, session), lay: lay[session] };
  } catch { return null; }
}
function restoreDash(snap) {
  if (!snap) return;
  try {
    if (snap.tabs === null) localStorage.removeItem(snap.k.tabs); else localStorage.setItem(snap.k.tabs, snap.tabs);
    const lay = readJSON(snap.k.lay, {});
    if (snap.hadLay) lay[snap.session] = snap.lay; else delete lay[snap.session];
    localStorage.setItem(snap.k.lay, JSON.stringify(lay));
  } catch { /* storage off */ }
}
function presetPanel(session, focus) {
  try {
    const k = dashKeys();
    const lay = readJSON(k.lay, {});
    lay[session] = { ...(lay[session] || {}), split: true, pane: focus.pane, max: true, float: false };
    localStorage.setItem(k.lay, JSON.stringify(lay));
  } catch { /* storage off: the panel is opened after load instead */ }
}
function applyFocus(w, session, focus) {
  if (typeof w.setSessLayout !== "function" || typeof w.sessLayoutFor !== "function") return false;
  if (focus.pane === "qa") w.QaPane?.reveal(session, focus.qid);
  if (focus.pane === "threads") w.ThreadsPane?.focus(session, focus.tid);
  const now = w.sessLayoutFor(session);
  if (!(now.split && now.pane === focus.pane && now.max)) w.setSessLayout(session, { split: true, pane: focus.pane, max: true });
  return true;
}
/* One dashboard, booted once (th-4c735a 2026-11-10). Measured on the local
   daemon: a fresh frame spends about 3 s before its first API request —
   48 scripts, app.js alone 3.1 MB, all `Cache-Control: no-cache` — and only
   then draws the session. So on a same-origin address one frame is loaded in
   the background when the page starts and kept; opening a window shows it and
   changes its hash (#/s/<name>), closing hides it and sends it back to #/.
   In that frame, writes to the session tab list are dropped: the dashboard
   keeps 5 recent tabs and a visit through this window would push one of the
   person's own tabs out (session-tabs.js trim). Cross-origin the frame
   cannot be driven, so each window loads its own frame as before. */
function winShell(session, focus) {
  const s = (st.view.sessions || {})[session] || {};
  return `<b>${esc(session)}</b>${focus ? ` <span class="badge">${PANEL_LABEL[focus.pane]}</span>` : ""}${s.category ? ` <span class="badge">${esc(s.category)}</span>` : ""}
      <span class="win-task">${esc(trunc(s.task || "", 90))}</span><span id="win-note" class="note"></span>
      <a class="win-act" id="win-expand" target="_top" href="${esc(expandUrl(session, focus))}" title="대시보드의 이 페이지로 이동합니다">확대 ↗</a>
      <button class="win-act" id="win-close" title="닫기 (Esc, 창 밖 클릭)">✕</button>`;
}
function frameKeys(doc) {
  doc.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !st.win) return;
    const t = e.target;
    const typing = t && t.closest && t.closest(".xterm, textarea, input, select, [contenteditable=true], dialog[open]");
    if (!typing) closeWin();
  });
  /* ⇱ card in the window's header scrolls the window's own rail, which
     FRAME_STYLE hides: the press is taken here, the window closes, and the
     dashboard around this page shows the card (claunch-5cijd.10 R1). */
  doc.addEventListener("click", (e) => {
    const t = e.target;
    if (!st.win || !(t && t.closest && t.closest("#term-goto"))) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    const session = st.win;
    closeWin();
    gotoCard(session);
  }, true);
}
/* The session's card in the dashboard this page is framed in; a page opened
   on its own goes to the dashboard's session page, which shows the card on
   arrival (app.js armBootGoto). */
function gotoCard(session) {
  let host = null;
  try { if (window.parent !== window && typeof window.parent.gotoSessionCardFromHeader === "function") host = window.parent; } catch { host = null; }
  if (host) host.gotoSessionCardFromHeader(session);
  else window.open(dashUrl(session), "_top");
}
function ensureWarm() {
  if (st.warm || !st.view || !sameOrigin()) return st.warm;
  const box = document.createElement("div");
  box.id = "win-backdrop";
  box.className = "win-off";
  box.innerHTML = `<div id="win" role="dialog"><div class="win-bar" id="win-bar"></div>
    <iframe id="win-frame" src="${esc(dashBase())}#/" title="claunch 대시보드"></iframe></div>`;
  document.body.appendChild(box);
  box.addEventListener("mousedown", (e) => { if (e.target === box) closeWin(); });
  const frame = box.querySelector("iframe");
  const warm = (st.warm = { box, frame, ready: false, waiters: [] });
  frame.addEventListener("load", () => {
    let doc;
    try { doc = frame.contentDocument; } catch { doc = null; }
    if (!doc) return;
    const tag = doc.createElement("style");
    tag.textContent = FRAME_STYLE;
    doc.head.appendChild(tag);
    frameKeys(doc);
    const w = frame.contentWindow;
    const tabsKey = dashKeys().tabs;
    const setItem = w.Storage.prototype.setItem;
    w.Storage.prototype.setItem = function (k, v) { if (k === tabsKey) return; return setItem.call(this, k, v); };
    let tries = 0;
    const ready = () => {
      if (typeof w.setSessLayout === "function") { warm.ready = true; warm.waiters.splice(0).forEach((f) => f()); return; }
      if (++tries < 200) setTimeout(ready, 100);
    };
    ready();
  });
  return warm;
}
function openWin(session, focus) {
  closeWin();
  const warm = ensureWarm();
  if (!warm) return openColdWin(session, focus);
  st.win = session;
  st.winRestore = snapshotDash(session);
  if (focus) presetPanel(session, focus);
  $("#win-bar").innerHTML = winShell(session, focus);
  $("#win-close").onclick = () => closeWin();
  $("#win-expand").onclick = () => { st.winRestore = null; };
  warm.box.classList.remove("win-off");
  const go = () => {
    if (st.win !== session) return;
    const w = warm.frame.contentWindow;
    w.location.hash = `#/s/${encodeURIComponent(session)}`;
    if (focus) applyFocus(w, session, focus);
    w.dispatchEvent(new Event("resize"));
  };
  if (warm.ready) go();
  else { $("#win-note").textContent = "대시보드를 불러오는 중…"; warm.waiters.push(() => { const n = $("#win-note"); if (n) n.textContent = ""; go(); }); }
}
function openColdWin(session, focus) {
  const url = frameUrl(session, focus);
  const box = document.createElement("div");
  box.id = "win-backdrop";
  box.innerHTML = `<div id="win" role="dialog" aria-label="세션 ${esc(session)}">
    <div class="win-bar" id="win-bar">${winShell(session, focus)}</div>
    <iframe id="win-frame" src="${esc(url)}" title="세션 ${esc(session)}"></iframe></div>`;
  document.body.appendChild(box);
  box.addEventListener("mousedown", (e) => { if (e.target === box) closeWin(); });
  $("#win-close").onclick = () => closeWin();
  const frame = $("#win-frame");
  frame.addEventListener("load", () => {
    let doc;
    try { doc = frame.contentDocument; } catch { doc = null; }
    if (!doc) {
      $("#win-note").textContent = focus && focus.pane === "qa"
        ? "다른 출처라 QA 패널을 열지 못했습니다. 세션 화면의 ? qa를 누르세요"
        : "다른 출처라 대시보드의 왼쪽 목록을 숨기지 못했습니다";
    }
  });
  st.win = session;
}
function closeWin() {
  const r = st.winRestore;
  st.winRestore = null;
  const warm = st.warm;
  if (warm && warm.box.isConnected) {
    warm.box.classList.add("win-off");
    // back to the dashboard's home: the session's terminal is let go while hidden
    try { if (st.win) warm.frame.contentWindow.location.hash = "#/"; } catch { /* gone */ }
  } else {
    const b = $("#win-backdrop");
    if (b) b.remove();
  }
  restoreDash(r);
  st.win = null;
  focusTimeline(true);  // the window took the keyboard; give it back
}
document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest("[data-win]");
  if (!b) return;
  e.preventDefault();
  let focus = null;
  try { focus = b.dataset.focus ? JSON.parse(b.dataset.focus) : null; } catch { focus = null; }
  openWin(b.dataset.win, focus);
});
