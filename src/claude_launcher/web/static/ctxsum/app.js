/* The context page (claunch-5cijd.5, reworked in claunch-5cijd.7): where the
   person is, the stack of places to go back to, the sessions latest first,
   and under those the sessions as a tree -- read from the context summary
   ledger through /api/ctxsum/* (docs/context-summary.md, 「트리, 닿음, stack
   (3단계)」 and 「화면」).

   The page is static/ctxsum/index.html on the daemon, framed by the dashboard
   at #/context the way #/timeline frames /timeline/. Top to bottom, one
   column: the settings line (#llm-select, another module's), the focus and
   the stack, `recent` (the API's flat latest-first list), the tree. The
   first three draw each session's whole cumulative summary; nothing there
   needs a click to be read. The page draws what the API answers and decides
   nothing about placement, order or the stack itself:
     - the sibling order is the API's (latest first), never re-sorted;
     - `merged` (a bundle the API replaced by its only child) draws as a path
       in front of the child, and so does a bundle left with one child after
       the quiet branches were dropped (the API keeps that one a bundle);
     - a pruned branch is one line; opening it reads the tree again with
       prune=0 and takes that node's children from there; "expand all" reads
       the whole tree that way;
     - a bundle's summary is asked for (POST tree/bundles, an LLM call) only
       when the person opens it, and is offered only where it can be made;
     - how recently a node was touched is drawn, not only written: the left
       edge and the name's weight step with it, and the tree gives an older
       session fewer summary lines.
   Keys follow the timeline page: o opens the selected item's panel, Shift+O
   the session window (the dashboard's own session page in a frame), Escape
   closes. The arrows walk the tree; e opens every branch, c folds them.
   Opening the panel records a `panel` touch and the session window an `open`
   touch (POST touch), which is what moves the focus and the stack on the
   daemon -- with the summary setting off too. */
"use strict";

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const trunc = (s, n) => { s = String(s == null ? "" : s); return s.length > n ? `${s.slice(0, n - 1)}…` : s; };

const API = "../../api/ctxsum/";
const DASH = new URL("../../", location.href);
const DASH_PATH = DASH.pathname;
const VIEWS = ["unified", "spawn", "issue"];
const VIEW_LABEL = { unified: "통합", spawn: "spawn", issue: "이슈" };
const GROUP_LABEL = { session: "세션 묶음", issue: "이슈 묶음", topic: "주제 묶음", user: "사용자 묶음", noissue: "이슈 없음" };
/* What the API's error codes say, for the person (R8). */
const ERR_KO = {
  not_enough_members: "요약이 있는 자식이 2개 미만이어서 공통 요약을 만들 수 없습니다",
  llm_not_configured: "요약에 쓸 LLM이 설정되어 있지 않습니다",
  budget_exceeded: "요약 예산을 넘었습니다. 예산에 여유가 생기면 다시 시도할 수 있습니다",
  summaries_off: "요약 생성이 꺼져 있어 요약을 만들지 않습니다",
  unparsable: "LLM의 응답을 요약으로 읽지 못했습니다",
};
/* Tree rows drawn at once. A row is about 1.5 KB of markup; a first draw of
   every live session of a large fleet is not what the person came for (the
   first area is), and "more" adds the next step. */
const ROW_CAP = 300;
const EVENT_LABEL = { thread: "thread", thread_ask: "thread 질문", qa: "QA", plan: "plan 결정", gate: "게이트" };
const TOUCH_LABEL = { input: "입력", thread: "thread", answer: "답", visit: "방문", open: "세션 창", panel: "패널" };
const PANEL_LABEL = { qa: "QA 패널", threads: "thread 패널", run: "run 패널", plan: "plan 패널" };
const STORE = "claunch.ctxsum.page";
const POLL_MS = 15000;

const st = {
  view: "unified", quiet: false, allOpen: false,
  tree: null, treeKey: "", full: null, fullKey: "", index: new Map(), sessions: new Map(),
  stack: null, error: "",
  selected: null, rows: [], rowsTotal: 0, rowLimit: ROW_CAP,
  folded: new Set(), openPruned: new Set(), bundleOpen: new Set(), bundles: new Map(),
  panel: null, move: null, note: "",
  win: null, warm: null, winRestore: null, seq: 0, busy: 0,
  // the first area: the card whose buttons are shown, and what is unfolded
  card: null, stackAll: false, recentAll: false, freshOpen: false,
};
/* How many cards the first area draws before 「더 보기」 (REVIEW NOTE 3):
   with these the tree's first row is on the first screen at 1400×900. */
const STACK_SHOW = 3;
const RECENT_SHOW = 6;

(function restore() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE) || "null") || {};
    if (VIEWS.includes(saved.view)) st.view = saved.view;
    st.quiet = !!saved.quiet;
    if (typeof saved.selected === "string") st.selected = saved.selected;
  } catch { /* storage off */ }
})();
function remember() {
  try { localStorage.setItem(STORE, JSON.stringify({ view: st.view, quiet: st.quiet, selected: st.selected })); } catch { /* storage off */ }
}

/* ---------- data ---------- */
/* A daemon restart forgets every login cookie; the dashboard around this
   frame still holds its token, so a 401 mints a new cookie with it and the
   read is sent again (the timeline page's answer, th-4c735a). With no stored
   token the login page is the top window's, never this frame's. */
let relogging = null;
function relogin() {
  if (!relogging) {
    relogging = (async () => {
      let token = null;
      try { token = localStorage.getItem(`claunch_token:${DASH_PATH}`); } catch { token = null; }
      if (!token) return false;
      const r = await fetch(new URL("api/auth/session", DASH).href, {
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
  top.location.href = DASH.href;
}
async function request(path, body) {
  const opts = body === undefined ? { credentials: "same-origin" } : {
    method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  st.busy += 1;   // requests in flight: what a harness waits on
  try {
    let r = await fetch(API + path, opts);
    if (r.status === 401 && await relogin()) r = await fetch(API + path, opts);
    if (r.status === 401) { toLogin(); throw new Error("login"); }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(ERR_KO[d.error] || d.error || `HTTP ${r.status}`); e.status = r.status; e.code = d.error || ""; throw e; }
    return d;
  } finally { st.busy -= 1; }
}
const treeQuery = (prune) => `tree?view=${st.view}&quiet=${st.quiet ? 1 : 0}${prune ? "" : "&prune=0"}`;
const viewKey = () => `${st.view}|${st.quiet ? 1 : 0}`;

/* What the last draw was made from, without the answer's own clock: a poll
   that brings the same tree draws nothing. */
function fingerprint(tree, stack) {
  const t = tree ? { ...tree, generated_at: 0 } : null;
  return JSON.stringify([t, stack]);
}
let drawn = "";

async function load(force) {
  const mine = ++st.seq, key = viewKey();
  try {
    const wantFull = !st.allOpen && st.openPruned.size > 0;
    const [tree, stack, full] = await Promise.all([
      request(treeQuery(!st.allOpen)), request("stack"),
      wantFull ? request(treeQuery(false)) : Promise.resolve(null),
    ]);
    if (mine !== st.seq) return;
    st.tree = tree; st.treeKey = key; st.stack = stack; st.error = "";
    if (full) setFull(full, key); else if (st.fullKey !== key) { st.full = null; st.index = new Map(); }
  } catch (exc) {
    if (mine !== st.seq) return;
    if (exc.message === "login") return;
    st.error = exc.message;
  }
  const now = fingerprint(st.tree, st.stack) + st.error;
  if (!force && now === drawn) return;
  drawn = now;
  render();
}
function setFull(full, key) {
  st.full = full; st.fullKey = key; st.index = new Map();
  const walk = (n) => { st.index.set(n.id, n); (n.children || []).forEach(walk); };
  (full.roots || []).forEach(walk);
}
async function ensureFull() {
  const key = viewKey();
  if (st.full && st.fullKey === key) return;
  setFull(await request(treeQuery(false)), key);
}

/* ---------- the rows ---------- */
/* A pruned node the person opened is read from the unpruned tree. */
function resolve(node) {
  if (node.pruned && st.openPruned.has(node.id)) {
    const whole = st.index.get(node.id);
    if (whole) return { ...whole, merged: node.merged || whole.merged, wasPruned: true };
  }
  return node;
}
/* A bundle the quiet filter left with one child draws as that child with the
   bundle in front of it, the way the API's own `merged` does (plan decision
   d-single); the bundle's quiet count stays on the row. */
function display(node) {
  let n = resolve(node);
  while (n.kind === "group" && !n.pruned && n.quiet && (n.children || []).length === 1) {
    const child = resolve(n.children[0]);
    const lifted = { id: n.id, group_kind: n.group_kind, label: n.label, anchor: n.anchor, issue: n.issue, quiet: n.quiet };
    n = { ...child, merged: [...(n.merged || []), lifted, ...(child.merged || [])] };
  }
  /* A session's own bundle is drawn as that session (REVIEW NOTE 2, A3): the
     row carries its name, marks and summary as `host`, and the session is not
     drawn again among the children. */
  if (n.kind === "group" && n.group_kind === "session" && n.anchor) {
    const kids = n.children || [];
    const at = kids.findIndex((c) => c.kind === "session" && c.session === n.anchor);
    if (at >= 0) {
      const host = resolve(kids[at]);
      n = { ...n, host, children: [...kids.slice(0, at), ...kids.slice(at + 1), ...(host.children || [])] };
    }
  }
  return n;
}
function buildRows() {
  const rows = [];
  const walk = (node, depth, parent) => {
    const n = display(node);
    const kids = n.children || [];
    const closed = n.pruned || st.folded.has(n.id);
    rows.push({ node: n, depth, parent, kids: kids.length, closed, expandable: n.pruned || kids.length > 0 });
    if (!closed) kids.forEach((c) => walk(c, depth + 1, n.id));
  };
  ((st.tree && st.tree.roots) || []).forEach((r) => walk(r, 0, null));
  return rows;
}
// a session hosted by its bundle's row is found at that row
const rowOf = (id) => st.rows.find((r) => r.node.id === id || (r.node.host && r.node.host.id === id)) || null;
const rowId = (id) => { const r = rowOf(id); return r ? r.node.id : null; };
const sessionOf = (node) => (node ? (node.kind === "session" ? node.session : node.anchor || null) : null);
/* Every session node the last answer carried, by name: the flat list first,
   then the tree's own (the same facts; the tree's copy has the children). */
function indexSessions() {
  st.sessions = new Map();
  for (const n of (st.tree && st.tree.recent) || []) st.sessions.set(n.session, n);
  const walk = (n) => { if (n.kind === "session") st.sessions.set(n.session, n); (n.children || []).forEach(walk); };
  ((st.tree && st.tree.roots) || []).forEach(walk);
}

function fmtAgo(at) {
  if (!at) return "";
  const s = Math.max(0, Date.now() / 1000 - Number(at));
  if (s < 60) return "방금";
  if (s < 3600) return `${Math.floor(s / 60)}분 전`;
  if (s < 86400) return `${Math.floor(s / 3600)}시간 전`;
  return `${Math.floor(s / 86400)}일 전`;
}
function fmtTime(at) {
  if (!at) return "";
  const d = typeof at === "number" ? new Date(at * 1000) : new Date(at);
  if (Number.isNaN(d.getTime())) return String(at);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
const list = (v) => (Array.isArray(v) ? v.filter((x) => x != null && String(x).trim()) : v ? [v] : []);
const enabled = () => !!(st.tree && st.tree.settings && st.tree.settings.enabled);

/* How recently the node was touched, as a step 0..3 the stylesheet draws
   (the weight and opacity of the name): within the hour, within a day,
   within three days, older or never. The left edge is kept for what waits
   on the person (unanswered, in the stack; REVIEW NOTE 2, A6). */
function heat(node) {
  // a live session nobody touched yet is as recent as its creation
  const at = node.recent_at || node.touched_at || (node.ended ? null : node.created_at);
  if (!at) return 3;
  const s = Date.now() / 1000 - Number(at);
  return s < 3600 ? 0 : s < 86400 ? 1 : s < 259200 ? 2 : 3;
}
/* How often: the touches of the last three days as one to four bars. */
function freqHtml(node) {
  const n = Number(node.touches || 0);
  if (!n) return "";
  const on = n >= 25 ? 4 : n >= 10 ? 3 : n >= 4 ? 2 : 1;
  const asOf = st.tree && st.tree.generated_at ? `${fmtTime(st.tree.generated_at)} 기준 ` : "";
  return `<span class="freq" title="최근 닿은 정도: ${esc(asOf)}최근 3일 동안 닿은 횟수 ${n}회">${[1, 2, 3, 4].map((i) => `<i class="${i <= on ? "on" : ""}"></i>`).join("")}</span>`;
}
function whenHtml(node) {
  const at = node.recent_at || node.touched_at;
  if (!at && !node.ended && node.created_at) return `<span class="touched" title="닿은 기록이 없습니다. 생성 시각 ${esc(fmtTime(node.created_at))}">생성 ${esc(fmtAgo(node.created_at))}</span>`;
  if (!at) return freqHtml(node) ? `<span class="touched">${freqHtml(node)}</span>` : "";
  const how = node.touched_at ? `마지막으로 닿은 시각 ${fmtTime(node.touched_at)}${node.touch_kind ? ` (${TOUCH_LABEL[node.touch_kind] || node.touch_kind})` : ""}`
    : `세션 기록의 마지막 입력·방문 시각 ${fmtTime(at)}`;
  return `<span class="touched" title="${esc(how)}">${freqHtml(node)}${esc(fmtAgo(at))}</span>`;
}

function mergedHtml(node, s) {
  s = s || node;
  const goal = s.summary && s.summary.goal;
  // a session's own bundle that has no label but the session's name adds nothing in front of it,
  // and neither does a bundle named after the session's task or goal (A4)
  return (node.merged || []).filter((m) => !(m.anchor && m.anchor === s.session && (m.label || m.anchor) === m.anchor)
    && !sameText(m.label, s.task) && !sameText(m.label, goal)).map((m) => {
    const tip = `${GROUP_LABEL[m.group_kind] || "묶음"}: 자식이 하나여서 합쳐 표시합니다${m.quiet ? ` · 종료된 세션 ${m.quiet.sessions}개 제외` : ""}`;
    return `<span class="merged" data-merged="${esc(m.id)}" title="${esc(tip)}">${esc(trunc(m.label || m.id, 60))}</span><span class="sep">›</span>`;
  }).join("");
}
/* What stays on a row: whether the session is working or ended, the focus
   and stack marks, the unanswered count, the last activity. The tree's own
   bookkeeping (the kind of a bundle, a pending placement, what the quiet
   filter left out, a fold) is in the tooltips (R7). */
function badges(node) {
  const s = node.host || node;   // the session a hosting bundle row stands for
  const b = [];
  if (s.kind === "session") {
    if (s.busy) b.push(`<span class="badge b-busy">작업 중</span>`);
    else if (s.ended) b.push(`<span class="badge b-status ended">종료</span>`);
  }
  if (node.kind === "group") {
    const tip = [`${GROUP_LABEL[node.group_kind] || "묶음"}`, `살아 있는 세션 ${Number(node.live || 0)} · 전체 ${Number(node.sessions || 0)}`];
    if (node.host) tip.push(`기준 세션 ${node.host.session}과 그 아래에 놓인 세션의 수입니다`);
    if (node.quiet) tip.push(`종료된 세션 ${node.quiet.sessions}개 제외`);
    if (node.gone) tip.push("기준 세션의 기록이 없습니다");
    if (node.cycle_cut) tip.push("저장된 배치가 순환이어서 여기서 끊었습니다");
    if (node.pruned) tip.push("오래 활동이 없어 접어 둔 가지입니다. →로 펼칩니다");
    b.push(`<span class="members" title="${esc(tip.join("\n"))}">살아 있음 ${Number(node.live || 0)} / 전체 ${Number(node.sessions || 0)}</span>`);
  }
  if (s.focus) b.push(`<span class="badge b-focus">현재</span>`);
  if (s.in_stack) b.push(`<span class="badge b-stack">stack</span>`);
  if (Number(node.unanswered) > 0) b.push(`<span class="badge b-open" title="${esc((s.unanswered_items || []).map((u) => `${u.ref}: ${u.quote}`).join("\n"))}">미응답 ${Number(node.unanswered)}</span>`);
  b.push(whenHtml(s));
  return b.join("");
}
/* What waits on the person: an unanswered question, a place in the stack.
   Only these draw the orange left edge (A6). */
const waits = (node) => Number(node.unanswered) > 0 || !!node.in_stack;
function bundleOf(node) {
  const mine = st.bundles.get(`${st.view}|${node.id}`) || {};
  return { summary: mine.summary || node.summary || null, loading: !!mine.loading, error: mine.error || "" };
}
/* A bundle's summary line. It is offered only where one exists or can be
   made: two children with a summary, and the setting on (R8). */
function bundleHtml(node) {
  const b = bundleOf(node), open = st.bundleOpen.has(node.id);
  const can = enabled() && Number(node.summarized || 0) >= 2;
  if (!b.summary && !b.loading && !b.error && !can) return "";
  const head = b.summary ? esc(b.summary.title || "공통 요약") : "공통 요약 만들기";
  let body = "";
  if (open) {
    if (b.loading) body = `<div class="note">요약을 요청하는 중…</div>`;
    else if (b.summary) {
      body = `<div class="common">${esc(b.summary.common || "")}</div>`
        + (list(b.summary.differences).length ? `<ul class="diffs">${list(b.summary.differences).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : "")
        + (b.summary.stale && can ? `<div class="note">자식 요약이 바뀌어 오래된 요약입니다. <button class="mini" data-bundle-refresh="${esc(node.id)}">다시 요약</button></div>` : "");
    } else body = `<div class="note">${esc(b.error || "요약이 없습니다.")}</div>`;
  }
  return `<div class="bundle"><button class="mini bundle-toggle" data-bundle="${esc(node.id)}" aria-expanded="${open}" title="${b.summary ? "공통 요약을 펼칩니다" : "펼치면 이 묶음의 공통 요약을 요청합니다(LLM 호출 1회)"}">${open ? "▾" : "▸"} ${head}${b.summary && b.summary.stale ? " · 오래됨" : ""}</button>${body}</div>`;
}
function reasonKo(error) {
  const e = String(error || "");
  if (ERR_KO[e]) return ERR_KO[e];
  if (/time.?out|timed out|deadline/i.test(e)) return "제한 시간을 넘었습니다";
  return trunc(e, 80) || "원인 미상";
}
/* Why a row has no summary, or an old one: the budget deferred it, the last
   attempt failed, or (the setting on, nothing made yet) it is waiting. */
function sumStateHtml(node) {
  const s = node.summary_state;
  if (s && s.state === "deferred") return `<span class="sumstate deferred" title="요약 예산을 넘어 미뤘습니다${s.at ? ` (${esc(fmtTime(s.at))})` : ""}. 예산에 여유가 생기면 다시 시도합니다">요약 보류 · 예산 초과</span>`;
  if (s && s.state === "failed") return `<span class="sumstate failed" title="${esc(`${s.stage === "session" ? "누적 요약" : "구간 요약"} 실패 ${fmtTime(s.at)}: ${s.error || ""}`)}">요약 실패 · ${esc(reasonKo(s.error))}</span>`;
  if (!node.summary && enabled() && !node.ended) return `<span class="sumstate" title="요약 생성이 켜져 있고 이 세션의 요약은 아직 없습니다. 세션의 턴이 끝나면 만들어집니다">요약 대기 중</span>`;
  return "";
}
/* Whether two lines say the same thing: one is the other, or its clipped start. */
function sameText(a, b) {
  const x = String(a || "").replace(/…$/, "").trim(), y = String(b || "").replace(/…$/, "").trim();
  return !!x && !!y && (x.startsWith(y.slice(0, 40)) || y.startsWith(x.slice(0, 40)));
}
/* With no summary a session is its task's first line and its issue's title
   (R6); with neither, the briefing's one-line (claunch-5cijd.9 R4), then the
   latest segment's title; a name alone says nothing. */
function fallbackHtml(node, noIssue) {
  const out = [];
  if (node.task) out.push(`<div class="task"><span class="lead">task</span>${esc(node.task)}</div>`);
  // the issue title once: not where the card's head carries it, not as a repeat of the task
  if (node.issue_title && !noIssue && !sameText(node.issue_title, node.task)) out.push(`<div class="issue-title"><span class="lead">이슈</span>${esc(node.issue_title)}</div>`);
  if (!out.length && !node.issue_title && node.briefing) out.push(`<div class="briefing"><span class="lead">브리핑</span>${esc(node.briefing)}</div>`);
  if (!out.length && node.title) out.push(`<div class="task">${esc(node.title)}</div>`);
  return out.join("");
}
/* `lines`: "full" (goal, state, the last progress, what is open), "some"
   (no progress), "one" (the goal on one line). The tree picks by heat; the
   focus, the stack and the latest-first list draw "some". */
function summaryHtml(node, lines, noIssue) {
  const s = node.summary, state = sumStateHtml(node);
  if (!s) return fallbackHtml(node, noIssue) + (state ? `<div>${state}</div>` : "");
  const progress = list(s.progress), open = list(s.open);
  if (lines === "one") return `<div class="goal" title="${esc(s.goal || "")}">${esc(s.goal || node.task || "")}</div>`;
  return `<div class="goal">${esc(s.goal || "")}</div>`
    + (s.state ? `<div class="state">${esc(s.state)}</div>` : "")
    + (lines === "full" && progress.length ? `<ul class="progress" title="경과 ${progress.length}건 중 최근 ${Math.min(3, progress.length)}건">${progress.slice(-3).map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : "")
    + (open.length ? `<ul class="open" title="미결">${open.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : "")
    + (state ? `<div>${state}</div>` : "");
}
function rowHtml(row) {
  const n = row.node, s = n.host || n, h = heat(s);
  const tip = n.pruned ? "오래 활동이 없어 접어 둔 가지입니다" : row.closed ? "펼치기" : "접기";
  const twisty = row.expandable ? `<button class="twisty" data-toggle="${esc(n.id)}" aria-label="${row.closed ? "펼치기" : "접기"}" title="${tip}">${row.closed ? "▸" : "▾"}</button>` : `<span class="twisty none"></span>`;
  const name = s.kind === "session" ? s.session : n.anchor || n.label || n.id;
  const moving = st.move && (st.move === n.id || (n.host && st.move === n.host.id));
  const cls = ["row", n.kind, n.host ? "hosted" : "", `heat-${h}`, waits(n.host ? { ...s, unanswered: n.unanswered } : n) ? "waiting" : "",
    n.ended ? "ended" : "", n.pruned ? "pruned" : "",
    n.id === st.selected ? "sel" : "", moving ? "moving" : ""].filter(Boolean).join(" ");
  let body = "";
  const lines = h <= 1 ? "full" : h === 2 ? "some" : "one";
  if (s.kind === "session") body = summaryHtml(s, lines);
  else if (n.anchor && n.label && n.label !== n.anchor) body += `<div class="goal">${esc(n.label)}</div>`;  // a bundle whose session is not drawn
  if (n.kind === "group" && !n.pruned) body += bundleHtml(n);
  const issue = s.kind === "session" && s.issue ? `<span class="issue" title="${esc(s.issue_title || "")}">${esc(s.issue)}</span>` : "";
  const nameTip = s.kind === "session" && s.via === "pending" ? ` title="통합 트리에 아직 배치되지 않은 세션입니다(주제 판정 전)"` : "";
  return `<div class="${cls}" role="treeitem" data-id="${esc(n.id)}"${n.host ? ` data-host="${esc(n.host.id)}"` : ""} data-heat="${h}" aria-selected="${n.id === st.selected}" aria-level="${row.depth + 1}" style="--depth:${row.depth}">
    ${twisty}<div class="card"><div class="head">${mergedHtml(n, s)}<span class="name"${nameTip}>${esc(trunc(name, 90))}</span>${issue}${badges(n)}</div>${body}</div></div>`;
}

/* ---------- drawing ---------- */
function selectedEl(tree) {
  return st.selected ? tree.querySelector(`.row[data-id="${CSS.escape(st.selected)}"]`) : null;
}
function inView(scroller, el) {
  if (!el) return false;
  const a = el.getBoundingClientRect(), b = scroller.getBoundingClientRect();
  return a.bottom > b.top && a.top < b.bottom;
}
function render() {
  indexSessions();
  renderTop();
  const all = buildRows();
  st.rowsTotal = all.length;
  st.rows = all.slice(0, st.rowLimit);
  if (st.rows.length) st.selected = rowId(st.selected) || st.rows[0].node.id;
  const tree = $("#tree"), page = $("#page");
  const top = page.scrollTop;
  /* A touch re-sorts the siblings, so the selected row can move a long way
     in one redraw. If the person had it in view, it stays in view; if they
     had scrolled away from it, the scroll position is what they keep. */
  const follow = inView(page, selectedEl(tree));
  if (st.error && !st.tree) tree.innerHTML = `<div class="empty bad">트리를 읽지 못했습니다: ${esc(st.error)}</div>`;
  else if (!st.rows.length) {
    const c = (st.tree && st.tree.counts) || {};
    tree.innerHTML = `<div class="empty">표시할 세션이 없습니다.${!st.quiet && c.quiet_roots ? ` 종료된 가지 ${c.quiet_roots}개(세션 ${c.quiet_sessions}개)는 제외했습니다. 「종료된 가지 포함」을 켜면 표시합니다.` : ""}</div>`;
  } else {
    tree.innerHTML = st.rows.map(rowHtml).join("")
      + (st.rowsTotal > st.rows.length ? `<button class="mini more" id="more-rows">나머지 ${st.rowsTotal - st.rows.length}행 중 ${Math.min(ROW_CAP, st.rowsTotal - st.rows.length)}행 더 표시</button>` : "");
  }
  renderNow();
  page.scrollTop = top;
  if (follow) { const el = selectedEl(tree); if (el) el.scrollIntoView({ block: "nearest" }); }
  renderMove();
}
function renderTop() {
  for (const b of document.querySelectorAll(".view-btn")) {
    const on = b.dataset.view === st.view;
    b.classList.toggle("on", on); b.setAttribute("aria-checked", String(on));
  }
  $("#quiet").checked = st.quiet;
  const t = st.tree || {}, c = t.counts || {};
  $("#quiet-count").textContent = !st.quiet && c.quiet_sessions ? `(세션 ${c.quiet_sessions}개 제외됨)` : "";
  $("#counts").innerHTML = st.tree
    ? `살아 있는 세션 <b>${Number(c.live || 0)}</b> · 미응답 <b class="${Number(c.unanswered) ? "warn" : ""}">${Number(c.unanswered || 0)}</b> · 마지막 활동 <b>${esc(fmtAgo(c.last_activity) || "기록 없음")}</b>` : "";
  $("#counts").title = st.tree ? `전체 세션 ${c.sessions || 0} · 묶음 ${c.groups || 0} · 요약 있는 세션 ${c.summarized || 0} · 주제 판정 전 ${c.pending || 0} · 접어 둔 가지 ${c.pruned || 0}` : "";
  $("#status").textContent = st.error ? ` · 읽기 실패: ${st.error}` : "";
  const notes = [];
  if (st.tree && t.settings && t.settings.enabled === false) notes.push("요약 생성이 꺼져 있습니다. stack과 최근순 목록은 동작하고, 새 요약만 만들어지지 않습니다. 켜려면 이 페이지 맨 위의 설정 영역을 사용합니다.");
  else if (st.tree && Number(c.live) > 0 && !Number(c.summarized)) notes.push("요약 생성이 켜져 있고 아직 만들어진 요약이 없습니다. 세션의 턴이 끝날 때마다 채워집니다.");
  if (st.note) notes.push(st.note);
  const box = $("#notice");
  box.hidden = !notes.length;
  box.innerHTML = notes.map((n) => `<div>${esc(n)}</div>`).join("");
}
/* One session as a card of the first area: its name, where it stands, and
   its whole cumulative summary (goal, state, open) without a click (R4). */
function entryHead(node, name) {
  // the issue's title is left out where the task already says it (A1)
  const title = node && node.issue_title && !sameText(node.issue_title, node.task) ? ` ${esc(trunc(node.issue_title, 50))}` : "";
  const issue = node && node.issue ? `<span class="issue" title="${esc(node.issue_title || "")}">${esc(node.issue)}${title}</span>` : "";
  const marks = [];
  if (node && node.busy) marks.push(`<span class="badge b-busy">작업 중</span>`);
  else if (node && node.ended) marks.push(`<span class="badge b-status ended">종료</span>`);
  if (node && node.in_stack) marks.push(`<span class="badge b-stack">stack</span>`);
  if (node && Number(node.unanswered) > 0) marks.push(`<span class="badge b-open">미응답 ${Number(node.unanswered)}</span>`);
  return `<button class="link name" data-select="s:${esc(name)}" title="아래 트리에서 이 세션을 선택합니다">${esc(name)}</button>${issue}${marks.join("")}`;
}
// the buttons are drawn on the selected card only (A7)
const entryActs = (name, extra) => st.card !== name ? "" : `<div class="eacts"><button class="mini" data-panel="${esc(name)}" title="항목 패널을 엽니다 (o)">패널</button><button class="mini" data-win="${esc(name)}" title="세션 창을 엽니다 (Shift+O)">세션 창</button>${extra || ""}</div>`;
function entryBody(node, fields) {
  // goal, state and what is open (R4); the progress lines are the tree row's and the panel's
  if (node) return summaryHtml(node, "some", true);
  if (!fields || !fields.goal) return "";
  return `<div class="goal">${esc(fields.goal)}</div>${fields.state ? `<div class="state">${esc(fields.state)}</div>` : ""}`
    + (list(fields.open).length ? `<ul class="open" title="미결">${list(fields.open).map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : "");
}
function entryCls(node, name, extra) {
  return ["entry", extra || "", `heat-${node ? heat(node) : 2}`, st.card === name ? "picked" : ""].filter(Boolean).join(" ");
}
function moreHtml(which, total, shown, open) {
  if (total <= shown && !open) return "";
  return `<button class="mini more-cards" data-more="${which}" aria-expanded="${open}">${open ? "접기" : `더 보기 (${total - shown}개 더)`}</button>`;
}
function renderNow() {
  const s = st.stack || {}, entries = s.entries || [];
  const focus = s.focus && s.focus.session ? s.focus : null;
  const fnode = focus ? st.sessions.get(focus.session) : null;
  if (st.card == null && focus) st.card = focus.session;   // the focus card is the selected one until another is picked
  $("#focus-card").innerHTML = focus
    ? `<div class="${entryCls(fnode, focus.session, `focus${fnode && waits(fnode) ? " waiting" : ""}`)}" data-focus="${esc(focus.session)}" data-card="${esc(focus.session)}"><div class="ehead">${entryHead(fnode, focus.session)}<span class="touched" title="닿은 시각 ${esc(fmtTime(focus.at))}">${fnode ? freqHtml(fnode) : ""}${esc(fmtAgo(focus.at))}</span></div>${entryBody(fnode)}${entryActs(focus.session)}</div>`
    : `<div class="note">아직 닿은 세션이 없습니다. 세션에 입력하거나 세션을 열면, 또는 아래 트리에서 세션을 선택하고 o(항목 패널)나 Shift+O(세션 창)를 누르면 여기에 표시됩니다.</div>`;
  $("#stack-count").textContent = entries.length ? `${entries.length}` : "";
  // 「더 보기」 sits in the section's heading: a line of its own would push the tree down
  // an entry with nothing open waiting and stopped long ago (`stale`, the API
  // lists it last) is never among the first cards: it is behind 「더 보기」 (R2)
  const stackFirst = Math.min(STACK_SHOW, entries.filter((e) => !e.stale).length);
  $("#stack-more").innerHTML = moreHtml("stack", entries.length, stackFirst, st.stackAll);
  const stackShown = st.stackAll ? entries : entries.slice(0, stackFirst);
  const staleHours = Math.round(Number(s.stale_after || 7200) / 3600);
  const staleNote = !st.stackAll && !stackShown.length && entries.length
    ? `<div class="note">대기 중인 것이 없고 ${staleHours}시간 넘게 멈춘 항목 ${entries.length}개는 「더 보기」에 있습니다.</div>` : "";
  $("#stack-list").innerHTML = entries.length ? staleNote + `<div class="cards">${stackShown.map((e) => {
    const node = st.sessions.get(e.session);
    const waiting = (e.waiting || []).map((w) => `<li class="${w.open === false ? "resolved" : "waiting"}"><span class="ek">${esc(EVENT_LABEL[w.kind] || w.kind)}</span> <code>${esc(w.ref || w.key || "")}</code> ${esc(trunc(w.quote || "", 160))} <span class="estate">${w.open === false ? "해결됨" : "미응답"}</span></li>`).join("");
    const stop = e.gist ? `<div class="stop" title="${e.gist_source === "segment" ? "최근 구간 요약의 제목" : "마지막 교환의 첫 줄"}"><span class="lead">멈춘 지점</span>${esc(e.gist)}</div>` : "";
    return `<div class="${entryCls(node, e.session, e.stale ? "waiting stale" : "waiting")}" data-entry="${esc(e.session)}" data-card="${esc(e.session)}"${e.stale ? ` title="대기 중인 것이 없고 ${staleHours}시간 넘게 멈춘 항목"` : ""}>
      <div class="ehead">${entryHead(node ? { ...node, in_stack: false } : null, e.session)}
        <span class="touched" title="멈춘 시각 ${esc(fmtTime(e.stopped_at))}">${esc(fmtAgo(e.stopped_at))} 떠남${e.left_for ? ` → ${esc(e.left_for)}` : ""}</span></div>
      ${stop}${entryBody(node, e)}
      ${waiting ? `<div class="sub">대기 중인 질문</div><ul class="ewait">${waiting}</ul>` : ""}
      ${entryActs(e.session, `<button class="mini" data-remove="${esc(e.session)}" title="이 항목을 stack에서 뺍니다">제거</button>`)}</div>`;
  }).join("")}</div>` : `<div class="note">돌아갈 자리가 없습니다. 보던 세션을 떠나 다른 세션에 닿으면 떠난 세션이 여기에 쌓입니다.</div>`;
  const shown = new Set([focus ? focus.session : "", ...entries.map((e) => e.session)]);
  // `recent` holds the sessions with a touch, input or visit on file (REVIEW NOTE 3)
  const recent = ((st.tree && st.tree.recent) || []).filter((n) => !shown.has(n.session));
  const recentShown = st.recentAll ? recent : recent.slice(0, RECENT_SHOW);
  $("#recent-count").textContent = recent.length ? `${recent.length}` : "";
  $("#recent-more").innerHTML = moreHtml("recent", recent.length, RECENT_SHOW, st.recentAll);
  $("#recent-list").innerHTML = recent.length ? `<div class="cards">${recentShown.map((n) => `<div class="${entryCls(n, n.session, waits(n) ? "waiting" : "")}" data-recent="${esc(n.session)}" data-card="${esc(n.session)}" data-heat="${heat(n)}">
      <div class="ehead">${entryHead(n, n.session)}${whenHtml(n)}</div>${entryBody(n)}${entryActs(n.session)}</div>`).join("")}</div>`
    : `<div class="note">${(st.tree && st.tree.recent || []).length ? "최근 닿은 세션은 위의 focus와 stack에 모두 있습니다." : "닿은 기록이 있는 세션이 없습니다."}</div>`;
  // live sessions nothing is on file for yet: one line, unfolded in the API's order (newest first)
  const fresh = ((st.tree && st.tree.fresh) || []).filter((n) => !shown.has(n.session));
  // named on the folded line itself: a spawned worker can go hours with no touch, and is still live (REVIEW NOTE 4)
  const names = fresh.map((n) => n.session).join(", ");
  $("#fresh").innerHTML = fresh.length ? `<div class="fresh-line"><button class="mini fresh-toggle" data-more="fresh" aria-expanded="${st.freshOpen}" title="닿은 기록(입력·방문·패널·세션 창)이 아직 없는 살아 있는 세션입니다. 최근 생성순">${st.freshOpen ? "▾" : "▸"} 닿은 적 없는 세션 ${fresh.length}개</button><span class="fresh-names" title="${esc(names)}">: ${esc(names)}</span></div>`
    + (st.freshOpen ? `<div class="fresh-list">${fresh.map((n) => `<div class="fresh-item" data-fresh="${esc(n.session)}"><button class="link name" data-select="s:${esc(n.session)}" title="아래 트리에서 이 세션을 선택합니다">${esc(n.session)}</button> <span class="egoal">${esc(trunc(n.task || n.issue_title || n.briefing || n.title || "", 120))}</span> <span class="touched" title="생성 시각 ${esc(fmtTime(n.created_at))}">생성 ${esc(fmtAgo(n.created_at))}</span></div>`).join("")}</div>` : "")
    : "";
}
/* A click on a card of the first area selects it: its buttons are drawn and
   the session's row in the tree is selected, without scrolling to it. */
function pickCard(name) {
  if (st.card !== name) { st.card = name; renderNow(); }
  select(`s:${name}`, { scroll: false });
}

/* ---------- selection ---------- */
function focusTree() { const t = $("#tree"); if (document.activeElement !== t) t.focus({ preventScroll: true }); }
function select(id, opts) {
  id = rowId(id);   // a hosted session selects its bundle's row
  if (!id) return false;
  const was = document.querySelector(".row.sel");
  if (was) { was.classList.remove("sel"); was.setAttribute("aria-selected", "false"); }
  st.selected = id; remember();
  const el = document.querySelector(`.row[data-id="${CSS.escape(id)}"]`);
  if (el) { el.classList.add("sel"); el.setAttribute("aria-selected", "true"); if (!opts || opts.scroll !== false) el.scrollIntoView({ block: "nearest" }); }
  return true;
}
function step(d) {
  if (!st.rows.length) return;
  const i = st.rows.findIndex((r) => r.node.id === st.selected);
  const next = st.rows[Math.max(0, Math.min(st.rows.length - 1, (i < 0 ? 0 : i) + d))];
  select(next.node.id);
}
async function setOpen(row, open) {
  const n = row.node;
  if (n.pruned || n.wasPruned) {
    if (open) {
      st.openPruned.add(n.id);
      try { await ensureFull(); } catch (exc) { st.openPruned.delete(n.id); st.note = `가지를 펼치지 못했습니다: ${exc.message}`; }
    } else st.openPruned.delete(n.id);
  } else if (open) st.folded.delete(n.id); else st.folded.add(n.id);
  render();
  select(n.id);
}
/* e / c: every branch open (the tree is read unpruned), every branch folded. */
async function expandAll() {
  st.allOpen = true; st.folded.clear(); st.openPruned.clear();
  await load(true);
}
async function collapseAll() {
  st.allOpen = false; st.openPruned.clear();
  await load(true);
  const walk = (node) => { const n = display(node); if ((n.children || []).length) { st.folded.add(n.id); n.children.forEach(walk); } };
  ((st.tree && st.tree.roots) || []).forEach(walk);
  render();
}
function across(right) {
  const row = rowOf(st.selected);
  if (!row) return;
  if (right) {
    if (row.expandable && row.closed) setOpen(row, true);
    else if (row.kids) step(1);
  } else if (row.expandable && !row.closed) setOpen(row, false);
  else if (row.parent) select(row.parent);
}

/* ---------- bundle summaries ---------- */
/* Asked for only here, when the person opens a bundle's summary (ASSIGN 5):
   the request is an LLM call. A bundle that has one is just shown. */
async function toggleBundle(id, force) {
  const row = rowOf(id);
  if (!row) return;
  if (!force && st.bundleOpen.has(id)) { st.bundleOpen.delete(id); render(); return; }
  st.bundleOpen.add(id);
  const key = `${st.view}|${id}`;
  if (force || !bundleOf(row.node).summary) {
    st.bundles.set(key, { loading: true });
    render();
    try {
      const body = { node: id, view: st.view };
      if (force) body.force = true;
      const got = await request("tree/bundles", body);
      st.bundles.set(key, { summary: got.summary || null, error: got.summary ? "" : "요약이 없습니다." });
    } catch (exc) {
      st.bundles.set(key, { error: ERR_KO[exc.code] ? exc.message : `요약 요청 실패: ${exc.message}` });
    }
  }
  render();
}

/* ---------- touches and the stack ---------- */
async function touch(session, kind) {
  try {
    const got = await request("touch", { session, kind });
    st.stack = { focus: got.focus, entries: got.entries || [], removed: got.removed || [] };
    renderNow();
  } catch (exc) {
    st.note = `닿음을 기록하지 못했습니다(${session}): ${exc.message}`;
    renderTop();
  }
  load(true);
}
async function removeEntry(session) {
  try { st.stack = await request("stack/remove", { session }); st.note = ""; }
  catch (exc) { st.note = `stack에서 빼지 못했습니다(${session}): ${exc.message}`; }
  load(true);
}

/* ---------- the item panel (o) ---------- */
/* Where an event lives in the dashboard: the session page with that pane
   enlarged (the timeline page's panelFocus). A gate opens the run pane -- the
   event row carries the run's scope and not its directory, so the run's own
   page (#/wf/<scope>|<cwd>) cannot be addressed from here. */
function eventFocus(ev) {
  const data = ev.data || {};
  if (ev.kind === "qa") return { pane: "qa", qid: ev.key };
  if (ev.kind === "thread" || ev.kind === "thread_ask") {
    const tid = ev.container || data.thread;
    return tid ? { pane: "threads", tid } : null;
  }
  if (ev.kind === "plan") return { pane: "plan" };
  if (ev.kind === "gate") return { pane: "run" };
  return null;
}
function eventHtml(session, ev) {
  const f = eventFocus(ev);
  const who = ev.author === "user" ? "사용자" : ev.author === "session" ? ev.author_name || "다른 세션" : "에이전트";
  const state = !ev.needs_answer ? ""
    : ev.status === "open" || ev.status === "stale" ? `<span class="estate waiting">미응답</span>`
      : `<span class="estate">${esc(ev.status)}${ev.answer ? ` — ${esc(trunc(ev.answer, 160))}` : ""}</span>`;
  const ref = esc(ev.ref || ev.key || "");
  const link = f
    ? `<a href="#" class="ev-link" data-win="${esc(session)}" data-focus="${esc(JSON.stringify(f))}" title="세션 창에서 ${esc(PANEL_LABEL[f.pane])}을 열고 이 항목으로 이동합니다">${ref}</a>`
    : `<code>${ref}</code>`;
  return `<li class="ev" data-event="${esc(ev.key || "")}"><span class="ek">${esc(EVENT_LABEL[ev.kind] || ev.kind)}</span> ${link} <span class="ewho">${esc(who)}</span> <span class="etime">${esc(fmtTime(ev.ts))}</span>
    <div class="quote">${esc(ev.quote || ev.title || "")}</div>${state}</li>`;
}
function segmentHtml(p, seg) {
  const open = p.openSegs.has(seg.id), detail = p.details.get(seg.id);
  const events = (p.data.events || []).filter((e) => e.segment_id === seg.id);
  const title = seg.title || (seg.status === "open" ? "열린 구간(요약 전)" : "요약 없음");
  let body = "";
  if (open) {
    const f = detail && detail.summary ? detail.summary.fields || detail.summary : null;
    if (detail && detail.loading) body += `<div class="note">구간 요약을 읽는 중…</div>`;
    else if (detail && detail.error) body += `<div class="note bad">${esc(detail.error)}</div>`;
    else if (f) {
      body += `<div class="seg-sum">${esc(f.summary || "")}</div>`
        + (list(f.decisions).length ? `<div class="sub">정한 것</div><ul>${list(f.decisions).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : "")
        + (list(f.open).length ? `<div class="sub">기다리는 것</div><ul class="open">${list(f.open).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : "");
    } else body += `<div class="note">이 구간의 요약이 없습니다.</div>`;
    body += events.length ? `<div class="sub">사건 ${events.length}건</div><ul class="events">${events.map((e) => eventHtml(p.session, e)).join("")}</ul>` : `<div class="note">이 구간의 사건이 없습니다.</div>`;
  }
  return `<div class="seg${open ? " open" : ""}" data-seg="${seg.id}"><button class="seg-head" data-seg-toggle="${seg.id}" aria-expanded="${open}">${open ? "▾" : "▸"} <span class="ord">#${seg.ordinal}</span> ${esc(trunc(title, 80))}
    <span class="etime">${esc(fmtTime(seg.ts_start || seg.opened_at))}</span>${Number(seg.events) ? `<span class="badge">사건 ${Number(seg.events)}</span>` : ""}</button>${body}</div>`;
}
function renderPanel() {
  const box = $("#panel"), p = st.panel;
  box.hidden = !p;
  if (!p) { box.innerHTML = ""; return; }
  const close = `<button class="mini" id="panel-close" title="패널을 닫습니다 (Esc)">✕</button>`;
  if (p.kind === "group") {
    const n = p.node, b = bundleOf(n);
    box.innerHTML = `<h2><span class="ptitle">${esc(trunc(n.label || n.id, 70))}</span>${close}</h2>
      <div class="note">${esc(GROUP_LABEL[n.group_kind] || "묶음")} · 살아 있는 세션 ${Number(n.live || 0)} · 전체 ${Number(n.sessions || 0)}${n.anchor ? ` · 기준 세션 ${esc(n.anchor)}` : ""}</div>
      ${b.summary ? `<div class="sub">${esc(b.summary.title || "공통 요약")}</div><div class="common">${esc(b.summary.common || "")}</div>${list(b.summary.differences).length ? `<ul class="diffs">${list(b.summary.differences).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}` : `<div class="note">${esc(b.error || "공통 요약이 없습니다.")}</div>${enabled() && Number(n.summarized || 0) >= 2 ? `<button class="mini" data-bundle-ask="${esc(n.id)}" title="LLM 호출 1회">공통 요약 요청</button>` : ""}`}
      <div class="sub">자식 ${(n.children || []).length}개</div><ul>${(n.children || []).map((c) => `<li><button class="link" data-select="${esc(c.id)}">${esc(trunc(c.kind === "session" ? c.session : c.label || c.id, 70))}</button></li>`).join("")}</ul>`;
    return;
  }
  let html = `<h2><span class="ptitle">${esc(p.session)}</span><button class="mini" data-win="${esc(p.session)}" title="세션 창을 엽니다 (Shift+O)">세션 창</button>${close}</h2>`;
  if (p.loading) html += `<div class="note">세션 기록을 읽는 중…</div>`;
  else if (p.error) html += `<div class="note bad">세션 기록을 읽지 못했습니다: ${esc(p.error)}</div>`;
  else {
    const d = p.data, sum = d.summary ? d.summary.fields || d.summary : null;
    const known = st.sessions.get(p.session);
    html += sum ? `<div class="goal">${esc(sum.goal || "")}</div>${sum.state ? `<div class="state">${esc(sum.state)}</div>` : ""}` : (known ? fallbackHtml(known) + sumStateHtml(known) : "") || `<div class="nosum">누적 요약 없음</div>`;
    const un = d.unanswered || [];
    if (un.length) html += `<div class="sub">미응답 질문 ${un.length}건</div><ul class="events">${un.map((e) => eventHtml(p.session, e)).join("")}</ul>`;
    const segs = [...(d.segments || [])].reverse();
    html += `<div class="sub">구간 ${segs.length}개</div>` + (segs.length ? segs.map((s) => segmentHtml(p, s)).join("") : `<div class="note">구간이 없습니다. 이 세션은 아직 요약되지 않았습니다.</div>`);
    const loose = (d.events || []).filter((e) => e.segment_id == null);
    if (loose.length) html += `<div class="sub">구간에 붙지 않은 사건 ${loose.length}건</div><ul class="events">${loose.map((e) => eventHtml(p.session, e)).join("")}</ul>`;
  }
  box.innerHTML = html;
}
async function toggleSegment(id) {
  const p = st.panel;
  if (!p || p.kind !== "session") return;
  if (p.openSegs.has(id)) { p.openSegs.delete(id); renderPanel(); return; }
  p.openSegs.add(id);
  if (!p.details.has(id)) {
    p.details.set(id, { loading: true });
    renderPanel();
    try { p.details.set(id, await request(`sessions/${encodeURIComponent(p.session)}/segments/${id}`)); }
    catch (exc) { p.details.set(id, { error: `구간을 읽지 못했습니다: ${exc.message}` }); }
    if (st.panel !== p) return;
  }
  renderPanel();
}
/* o: the selected item's panel. A session's panel records a `panel` touch;
   a bundle's panel is about no one session and records nothing. */
async function openPanel(node) {
  if (!node) return;
  if (node.host) node = node.host;   // a row standing for its session opens that session (A3)
  if (node.kind !== "session") { st.panel = { kind: "group", node }; renderPanel(); return; }
  const p = (st.panel = { kind: "session", session: node.session, loading: true, data: null, openSegs: new Set(), details: new Map() });
  renderPanel();
  touch(node.session, "panel");
  try {
    p.data = await request(`sessions/${encodeURIComponent(node.session)}`);
    p.loading = false;
  } catch (exc) { p.loading = false; p.error = exc.message; }
  if (st.panel !== p) return;
  renderPanel();
  const latest = p.data && (p.data.segments || []).slice(-1)[0];
  if (latest) toggleSegment(latest.id);
}
function closePanel() { st.panel = null; renderPanel(); focusTree(); }

/* ---------- moving a node ---------- */
const MOVABLE = /^(s:|g:topic:|g:user:|g:issue:)/;
const TARGET = /^(s:|g:session:|g:topic:|g:user:|g:issue:)/;
function startMove(node) {
  if (!node) return;
  if (node.host) node = node.host;   // moving a session's row moves the session
  if (st.view !== "unified") { st.note = "노드 이동은 통합 보기에서만 기록합니다."; renderTop(); return; }
  if (!MOVABLE.test(node.id)) { st.note = "이 묶음은 옮길 수 없습니다(세션에 딸린 묶음은 그 세션을 옮깁니다)."; renderTop(); return; }
  st.move = node.id; st.note = "";
  render();
}
function renderMove() {
  const bar = $("#movebar");
  bar.hidden = !st.move;
  if (!st.move) { bar.innerHTML = ""; return; }
  const row = rowOf(st.move), n = row && (row.node.host || row.node);
  bar.innerHTML = `<span><b>${esc(trunc(n ? (n.kind === "session" ? n.session : n.label) : st.move, 50))}</b>을(를) 옮길 자리를 고르세요: 행을 누르거나 선택한 뒤 Enter</span>
    <button class="mini" id="move-root">최상위로</button>
    <input id="move-label" type="text" placeholder="새 묶음 라벨" maxlength="80"><button class="mini" id="move-new">새 묶음으로</button>
    <button class="mini" id="move-cancel">취소 (Esc)</button>`;
}
async function finishMove(body) {
  const node = st.move;
  if (!node) return;
  if (body.parent && body.parent !== "root" && !TARGET.test(body.parent)) { st.note = "그 노드 아래로는 옮길 수 없습니다."; renderTop(); return; }
  if (body.parent === node || (body.parent && rowId(node) && rowId(body.parent) === rowId(node))) { st.note = "자기 자신 아래로는 옮길 수 없습니다."; renderTop(); return; }
  st.move = null;
  try {
    const got = await request("tree/move", { node, ...body });
    st.note = `이동을 기록했습니다: ${node} → ${got.parent || "최상위"}`;
  } catch (exc) { st.note = `이동하지 못했습니다: ${exc.message}`; }
  await load(true);
  select(node);
  focusTree();
}
function cancelMove() { st.move = null; render(); focusTree(); }

/* ---------- session window (Shift+O) ----------
   The dashboard's own session page (#/s/<name>) in a frame over this page,
   as on the timeline page (web/static/timeline/app.js, th-4c735a): one
   dashboard frame is loaded at the first open and kept; opening shows it and
   changes its hash, closing hides it and sends it back to #/. The frame
   shares localStorage with the person's dashboard tabs, so the session tab
   list is not written from inside it and a pane layout set for a panel link
   is written back when the window closes. Closing: Escape, a click outside
   the window, or ✕; Escape typed in the frame closes only when it is not
   going to the terminal or a text field there. */
const FRAME_STYLE = `#sidebar, #rail-split, #mobile-top, #mobile-bottom, #mobile-tabs, #notices, #session-tabs { display: none !important; }
#main { width: 100% !important; }`;
const dashUrl = (session) => `${DASH.href}#/s/${encodeURIComponent(session)}`;
function dashKeys() { return { tabs: `claunch_session_tabs:${DASH_PATH}`, lay: `claunch_sesslayout:${DASH_PATH}` }; }
function readJSON(k, dflt) { try { return JSON.parse(localStorage.getItem(k) || "null") ?? dflt; } catch { return dflt; } }
function snapshotDash(session) {
  try {
    const k = dashKeys(), lay = readJSON(k.lay, {});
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
    const k = dashKeys(), lay = readJSON(k.lay, {});
    lay[session] = { ...(lay[session] || {}), split: true, pane: focus.pane, max: true, float: false };
    localStorage.setItem(k.lay, JSON.stringify(lay));
  } catch { /* storage off: the pane is opened after load instead */ }
}
function applyFocus(w, session, focus) {
  if (typeof w.setSessLayout !== "function" || typeof w.sessLayoutFor !== "function") return false;
  if (focus.pane === "qa") w.QaPane?.reveal(session, focus.qid);
  if (focus.pane === "threads") w.ThreadsPane?.focus(session, focus.tid);
  const now = w.sessLayoutFor(session);
  if (!(now.split && now.pane === focus.pane && now.max)) w.setSessLayout(session, { split: true, pane: focus.pane, max: true });
  return true;
}
function winShell(session, focus) {
  return `<b>${esc(session)}</b>${focus ? ` <span class="badge">${esc(PANEL_LABEL[focus.pane] || focus.pane)}</span>` : ""}
    <span class="win-task" id="win-note"></span>
    <a class="win-act" id="win-expand" target="_top" href="${esc(dashUrl(session))}" title="대시보드의 이 세션 페이지로 이동합니다">확대 ↗</a>
    <button class="win-act" id="win-close" title="닫기 (Esc, 창 밖 클릭)">✕</button>`;
}
function frameKeys(doc) {
  doc.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !st.win) return;
    const t = e.target;
    const typing = t && t.closest && t.closest(".xterm, textarea, input, select, [contenteditable=true], dialog[open]");
    if (!typing) closeWin();
  });
}
function ensureWarm() {
  if (st.warm) return st.warm;
  const box = document.createElement("div");
  box.id = "win-backdrop";
  box.className = "win-off";
  box.innerHTML = `<div id="win" role="dialog"><div class="win-bar" id="win-bar"></div>
    <iframe id="win-frame" src="${esc(DASH.href)}#/" title="claunch 대시보드"></iframe></div>`;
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
  if (!session) return;
  closeWin(true);
  const warm = ensureWarm();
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
  touch(session, "open");
}
function closeWin(quiet) {
  if (!st.win) return;
  const r = st.winRestore;
  st.winRestore = null;
  const warm = st.warm;
  if (warm) {
    warm.box.classList.add("win-off");
    // back to the dashboard's home: the session's terminal is let go while hidden
    try { warm.frame.contentWindow.location.hash = "#/"; } catch { /* gone */ }
  }
  restoreDash(r);
  st.win = null;
  if (!quiet) focusTree();  // the window took the keyboard; give it back
}

/* ---------- input ---------- */
document.addEventListener("click", (e) => {
  const t = e.target instanceof Element ? e.target : null;
  if (!t) return;
  const hit = (attr) => t.closest(`[${attr}]`);
  let b;
  if ((b = hit("data-win"))) {
    e.preventDefault();
    let focus = null;
    try { focus = b.dataset.focus ? JSON.parse(b.dataset.focus) : null; } catch { focus = null; }
    openWin(b.dataset.win, focus);
    return;
  }
  if ((b = t.closest(".view-btn"))) { setView(b.dataset.view); return; }
  if (t.closest("#reload")) { st.note = ""; load(true).then(focusTree); return; }
  if (t.closest("#expand-all")) { expandAll().then(focusTree); return; }
  if (t.closest("#collapse-all")) { collapseAll().then(focusTree); return; }
  if (t.closest("#more-rows")) { st.rowLimit += ROW_CAP; render(); focusTree(); return; }
  if (t.closest("#panel-close")) { closePanel(); return; }
  if (t.closest("#move-root")) { finishMove({ parent: "root" }); return; }
  if (t.closest("#move-cancel")) { cancelMove(); return; }
  if (t.closest("#move-new")) {
    const label = ($("#move-label").value || "").trim();
    if (label) finishMove({ new_group: label }); else $("#move-label").focus();
    return;
  }
  if ((b = hit("data-toggle"))) { const row = rowOf(b.dataset.toggle); if (row) setOpen(row, row.closed).then(focusTree); return; }
  if ((b = hit("data-bundle-refresh"))) { toggleBundle(b.dataset.bundleRefresh, true).then(focusTree); return; }
  if ((b = hit("data-bundle-ask"))) { toggleBundle(b.dataset.bundleAsk, true).then(renderPanel); return; }
  if ((b = hit("data-bundle"))) { select(b.dataset.bundle, { scroll: false }); toggleBundle(b.dataset.bundle).then(focusTree); return; }
  if ((b = hit("data-seg-toggle"))) { toggleSegment(Number(b.dataset.segToggle)); return; }
  if ((b = hit("data-panel"))) { const row = rowOf(`s:${b.dataset.panel}`); openPanel(row ? row.node : { kind: "session", session: b.dataset.panel }); return; }
  if ((b = hit("data-remove"))) { removeEntry(b.dataset.remove); return; }
  if ((b = hit("data-more"))) {
    const which = b.dataset.more;
    if (which === "stack") st.stackAll = !st.stackAll;
    else if (which === "recent") st.recentAll = !st.recentAll;
    else if (which === "fresh") st.freshOpen = !st.freshOpen;
    renderNow();
    return;
  }
  if ((b = hit("data-select"))) { const c = b.closest("[data-card]"); if (c && st.card !== c.dataset.card) { st.card = c.dataset.card; renderNow(); } if (!select(b.dataset.select)) { st.note = "그 세션은 지금 아래 트리에 보이지 않습니다(접어 둔 가지나 제외된 가지 안에 있습니다). 「전체 펼치기」로 표시할 수 있습니다."; renderTop(); } focusTree(); return; }
  if ((b = hit("data-card")) && !t.closest("button, a, input")) { pickCard(b.dataset.card); return; }
  if ((b = t.closest(".row"))) {
    const id = b.dataset.id;
    if (st.move && id !== rowId(st.move)) { finishMove({ parent: id }); return; }
    select(id, { scroll: false });
    focusTree();
  }
});
document.addEventListener("dblclick", (e) => {
  const row = e.target instanceof Element && e.target.closest(".row");
  if (row && !st.move) { const r = rowOf(row.dataset.id); if (r) openPanel(r.node); }
});
$("#quiet").addEventListener("change", (e) => { st.quiet = e.target.checked; remember(); st.openPruned.clear(); st.rowLimit = ROW_CAP; load(true).then(focusTree); });
function setView(view) {
  if (!VIEWS.includes(view) || view === st.view) { focusTree(); return; }
  st.view = view; remember();
  st.move = null; st.note = ""; st.openPruned.clear(); st.bundleOpen.clear(); st.rowLimit = ROW_CAP;
  load(true).then(focusTree);
}
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (st.win) { closeWin(); return; }
    if (st.move) { cancelMove(); return; }
    if (st.panel) { closePanel(); return; }
    return;
  }
  if (e.target instanceof Element && e.target.closest("textarea,input,select")) return;
  if (e.ctrlKey || e.metaKey || e.altKey || st.win) return;
  const row = rowOf(st.selected), node = row && row.node;
  if (e.key === "o" || e.key === "O") {
    // o: the selected item's panel; Shift+O: the session window
    if (!node) return;
    if (e.key === "O") openWin(sessionOf(node), null); else openPanel(node);
    return;
  }
  if (e.key === "ArrowDown" || e.key === "j" || e.key === "J") { e.preventDefault(); step(1); return; }
  if (e.key === "ArrowUp" || e.key === "k" || e.key === "K") { e.preventDefault(); step(-1); return; }
  if (e.key === "ArrowRight") { e.preventDefault(); across(true); return; }
  if (e.key === "ArrowLeft") { e.preventDefault(); across(false); return; }
  if (e.key === "m" || e.key === "M") { startMove(node); return; }
  if (e.key === "e" || e.key === "E") { expandAll().then(focusTree); return; }
  if (e.key === "c" || e.key === "C") { collapseAll().then(focusTree); return; }
  if (e.key === "Enter" && st.move && node && node.id !== rowId(st.move)) { e.preventDefault(); finishMove({ parent: node.id }); }
});

/* ---------- boot ---------- */
load(true).then(() => { focusTree(); window.ctxsumPage = { st, load }; document.documentElement.dataset.booted = "1"; });
// no poll while the dashboard shows another page (a hidden frame has no width)
setInterval(() => { if (!document.hidden && window.innerWidth > 0 && !st.move) load(false); }, POLL_MS);
