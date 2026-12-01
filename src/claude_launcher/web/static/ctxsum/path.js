/* The attention path page (claunch-5cijd.12, .17): where the person looked
   over a focus range they pick (RANGES, 1h to 168h; th-6b1831 m-678fc43f),
   drawn as the reference picture (th-dc1fb9, th-6b1831 m-e38ecf6f) draws a
   flow -- the range as one tree (th-6b1831 m-44dd829d).

   x is time over the range, linear and fitted to the screen's width, with
   the present at the right end; a silence of the person longer than
   IDLE_GAP folds to one narrow band. Every visited session is a row; the rows are
   the spawn tree in depth-first order (orderRows), so a child sits under
   its parent and forks off the parent's row with a curve where it was
   spawned. A row's line kind is the session's estimated state; the
   highlighted path runs through the person's nodes in order, the whole range
   as one line; on a row, nodes of one shape closer than MERGE_PX are one
   (×N). A row ends with its last node's label (and ▏ when the
   session exited); sessions the path did not pass through fold into their
   nearest visited ancestor's row (+N); spawns of those, waits and reference
   edges are small marks on the row, the detail in their tooltip.
   docs/context-summary.md 「주의 경로 화면」 is the rule this file implements.

   Read only, from four existing APIs (no store of its own):
     GET /api/attention/events   the person's events (claunch-5cijd.11)
     GET /api/refgraph/edges     reference edges, with owners=1 (claunch-5cijd.15)
     GET /api/refgraph/stats     edge counts per rel and the unresolved tally
     GET /api/timeline/view      open decisions and activity per session
                                 (shape=path; shape=waits first, for the list),
                                 and user_waits: the person's thread messages
                                 no agent answered (claunch-5cijd.27)

   The branch state (working / waiting on the person / idle) is an
   estimate: the daemon keeps no history of a session's state
   (claunch-vzg5l). Waiting is a decision of the timeline opened in the
   period and open over that span; working is a span where the session's
   timeline activity comes at most BUSY_GAP apart; the rest is idle. The
   legend says so.

   What is pure (buildModel, makeAxis, orderRows, crossings, classify,
   laneStates) is exposed on
   window.attnPath so the browser harness (tests/web/attnpath_browser.cjs)
   measures the same code that draws. */
"use strict";
(function () {

/* Activity this close together counts as one working span (seconds). The
   one place the estimate's threshold lives (th-ae189f m-1e5734fd). */
const BUSY_GAP = 600;
/* The focus range (th-6b1831 m-678fc43f): the presets in hours, the one a
   first visit opens with. ?range=<hours> picks one; the last pick is kept
   in localStorage. */
const RANGES = [1, 3, 6, 12, 24, 72, 168];
const RANGE_DEFAULT = 1;
/* The time axis: linear over the range, the picture as wide as the screen
   leaves it (at least MIN_W px); a silence of the person longer than
   IDLE_GAP folds to GAP_PX. */
const MIN_W = 600;
/* The path's line is drawn for a range of at most this many hours; a longer
   range keeps the nodes (the visits) and drops the moves between rows,
   which cross tens of rows there (th-ae189f m-ae9201c8, option E;
   th-6b1831 m-7111bc12). */
const PATH_MAX_HOURS = 6;
/* Where the line is drawn, every move between two rows is drawn, however
   many rows lie between them (claunch-5cijd.26, th-8ee12f m-757ea7c1; it
   replaces option D's jump marks, th-6b1831 m-7111bc12). Two vertical
   moves closer than JUMP_X px in x whose rows overlap read as one line, so
   the later one steps aside by JUMP_X px, at most MOVE_LANES steps either
   way. */
const JUMP_X = 4;           // px: vertical moves this close in x read as one line
const MOVE_LANES = 6;
/* the axis' tick steps (seconds) and the least room between two ticks */
const TICK_STEPS = [300, 600, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400];
const TICK_PX = 60;
const IDLE_GAP = 600;
const GAP_PX = 30;
const GAP_SHARE = 0.2;     // the folds' share of the width at most
const MERGE_PX = 14;       // two nodes of one shape on a row closer than this are one (×N)
/* The order of a parent's children: "branch" (the latest fork on top) or
   "attention" (the latest attention on top). See orderRows. */
const CHILD_ORDER = "branch";
const ROW_DY = 46;         // px between two rows
/* A session the path did not pass through still has a row of its own when
   a drawn row is its ancestor, thinner than a visited one: THIN_DY px from
   the row above it (claunch-5cijd.26 d26-spawnmark). */
const THIN_DY = 24;
const NAME_W = 170;        // px of the row-name column (it does not scroll)
const LEFT_PAD = 24;       // px of the picture before its first time
const RIGHT = 290;         // room for the last node's label (LABEL_CHARS wide)
const TOP = 40;            // px above the first row (the axis' labels)
const BRANCH_LEAD = 18;    // px of a row before its first node
const FORK_DX = 16;        // px a fork curve takes from the parent row to its own
const MARK_DX = 10;        // px between two marks under one row
const LABEL_CHARS = 24;    // a node label's length; the whole is in the tooltip

/* The rels drawn when the page opens, from the day's counts measured on
   the live daemon (2026-11-18: spawned 89, blocks 2, model 7 on; mentions
   114, assigned 63, committed 27, parent_of 12 off). The rest are a click
   away in the legend. */
const DEFAULT_RELS = ["spawned", "blocks", "decides", "fixes", "follows", "caused-by"];
/* A respond in one of these panes is an approval that cannot be taken back:
   a gate/ask answer moves a run, spawn/kill create or end a session, a plan
   or run choice is acted on at once. Thread and QA answers are messages the
   person can follow with another. */
const IRREVERSIBLE_PANES = new Set(["ask", "gate", "spawn", "kill", "plan", "run", "approval"]);
const READ_KINDS = new Set(["session.open", "session.focus", "tile.focus", "tile.click",
  "tile.maximize", "panel.open", "panel.focus", "notice.click"]);
const CHANGE_KINDS = new Set(["terminal.input", "notice.dismiss", "respond"]);
const PANE_KO = { threads: "thread", thread: "thread", qa: "QA", plan: "plan", run: "run", wrapup: "마무리",
  beadstree: "보드", ask: "게이트", gate: "게이트", spawn: "spawn 승인", kill: "kill 승인", terminal: "터미널",
  canvas: "캔버스", fault: "오류" };
const SOURCE_KO = { thread: "thread", ask: "게이트", gate: "게이트", wrapup: "마무리", kill: "kill",
  plan: "plan", qa: "QA", spawn: "spawn", mine: "내 메시지" };

/* Where the page is drawn, set by mount() (claunch-5cijd.19): the element it
   draws in (the standalone page's <body>, or the dashboard panel's body),
   the element that scrolls it (null: the window), the element a popover is
   placed in, the element its listeners sit on, and the URL parameters. One
   mount at a time: the dashboard has one panel. */
const env = { root: document.documentElement, scroller: null, popHost: null, listen: document,
  standalone: true, params: () => new URLSearchParams(location.search), treeHref: "tree.html" };
const $ = (sel) => env.root.querySelector(sel);
const viewY = () => (env.scroller ? env.scroller.scrollTop : window.scrollY);
const setViewY = (y) => { if (env.scroller) env.scroller.scrollTop = y; else window.scrollTo(0, y); };
const viewTop = () => (env.scroller ? env.scroller.getBoundingClientRect().top : 0);
const viewH = () => (env.scroller ? env.scroller.clientHeight : window.innerHeight);
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const trunc = (s, n) => { s = String(s == null ? "" : s); return s.length > n ? `${s.slice(0, n - 1)}…` : s; };
const toEpoch = (v) => (v == null ? null : typeof v === "number" ? v : (Date.parse(v) / 1000) || null);
const hhmm = (t) => { const d = new Date(t * 1000); return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; };
const mmdd = (t) => { const d = new Date(t * 1000); return `${d.getMonth() + 1}/${d.getDate()}`; };
function span(sec) {
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}시간 ${m}분` : `${m}분`;
}

let DASH = new URL("../../", location.href);
let API = new URL("api/", DASH).href;

/* ------------------------------------------------------------------ */
/* the range                                                          */
/* ------------------------------------------------------------------ */
function rangeOf(param, saved) {
  const pick = (v) => { const n = Number(v); return RANGES.includes(n) ? n : null; };
  return pick(param) || pick(saved) || RANGE_DEFAULT;
}
function rangeWindow(now, hours) {
  return { since: now - hours * 3600, until: now, hours };
}

/* ------------------------------------------------------------------ */
/* pure model                                                         */
/* ------------------------------------------------------------------ */
/* The node an event draws: read (○), change (◆), irreversible (red ◆),
   exit (▏), spawn (a branch, no node of its own). */
function classify(e) {
  if (e.kind === "session.exit") return "exit";
  if (e.kind === "session.spawn") return "spawn";
  if (e.kind === "respond") {
    // the timeline also closes a thread the person only read (by: …읽음)
    if ((e.refs || []).some((r) => r.startsWith("by:") && r.endsWith("읽음"))) return "read";
    return IRREVERSIBLE_PANES.has(e.pane) ? "irreversible" : "change";
  }
  if (CHANGE_KINDS.has(e.kind)) return "change";
  if (READ_KINDS.has(e.kind)) return "read";
  return "read";
}
const isPerson = (e) => e.src !== "daemon" && !!e.session;

function nodeLabel(e) {
  const pane = PANE_KO[e.pane] || e.pane || "";
  switch (e.kind) {
    case "session.open": return "세션 열기";
    case "session.focus": return "터미널";
    case "tile.focus": case "tile.click": case "tile.maximize": return "타일";
    case "panel.open": case "panel.focus": return pane || "패널";
    case "notice.click": return `알림${pane ? ` · ${pane}` : ""}`;
    case "notice.dismiss": return "알림 닫기";
    case "terminal.input": return "입력";
    case "respond": {
      const shape = classify(e);
      return shape === "read" ? `읽음 · ${pane}` : shape === "irreversible" ? `승인 · ${pane}` : `답 · ${pane}`;
    }
    default: return e.kind;
  }
}

function merge(spans) {
  const out = [];
  for (const [a, b] of spans.sort((p, q) => p[0] - q[0])) {
    const last = out[out.length - 1];
    if (last && a <= last[1]) last[1] = Math.max(last[1], b);
    else out.push([a, b]);
  }
  return out;
}

/* The lane's line pieces over [start, end]: waiting over working over
   idle. `waits` and `active` are epoch-second spans. */
function laneStates(start, end, waits, activity) {
  const times = [...activity].sort((a, b) => a - b);
  const work = [];
  for (let i = 0; i < times.length; i++) {
    work.push([times[i] - 60, times[i] + 60]);
    if (i + 1 < times.length && times[i + 1] - times[i] <= BUSY_GAP) work.push([times[i], times[i + 1]]);
  }
  const w = merge(waits.map(([a, b]) => [Math.max(a, start), Math.min(b, end)]).filter(([a, b]) => b > a));
  const k = merge(work.map(([a, b]) => [Math.max(a, start), Math.min(b, end)]).filter(([a, b]) => b > a));
  const cuts = new Set([start, end]);
  for (const [a, b] of [...w, ...k]) { cuts.add(a); cuts.add(b); }
  const pts = [...cuts].sort((a, b) => a - b);
  const inside = (list, t) => list.some(([a, b]) => t >= a && t < b);
  const pieces = [];
  for (let i = 0; i + 1 < pts.length; i++) {
    const a = pts[i], b = pts[i + 1], mid = (a + b) / 2;
    const state = inside(w, mid) ? "wait" : inside(k, mid) ? "work" : "idle";
    const last = pieces[pieces.length - 1];
    if (last && last.state === state && last.t1 === a) last.t1 = b;
    else pieces.push({ t0: a, t1: b, state });
  }
  return pieces;
}

/* ------------------------------------------------------------------ */
/* the time axis                                                      */
/* ------------------------------------------------------------------ */
/* x of a time over [t0, until], linear, `width` px from the first time
   to the last, a silence of the person longer than IDLE_GAP folded to
   GAP_PX whatever its length (narrower when many folds would take more
   than GAP_SHARE of the width). `gaps` are the person's silences,
   epoch-second spans. */
function makeAxis(t0, until, gaps, width) {
  const cut = new Set([t0, until]);
  for (const [a, b] of gaps) { cut.add(a); cut.add(b); }
  const pts = [...cut].filter((t) => t >= t0 && t <= until).sort((a, b) => a - b);
  const pieces = [];
  let live = 0, folded = 0;
  for (let i = 0; i + 1 < pts.length; i++) {
    const a = pts[i], b = pts[i + 1];
    const gap = gaps.find(([ga, gb]) => a >= ga && b <= gb);
    pieces.push({ a, b, gap });
    if (gap) folded += 1; else live += b - a;
  }
  // the folds take GAP_PX each, all of them at most GAP_SHARE of the width
  const W = Math.max(MIN_W, width);
  const gapN = new Set(pieces.filter((p) => p.gap).map((p) => p.gap)).size;
  const gapPx = gapN ? Math.min(GAP_PX, (W * GAP_SHARE) / gapN) : 0;
  const pxPerSec = Math.max(1e-6, (W - gapN * gapPx) / Math.max(1, live));
  const segs = [];
  let x = LEFT_PAD;
  for (const { a, b, gap } of pieces) {
    const px = gap ? gapPx * ((b - a) / (gap[1] - gap[0])) : (b - a) * pxPerSec;
    segs.push({ a, b, x0: x, x1: x + px, gap: !!gap });
    x += px;
  }
  const xOf = (t) => {
    if (t <= t0) return LEFT_PAD;
    for (const sg of segs) if (t <= sg.b) return sg.x0 + ((t - sg.a) / Math.max(1e-9, sg.b - sg.a)) * (sg.x1 - sg.x0);
    return x;
  };
  return { t0, until, xOf, end: x, segs, pxPerSec };
}

/* ------------------------------------------------------------------ */
/* the rows                                                           */
/* ------------------------------------------------------------------ */
/* The visited sessions as a tree: a session's parent is its nearest
   visited ancestor on the spawn chain. Rows are the tree in depth-first
   order, so a parent comes before its children (a topological order of the
   spawn DAG) and a child sits right under its parent. Roots: the latest
   attention on top. Children: by CHILD_ORDER -- "branch" puts the latest
   branch point on top, which keeps every fork curve clear of the rows it
   passes (a row below the parent and above the child starts later than the
   fork); "attention" puts the latest attention on top. */
function orderRows(rows, parentOf, order) {
  const kids = new Map(rows.map((r) => [r.session, []]));
  const roots = [];
  for (const r of rows) (r.parent ? kids.get(r.parent) : roots).push(r);
  const byAttn = (a, b) => b.lastAt - a.lastAt || (a.session < b.session ? -1 : 1);
  const byBranch = (a, b) => b.bx - a.bx || byAttn(a, b);
  roots.sort(byAttn);
  const out = [];
  const walk = (r, depth) => {
    r.depth = depth;
    out.push(r);
    const ks = kids.get(r.session).sort(order === "attention" ? byAttn : byBranch);
    for (const k of ks) walk(k, depth + 1);
  };
  for (const r of roots) walk(r, 0);
  return out;
}

/* Fork curves that run through another row: the rows between a child and
   its parent that are already drawn where the curve leaves the parent. */
function crossings(rows) {
  const idx = new Map(rows.map((r, k) => [r.session, k]));
  const hits = [];
  for (const r of rows) {
    if (!r.parent) continue;
    const p = idx.get(r.parent), c = idx.get(r.session);
    for (let k = Math.min(p, c) + 1; k < Math.max(p, c); k++) {
      const o = rows[k];
      if (o.x0 < r.bx + FORK_DX && o.x1 > r.bx) hits.push(`${r.parent}>${r.session} × ${o.session}`);
    }
  }
  return hits;
}

/* data: {since, until, events, edges, owners, stats, timeline}. */
function buildModel(data, rels, opts) {
  const order = (opts && opts.order) || CHILD_ORDER;
  const fitW = (opts && opts.width) || 1000;
  const pathMax = opts && opts.pathMaxHours != null ? opts.pathMaxHours : PATH_MAX_HOURS;
  const { since, until } = data;
  const events = (data.events || []).filter((e) => e.at >= since && e.at <= until)
    .sort((a, b) => a.at - b.at || (a.id || 0) - (b.id || 0));
  const person = events.filter(isPerson);
  const parentOf = new Map();
  const spawnAt = new Map();
  for (const e of events) {
    for (const r of e.refs || []) if (r.startsWith("parent:")) parentOf.set(e.session, r.slice(7));
    if (e.kind === "session.spawn" && !spawnAt.has(e.session)) spawnAt.set(e.session, e.at);
  }
  for (const ed of data.edges || []) {
    if (ed.rel === "spawned" && ed.from.startsWith("session:") && ed.to.startsWith("session:")) {
      parentOf.set(ed.to.slice(8), ed.from.slice(8));
      const s = ed.to.slice(8);
      if (ed.at >= since && ed.at <= until && !spawnAt.has(s)) spawnAt.set(s, ed.at);
    }
  }
  // a spawn before the range: the session record still names the parent
  for (const [s, rec] of Object.entries((data.timeline || {}).sessions || {})) {
    if (rec && rec.parent && !parentOf.has(s)) parentOf.set(s, rec.parent);
  }
  const visited = new Set(person.map((e) => e.session));
  // the nearest visited ancestor
  const upTo = (n) => {
    let r = parentOf.get(n);
    const seen = new Set([n]);
    while (r && !seen.has(r)) {
      if (visited.has(r)) return r;
      seen.add(r);
      r = parentOf.get(r);
    }
    return null;
  };
  // sessions the path did not pass through: a thin row of their own under
  // the nearest drawn ancestor (d26-spawnmark); without a visited ancestor
  // they are listed under the picture
  const seenSessions = new Set();
  for (const e of events) if (e.session) seenSessions.add(e.session);
  const thin = new Set([...seenSessions].filter((s) => !visited.has(s) && upTo(s)));
  const hasRow = (s) => visited.has(s) || thin.has(s);
  // the nearest ancestor with a row, visited or thin
  const rowParent = (n) => {
    let r = parentOf.get(n);
    const seen = new Set([n]);
    while (r && !seen.has(r)) {
      if (hasRow(r)) return r;
      seen.add(r);
      r = parentOf.get(r);
    }
    return null;
  };

  const tl = data.timeline || {};
  const decisions = (tl.decisions || []).filter((d) => !d.ignored);
  const activity = (tl.events || []).concat(tl.spans || []);
  const span0 = (d) => [toEpoch(d.t), d.t_close ? toEpoch(d.t_close) : until];
  const waitsOf = (s) => decisions.filter((d) => d.session === s).map(span0)
    .filter(([a, b]) => a != null && b != null && a >= since && b > a);
  const actsOf = (s) => activity.filter((a) => a.session === s).map((a) => toEpoch(a.t)).filter((t) => t != null);

  const owner = new Map(Object.entries(data.owners || {}));
  for (const ed of data.edges || []) {
    if (!ed.from.startsWith("session:")) {
      if (ed.rel === "assigned" && ed.from.startsWith("issue:") && ed.to.startsWith("session:")) owner.set(ed.from, ed.to.slice(8));
      continue;
    }
    if (ed.rel === "committed" || ed.rel === "authored") owner.set(ed.to, ed.from.slice(8));
  }
  for (const d of tl.decisions || []) {
    const item = (d.payload && d.payload.item) || (/(ask2-[0-9a-z-]+)$/i.exec(d.key || "") || [])[1];
    if (item && d.session && !owner.has(`gate:${item}`)) owner.set(`gate:${item}`, d.session);
  }
  const sessionOf = (n) => (n.startsWith("session:") ? n.slice(8) : owner.get(n) || null);
  const on = new Set(rels || DEFAULT_RELS);
  const refs = [];
  for (const ed of data.edges || []) {
    if (!on.has(ed.rel) || ed.at < since || ed.at > until) continue;
    const a = sessionOf(ed.from), b = sessionOf(ed.to);
    if (!a || !b || a === b) continue;
    // a spawn between two drawn rows is already the fork curve
    if (ed.rel === "spawned" && hasRow(b) && rowParent(b) === a) continue;
    refs.push({ at: ed.at, rel: ed.rel, src: ed.src, conf: ed.conf, from: a, to: b, quote: ed.quote || "" });
  }

  const clean = (t) => String(t || "").replace(/^\[[^\]]*\]\s*/, "").replace(/[*`#>]/g, "").replace(/\s+/g, " ").trim();
  const byKey = new Map();
  const threadTitle = new Map();
  for (const d of tl.decisions || []) {
    if (!d.key || !d.title) continue;
    byKey.set(d.key, clean(d.title));
    const m = /^(?:tmsg|ask):(th-[0-9a-z]+):/.exec(d.key);
    if (m && (!threadTitle.has(m[1]) || threadTitle.get(m[1]).t < toEpoch(d.t)))
      threadTitle.set(m[1], { t: toEpoch(d.t), title: clean(d.title) });
  }
  const sessionInfo = (sess, e) => {
    const r = (tl.sessions || {})[sess] || {};
    const issue = ((e.refs || []).find((x) => x.startsWith("issue:")) || "").slice(6) || r.issue || "";
    const task = clean(String(r.task || "").split("\n").find((l) => l.trim() && !/^issue:/.test(l.trim())) || "");
    return [issue, task].filter(Boolean).join(" ");
  };
  const contentOf = (e) => {
    if (e.ref && byKey.has(e.ref)) return byKey.get(e.ref);
    const th = /(th-[0-9a-z]+)/.exec(e.ref || "");
    if (th && threadTitle.has(th[1])) return threadTitle.get(th[1]).title;
    return sessionInfo(e.session, e) || nodeLabel(e);
  };

  // the axis: the range, the person's silences longer than IDLE_GAP folded
  // (before the first event and after the last one too). A range without
  // any event of the person folds nothing: one fold over the whole range
  // left no unfolded second, and the scale was the width per one second
  // (claunch-5cijd.18).
  const t0 = since;
  const stamps = [since - 60, ...person.map((e) => e.at), until + 60];
  const gaps = [];
  if (person.length)
    for (let i = 1; i < stamps.length; i++) if (stamps[i] - stamps[i - 1] > IDLE_GAP) gaps.push([stamps[i - 1] + 60, stamps[i] - 60]);
  const axis = makeAxis(t0, until, gaps.filter(([a, b]) => b > a), fitW);
  const xOf = axis.xOf;

  // nodes: a run of one shape within one visit is one node (○×5); on a row,
  // two nodes of one shape closer than MERGE_PX are one too (a long range);
  // a red ◆ is never merged
  const nodes = [];
  let prev = null;
  for (const e of person) {
    const shape = classify(e);
    if (prev && prev.session === e.session && prev.shape === shape && shape !== "irreversible") {
      prev.n += 1; prev.refs = Math.max(prev.refs, (e.refs || []).length); prev.members.push(e); prev.t1 = e.at;
      continue;
    }
    prev = { at: e.at, t1: e.at, kind: e.kind, pane: e.pane, ref: e.ref, session: e.session, shape,
      label: nodeLabel(e), content: contentOf(e), refs: (e.refs || []).length, n: 1, members: [e], x: xOf(e.at) };
    nodes.push(prev);
  }
  const lastOnRow = new Map();
  const shown = [];
  for (const n of nodes) {
    const p = lastOnRow.get(n.session);
    if (p && p.shape === n.shape && n.shape !== "irreversible" && n.x - p.x < MERGE_PX) {
      p.n += n.n; p.members.push(...n.members); p.t1 = n.t1; p.refs = Math.max(p.refs, n.refs);
      n.into = p;
      continue;
    }
    lastOnRow.set(n.session, n);
    shown.push(n);
  }
  // the path: every visit in order, through the node it was merged into
  const path = [];
  for (const n of nodes) {
    const v = n.into || n;
    if (path[path.length - 1] !== v) path.push(v);
  }

  // rows
  const rowMap = new Map();
  for (const n of shown) {
    let r = rowMap.get(n.session);
    if (!r) { r = { session: n.session, nodes: [], parent: rowParent(n.session) }; rowMap.set(n.session, r); }
    r.nodes.push(n);
  }
  for (const r of rowMap.values()) {
    r.first = r.nodes[0];
    r.last = r.nodes[r.nodes.length - 1];
    r.fx = r.first.x;
    r.lastAt = r.last.t1;
  }
  // a thin row has no node: it reaches from its first record in the range
  // to its last (its exit drawn as a visited row's)
  for (const s of thin) {
    const own = events.filter((e) => e.session === s);
    const live = own.filter((e) => e.kind !== "session.exit");
    const fa = own[0].at, la = (live.length ? live[live.length - 1] : own[0]).at;
    rowMap.set(s, { session: s, nodes: [], thin: true, parent: rowParent(s), first: null, last: null, fx: xOf(fa), lastAt: la });
  }
  for (const r of rowMap.values()) {
    const exit = events.find((e) => e.kind === "session.exit" && e.session === r.session && e.at >= r.lastAt);
    r.exit = exit ? exit.at : null;
    r.x1 = r.last ? r.last.x : Math.max(xOf(r.lastAt), r.fx + 6);
    if (r.exit) r.exitX = Math.max(r.x1 + 9, xOf(r.exit));
    // where it forks off its parent: its spawn, when the spawn is drawn and
    // comes before its first node (a thin row: its first record); else just
    // before its first node -- a spawn before the range (d26-spawnmark: the
    // same rule for a thin row, the tooltip says so)
    const sp = spawnAt.get(r.session);
    const drawn = r.parent && sp != null && sp >= t0 && (r.thin ? xOf(sp) <= r.fx : xOf(sp) < r.fx - 4);
    r.bx = drawn ? xOf(sp) : r.fx - BRANCH_LEAD;
    if (r.thin) r.x1 = Math.max(r.x1, r.bx + FORK_DX + 6);
    r.spawnAt = sp != null && sp >= t0 ? sp : null;
    r.spawnBefore = r.spawnAt == null;
  }
  // thin rows with nothing in the range that asks for attention -- no
  // open wait, no irreversible approval on it, no reference drawn to or
  // from it -- and no row of their own hanging under them fold, per
  // parent, into one row (claunch-5cijd.26 SCOPE ADD 2, th-8ee12f
  // m-38f167df); a parent in opts.expanded keeps them apart. A single such
  // child keeps its own row: a fold of one is no shorter.
  const expanded = (opts && opts.expanded) || new Set();
  const noted = new Set();
  for (const d of decisions) {
    const [a, z] = span0(d);
    if (d.session && !d.t_close && a != null && a <= until && z >= since) noted.add(d.session);
  }
  for (const e of events) {
    if (classify(e) !== "irreversible") continue;
    if (e.session) noted.add(e.session);
    for (const s of thin) if ((e.ref || "").includes(s) || (e.refs || []).some((x) => x.endsWith(`:${s}`))) noted.add(s);
  }
  for (const rf of refs) { noted.add(rf.from); noted.add(rf.to); }
  const under = new Set([...rowMap.values()].map((r) => r.parent).filter(Boolean));
  const foldable = new Map();
  for (const r of rowMap.values()) {
    if (!r.thin || !r.parent || noted.has(r.session) || under.has(r.session)) continue;
    if (!foldable.has(r.parent)) foldable.set(r.parent, []);
    foldable.get(r.parent).push(r);
  }
  const foldOf = new Map();
  const foldGroups = [];
  for (const [p, kids] of foldable) {
    if (kids.length < 2) continue;
    const open = expanded.has(p);
    foldGroups.push({ parent: p, n: kids.length, expanded: open, sessions: kids.map((k) => k.session).sort() });
    if (open) { for (const k of kids) k.foldParent = p; continue; }
    kids.sort((a, b) => a.bx - b.bx || (a.session < b.session ? -1 : 1));
    const f = { session: `fold:${p}`, fold: true, thin: true, nodes: [], parent: p, members: kids, first: null, last: null,
      fx: Math.min(...kids.map((k) => k.fx)), bx: kids[0].bx, lastAt: Math.max(...kids.map((k) => k.lastAt)),
      x1: Math.max(...kids.map((k) => k.exitX || k.x1)), exit: null, spawnAt: null, spawnBefore: false };
    for (const k of kids) { rowMap.delete(k.session); foldOf.set(k.session, f); }
    rowMap.set(f.session, f);
  }
  // a row starts at its fork and reaches back to its children's forks; a
  // child seen before its parent's fork moves that fork back to it (a
  // subtree is never older than the curve it hangs from)
  const rowsAll = [...rowMap.values()];
  const startOf = (r) => {
    if (r.x0 != null) return r.x0;
    r.x0 = r.parent ? r.bx : r.fx - BRANCH_LEAD;
    for (const c of rowsAll) if (c.parent === r.session) r.x0 = Math.min(r.x0, startOf(c) - FORK_DX);
    if (r.parent && r.x0 < r.bx) { r.bx = r.x0; r.spawnAt = null; }
    return r.x0;
  };
  for (const r of rowsAll) startOf(r);
  const rows = orderRows(rowsAll, parentOf, order);
  rows.forEach((r, k) => {
    r.k = k;
    r.y = k ? rows[k - 1].y + (r.thin || rows[k - 1].thin ? THIN_DY : ROW_DY) : TOP + 22;
  });
  const by = new Map(rows.map((r) => [r.session, r]));
  // a fork whose curve would still be bending where a row between the
  // parent and the child begins moves left of that row; the parent's line
  // (and its own fork) reach back to it. A few passes settle the cascade.
  for (let pass = 0; pass < 4; pass++) {
    let moved = false;
    for (const r of rows) {
      if (!r.parent) continue;
      const p = by.get(r.parent);
      let lim = Infinity;
      for (let k = p.k + 1; k < r.k; k++) lim = Math.min(lim, rows[k].x0);
      if (r.bx + FORK_DX > lim) { r.bx = lim - FORK_DX; r.x0 = Math.min(r.x0, r.bx); r.spawnAt = null; moved = true; }
      if (r.fold) for (const k of r.members) if (k.bx + FORK_DX > lim) { k.bx = lim - FORK_DX; k.spawnAt = null; }
      if (p.x0 > r.bx) {
        p.x0 = r.bx;
        if (p.parent && p.bx > p.x0) { p.bx = p.x0; p.spawnAt = null; }
        moved = true;
      }
    }
    if (!moved) break;
  }
  for (const n of shown) n.y = by.get(n.session).y;
  const pathShown = (data.hours || (until - since) / 3600) <= pathMax;
  // every move between two rows, its vertical part at the middle of its two
  // nodes; one that would lie within JUMP_X px of a vertical move already
  // drawn over an overlapping stretch of rows steps aside by JUMP_X px
  // (0, +1, -1, +2, ... up to MOVE_LANES), so the two read as two lines
  const moves = [];
  if (pathShown) {
    const drawn = [];   // {x, y0, y1} of the vertical moves placed so far
    const clash = (x, y0, y1) => drawn.some((d) => Math.abs(d.x - x) < JUMP_X && d.y0 < y1 && y0 < d.y1);
    for (let i = 1; i < path.length; i++) {
      const a = path[i - 1], b = path[i];
      if (a.y === b.y) continue;
      const xm = (a.x + b.x) / 2, y0 = Math.min(a.y, b.y), y1 = Math.max(a.y, b.y);
      let lane = 0;
      for (let k = 1; clash(xm + lane * JUMP_X, y0, y1) && k <= 2 * MOVE_LANES; k++) lane = k % 2 ? (k + 1) / 2 : -k / 2;
      const x = xm + lane * JUMP_X;
      drawn.push({ x, y0, y1 });
      moves.push({ i, from: a, to: b, x, lane, rows: Math.abs(by.get(a.session).k - by.get(b.session).k) });
    }
  }
  // line kinds: the estimated state from the row's start to its end
  const tOfX = (px) => {
    for (const s of axis.segs) if (px <= s.x1) return s.a + ((px - s.x0) / Math.max(1e-9, s.x1 - s.x0)) * (s.b - s.a);
    return until;
  };
  const statesOf = (r) => {
    const ta = tOfX(Math.max(LEFT_PAD, r.x0)), tb = Math.max(r.lastAt, ta + 1);
    return laneStates(ta, tb, waitsOf(r.session), actsOf(r.session)).map((p) => ({
      ...p, x0: Math.max(r.x0, xOf(p.t0)), x1: Math.min(r.x1, xOf(p.t1)) }));
  };
  // a fold row has no line of its own: each child's fork and line are
  // drawn on it, one over the other
  for (const r of rows) {
    r.states = r.fold ? [] : statesOf(r);
    if (r.fold) for (const k of r.members) { k.x0 = k.bx; k.y = r.y; k.states = statesOf(k); }
  }

  // the sessions with no row, listed under the picture
  const others = new Set([...seenSessions].filter((s) => !hasRow(s)));

  // marks on a row: waits it opened, the reference edges with an end on it
  const marks = [];
  const rowOf = (s) => by.get(s) || foldOf.get(s);
  // the range's thread messages (claunch-5cijd.32): a wait drawn from one
  // carries it (its writer and thread in the wait's tooltip), and it is not
  // drawn a second time as a message mark
  const titles = tl.thread_titles || {};
  const msgOf = new Map((tl.thread_msgs || []).map((x) => {
    // the thread and the seq are in the key; a guest's carries its owner
    const [, thread, seq] = String(x.key || "").split(":");
    return [x.key, { ...x, thread, seq: Number(seq), owner: x.owner || x.session, thread_title: titles[thread] || "" }];
  }));
  const waitKeys = new Set();
  for (const d of decisions) {
    const r = rowOf(d.session);
    const [a, z] = span0(d);
    if (!r || a == null || a < since) continue;
    if (d.t_close && z - a < BUSY_GAP) continue;
    if (d.key) waitKeys.add(d.key);
    marks.push({ kind: "wait", at: a, session: r.session, open: !d.t_close, source: d.source, dur: d.t_close ? z - a : null,
      what: d.title || "", key: d.key || "", payload: d.payload || null, msg: msgOf.get(d.key) || null,
      title: `${hhmm(a)} ${SOURCE_KO[d.source] || d.source} 대기 ${d.t_close ? span(z - a) : "중"} — ${d.title || ""}` });
  }
  // every other thread message of the range, on the row of the session its
  // event is on: the writer's for a guest (d-guest A), the thread owner's
  // for the person and its agent (d-form A)
  for (const x of msgOf.values()) {
    const a = toEpoch(x.t), r = rowOf(x.session);
    if (!r || a == null || a < since || a > until || waitKeys.has(x.key)) continue;
    marks.push({ kind: "msg", at: a, session: r.session, author: x.author, writer: x.session, by: x.by || "",
      owner: x.owner || x.session, thread: x.thread, thread_title: x.thread_title || "", body: x.body || "", key: x.key,
      title: `${hhmm(a)} ${msgWho(x)} — [${x.thread_title || x.thread}] ${x.body || ""}` });
  }
  for (const rf of refs) {
    const r = by.get(rf.from) || by.get(rf.to);
    if (!r) continue;
    marks.push({ kind: "ref", at: rf.at, session: r.session, rel: rf.rel, src: rf.src, conf: rf.conf,
      from: rf.from, to: rf.to, quote: rf.quote || "", title: `${hhmm(rf.at)} ${rf.from} ${rf.rel} ${rf.to}${rf.quote ? ` — ${rf.quote}` : ""}` });
  }
  // a mark closer than MARK_DX to the row's previous one joins it (its
  // symbol stays the first one's, the tooltip lists them all), so a long
  // range never pushes marks past the row's end
  marks.sort((p, q) => p.at - q.at);
  const refCount = marks.filter((mk) => mk.kind === "ref").length;
  const lastMark = new Map();
  const kept = [];
  for (const mk of marks) {
    const r = by.get(mk.session);
    mk.x = Math.max(r.x0, Math.min(r.x1, xOf(mk.at)));
    mk.y = r.y;
    // a thread message joins only the row's previous message of the same
    // writer kind within MERGE_PX (d-form A: one shape per writer, ×N); the
    // waits and references join each other within MARK_DX
    const lane = mk.kind === "msg" ? `${mk.session}|msg|${mk.author}` : mk.session;
    const pm = lastMark.get(lane);
    if (pm && mk.x < pm.x + (mk.kind === "msg" ? MERGE_PX : MARK_DX)) { pm.n += 1; pm.titles.push(mk.title); pm.items.push({ ...mk }); continue; }
    mk.n = 1; mk.titles = [mk.title]; mk.items = [{ ...mk }];
    lastMark.set(lane, mk);
    kept.push(mk);
  }
  for (const mk of kept) {
    if (mk.n > 1) mk.title = [...mk.titles.slice(0, 12), ...(mk.n > 12 ? [`… 외 ${mk.n - 12}건`] : [])].join("\n");
    delete mk.titles;
  }
  marks.length = 0;
  marks.push(...kept);

  // the axis' ticks: the shortest step that leaves TICK_PX between two
  const step = TICK_STEPS.find((sec) => sec * axis.pxPerSec >= TICK_PX) || TICK_STEPS[TICK_STEPS.length - 1];
  const ticks = [];
  const h0 = new Date(t0 * 1000); h0.setMinutes(0, 0, 0); if (step >= 86400) h0.setHours(0);
  for (let t = h0.getTime() / 1000; t <= until; t += step) {
    if (t < t0) continue;
    if (gaps.some(([a, b]) => t > a && t < b)) continue;
    const d = new Date(t * 1000);
    ticks.push({ t, x: xOf(t), hour: d.getMinutes() === 0, day: d.getHours() === 0 && d.getMinutes() === 0 });
  }
  const gapMarks = gaps.filter(([a, b]) => b > a && a >= t0).map(([a, b]) => ({ a, b, x0: xOf(a), x1: xOf(b), len: b - a + 120 }));

  const width = Math.max(axis.end, ...rows.map((r) => Math.max(r.exitX || r.x1, (lastMark.get(r.session) || { x: 0 }).x))) + RIGHT;
  const height = (rows.length ? rows[rows.length - 1].y : TOP + 22) + 40;

  let priorWaits = 0;
  const priorBy = new Set();
  for (const d of decisions) {
    if (!d.session || !visited.has(d.session)) continue;
    const [a, b] = span0(d);
    if (a != null && a < since && b > since) { priorWaits += 1; priorBy.add(d.session); }
  }
  const openWaits = openWaitsOf(tl);
  const relCounts = {};
  const st = data.stats || {};
  for (const src of Object.keys(st.edges || {})) for (const [rel, n] of Object.entries(st.edges[src])) relCounts[rel] = (relCounts[rel] || 0) + n;
  const unresolved = {};
  for (const r of st.unresolved || []) unresolved[r.kind] = (unresolved[r.kind] || 0) + (r.count || 0);

  return {
    since, until, t0, hours: data.hours || Math.round((until - since) / 3600),
    pathMax, pathShown, moves, pxPerMin: axis.pxPerSec * 60, axisX: [LEFT_PAD, axis.end], order, rows, nodes: shown, path, marks, ticks, gaps: gapMarks, width, height,
    visited: [...visited], priorWaits, priorSessions: priorBy.size, events: person.length,
    refs: refCount, crossings: crossings(rows),
    folded: [...others].sort(), foldGroups, openWaits, answered: answeredOf(tl), relCounts, unresolved,
  };
}

/* ------------------------------------------------------------------ */
/* drawing                                                            */
/* ------------------------------------------------------------------ */
const STATE_DASH = { work: "", wait: "8 5", idle: "2 5" };
function wavy(x, y0, y1, amp = 4, step = 8) {
  const dir = y1 > y0 ? 1 : -1;
  let d = `M${x},${y0}`;
  for (let y = y0, k = 0; dir * (y1 - y) > 0; y += dir * step, k++) {
    const ny = dir * (y1 - (y + dir * step)) > 0 ? y + dir * step : y1;
    d += ` Q${x + (k % 2 ? -amp : amp)},${(y + ny) / 2} ${x},${ny}`;
  }
  return d;
}
/* a move from (x0, y0) to (x1, y1) whose vertical part lies at xv: it bends
   from its row down to xv, runs straight, and bends into the other row */
function laneCurve(x0, y0, xv, x1, y1) {
  const dir = y1 > y0 ? 1 : -1, r = Math.min(10, Math.abs(y1 - y0) / 2);
  return ` Q${fmtN(xv)},${y0} ${fmtN(xv)},${y0 + dir * r} L${fmtN(xv)},${y1 - dir * r} Q${fmtN(xv)},${y1} ${fmtN(x1)},${y1}`;
}
function curve(x0, y0, x1, y1) {
  if (y0 === y1) return ` L${fmtN(x1)},${y1}`;
  const dx = Math.max(6, Math.min(24, Math.abs(x1 - x0) / 2));
  return ` C${fmtN(x0 + dx)},${y0} ${fmtN(x1 - dx)},${y1} ${fmtN(x1)},${y1}`;
}
function shapeSvg(n) {
  const x = fmtN(n.x), y = n.y;
  if (n.shape === "read") return `<circle class="nd nd-read" cx="${x}" cy="${y}" r="5"/>`;
  const cls = n.shape === "irreversible" ? "nd nd-irrev" : "nd nd-change";
  return `<path class="${cls}" d="M${x},${y - 6} L${fmtN(n.x + 6)},${y} L${x},${y + 6} L${fmtN(n.x - 6)},${y} Z"/>`;
}
const fmtN = (x) => Math.round(x * 10) / 10;

/* The width a label takes at 11px: a Hangul syllable or other wide
   character about 11px, the rest about 6.5px. */
const textW = (t) => [...String(t)].reduce((a, c) => a + (c.charCodeAt(0) > 0x2e80 ? 11 : 6.5), 0);

function renderNames(m) {
  const out = [`<svg class="names" xmlns="http://www.w3.org/2000/svg" width="${NAME_W}" height="${m.height}" viewBox="0 0 ${NAME_W} ${m.height}">`];
  // the fold button (SCOPE ADD 2): ▸ on a fold row opens its parent's
  // children, ▾ on an opened parent's row folds them again
  const opened = new Set((m.foldGroups || []).filter((g) => g.expanded).map((g) => g.parent));
  const btn = (parent, open, y) => `<text class="fold-btn" data-fold="${esc(parent)}" role="button" tabindex="0" aria-expanded="${open}" aria-label="${open ? "자식 행 접기" : "자식 행 펼치기"}" x="${NAME_W - 16}" y="${y}">${open ? "▾" : "▸"}</text>`;
  for (const r of m.rows) {
    const pad = " ".repeat(r.depth * 2);
    if (r.fold) {
      out.push(`<text class="lane-name thin fold" data-session="${esc(r.session)}" data-parent="${esc(r.parent)}" x="8" y="${r.y + 4}"${tipAttr("fold", { session: r.session, parent: r.parent, members: r.members.map((k) => k.session) })}>${esc(`${pad}+${r.members.length}개 자식`)}</text>`);
      out.push(btn(r.parent, false, r.y + 4));
      continue;
    }
    const name = `${pad}${trunc(r.session, 18 - Math.min(8, r.depth * 2))}`;
    out.push(`<text class="lane-name${r.thin ? " thin" : ""}" data-session="${esc(r.session)}" x="8" y="${r.y + 4}"${tipAttr("session", { session: r.session, parent: r.parent || "" })}>${esc(name)}</text>`);
    if (opened.has(r.session)) out.push(btn(r.session, true, r.y + 4));
  }
  out.push("</svg>");
  return out.join("");
}

function renderTree(m) {
  const out = [];
  out.push(`<svg class="ep-svg tree-svg" xmlns="http://www.w3.org/2000/svg" width="${fmtN(m.width)}" height="${m.height}" viewBox="0 0 ${fmtN(m.width)} ${m.height}">`);
  // the axis: folded silences, hour ticks, ten-minute ticks in the last hour
  const yb = m.height - 10;
  for (const g of m.gaps) {
    out.push(`<g class="gap" data-len="${Math.round(g.len)}"${tipAttr("gap", { a: g.a - 60, b: g.b + 60, len: g.len })}><rect x="${fmtN(g.x0)}" y="${TOP - 6}" width="${fmtN(Math.max(2, g.x1 - g.x0))}" height="${yb - TOP + 6}"/></g>`);
  }
  let lastTick = -Infinity;
  for (const t of m.ticks) {
    out.push(`<g class="tick${t.hour ? " tick-hour" : ""}"><line x1="${fmtN(t.x)}" y1="${TOP - 6}" x2="${fmtN(t.x)}" y2="${yb}"/>`);
    if (t.x - lastTick >= 40) { out.push(`<text x="${fmtN(t.x)}" y="${TOP - 12}" text-anchor="middle">${t.day ? mmdd(t.t) : hhmm(t.t)}</text>`); lastTick = t.x; }
    out.push("</g>");
  }
  // the marks are 1px strokes (a closed wait is a dashed one): a clear box
  // for each, narrower than MARK_DX, takes the pointer for its mark where
  // nothing drawn above it does -- under the rows, so a fork or a line
  // crossing it keeps its own (claunch-5cijd.21)
  const markTips = m.marks.map((mk) => markTip(mk));
  out.push(`<g class="mk-hits" aria-hidden="true">${m.marks.map((mk, k) => `<rect class="mk-hit" data-tip-for="${tip.reg.length - m.marks.length + k}" x="${fmtN(mk.x - 4)}" y="${mk.y + 10}" width="8" height="13"/>`).join("")}</g>`);
  // rows: a fork curve off the parent row, then the line kinds
  const by = new Map(m.rows.map((r) => [r.session, r]));
  for (const r of m.rows) {
    out.push(`<g class="branch${r.thin ? " thin" : ""}${r.fold ? " fold" : ""}" data-session="${esc(r.session)}" data-k="${r.k}" data-parent="${esc(r.parent || "")}">`);
    if (r.fold) {
      const p = by.get(r.parent);
      for (const k of r.members) {
        out.push(`<path class="fork" data-child="${esc(k.session)}" d="M${fmtN(k.bx)},${p.y} C${fmtN(k.bx + FORK_DX / 2)},${p.y} ${fmtN(k.bx + FORK_DX / 2)},${r.y} ${fmtN(k.bx + FORK_DX)},${r.y}"${tipAttr("life", { what: "spawn", at: k.spawnAt || null, before: !!k.spawnBefore, parent: r.parent, child: k.session })}/>`);
        for (const q of k.states) {
          const x0 = Math.max(q.x0, k.bx + FORK_DX);
          if (q.x1 - x0 < 0.5) continue;
          out.push(`<line class="st st-${q.state}" data-state="${q.state}" data-child="${esc(k.session)}" x1="${fmtN(x0)}" y1="${r.y}" x2="${fmtN(q.x1)}" y2="${r.y}"${STATE_DASH[q.state] ? ` stroke-dasharray="${STATE_DASH[q.state]}"` : ""}/>`);
        }
        if (k.exit) out.push(`<line class="exit" data-session="${esc(k.session)}" x1="${fmtN(k.exitX)}" y1="${r.y - 8}" x2="${fmtN(k.exitX)}" y2="${r.y + 8}"${tipAttr("life", { what: "exit", at: k.exit, child: k.session })}/>`);
      }
      out.push("</g>");
      continue;
    }
    if (r.parent) {
      const p = by.get(r.parent);
      out.push(`<path class="fork" d="M${fmtN(r.bx)},${p.y} C${fmtN(r.bx + FORK_DX / 2)},${p.y} ${fmtN(r.bx + FORK_DX / 2)},${r.y} ${fmtN(r.bx + FORK_DX)},${r.y}"${tipAttr("life", { what: "spawn", at: r.spawnAt || null, before: !!r.spawnBefore, parent: r.parent, child: r.session })}/>`);
    }
    for (const p of r.states) {
      const x0 = r.parent ? Math.max(p.x0, r.bx + FORK_DX) : p.x0;
      if (p.x1 - x0 < 0.5) continue;
      out.push(`<line class="st st-${p.state}" data-state="${p.state}" x1="${fmtN(x0)}" y1="${r.y}" x2="${fmtN(p.x1)}" y2="${r.y}"${STATE_DASH[p.state] ? ` stroke-dasharray="${STATE_DASH[p.state]}"` : ""}/>`);
    }
    if (r.exit) out.push(`<line class="exit" data-session="${esc(r.session)}" x1="${fmtN(r.exitX)}" y1="${r.y - 8}" x2="${fmtN(r.exitX)}" y2="${r.y + 8}"${tipAttr("life", { what: "exit", at: r.exit, child: r.session })}/>`);
    out.push("</g>");
  }
  // the attention path, the whole range as one line (a range longer than
  // PATH_MAX_HOURS keeps only the nodes); a move stepped aside from another
  // (lane != 0) turns down at its own x
  if (m.pathShown && m.path.length) {
    const lanes = new Map(m.moves.filter((mv) => mv.lane).map((mv) => [mv.i, mv]));
    const f = m.path[0];
    let d = `M${fmtN(f.x - 10)},${f.y}`;
    let px = f.x - 10, py = f.y;
    m.path.forEach((n, i) => {
      const mv = lanes.get(i);
      d += mv ? laneCurve(px, py, mv.x, n.x, n.y) : curve(px, py, n.x, n.y);
      px = n.x; py = n.y;
    });
    out.push(`<path class="attn" d="${d}"/>`);
  }
  for (const [k, mk] of m.marks.entries()) {
    const x = fmtN(mk.x), y = mk.y + 12;
    let g;
    if (mk.kind === "wait") g = `<line class="mk-wait" x1="${x}" y1="${y}" x2="${x}" y2="${y + 8}" stroke-dasharray="2 2"/>${mk.open ? `<circle class="mk-wait-open" cx="${x}" cy="${y + 9}" r="2"/>` : ""}`;
    else if (mk.kind === "msg") g = msgGlyph(mk.author, mk.x, y + 4) + (mk.n > 1 ? `<text class="mk-n" x="${fmtN(mk.x + 5)}" y="${y + 7}">×${mk.n}</text>` : "");
    else {
      const op = mk.src === "model" ? Math.max(0.25, Math.min(1, mk.conf || 0.6)) : 1;
      g = `<path class="ref ref-${mk.src}" opacity="${op.toFixed(2)}" d="${mk.src === "model" ? wavy(x, y, y + 8, 2, 4) : `M${x},${y} L${x},${y + 8}`}"/>`;
    }
    out.push(`<g class="mark mk-${mk.kind}" data-kind="${mk.kind}" data-session="${esc(mk.session)}" data-n="${mk.n}"${mk.rel ? ` data-rel="${esc(mk.rel)}" data-src="${mk.src}"` : ""}${mk.author ? ` data-author="${mk.author}"` : ""}${markTips[k]}>${g}</g>`);
  }
  // nodes; a label (what the node is about, ×N) sits above a visit's first
  // node and above a red ◆, only where it does not run into the row's
  // previous label; the row's last node carries its label to the right
  const labelEnd = new Map();
  let prevSession = null;
  const visitStarts = new Set();
  for (const n of m.path) { if (n.session !== prevSession) visitStarts.add(n); prevSession = n.session; }
  for (const n of m.nodes) {
    const r = by.get(n.session);
    out.push(`<g class="node" data-shape="${n.shape}" data-kind="${esc(n.kind)}" data-session="${esc(n.session)}" data-n="${n.n}" data-x="${fmtN(n.x)}" data-at="${n.at}"${tipAttr("node", n)}>${shapeSvg(n)}`);
    const text = `${trunc(n.content, LABEL_CHARS)}${n.n > 1 ? ` ×${n.n}` : ""}`;
    if (r.last === n) {
      const lx = (r.exit ? r.exitX + 6 : n.x + 10);
      out.push(`<text class="lbl lbl-end lbl-${n.shape}" x="${fmtN(lx)}" y="${n.y + 4}">${esc(text)}</text>`);
    } else if (visitStarts.has(n) || n.shape === "irreversible") {
      const lx = n.x - 6;
      const end = lx + textW(text);
      if (lx >= (labelEnd.get(n.session) || -Infinity) + 8 && end < r.last.x - 12) {
        labelEnd.set(n.session, end);
        out.push(`<text class="lbl lbl-${n.shape}" x="${fmtN(lx)}" y="${n.y - 11}">${esc(text)}</text>`);
      }
    }
    out.push("</g>");
  }
  out.push("</svg>");
  return out.join("");
}

/* ------------------------------------------------------------------ */
/* tooltips (claunch-5cijd.20)                                        */
/* ------------------------------------------------------------------ */
/* One tooltip shell for the picture (d20-tip-shell): where it goes (inside
   the window, never past its edges), when it shows (a pointer resting
   TIP_DELAY ms, or keyboard focus at once), a click or Enter that pins it
   (d20-tip-trigger: hover shows, a click holds) and its colours (the
   panel's own palette, copied onto it because it sits outside the panel).
   What it says is the renderer of the element's kind, one per kind:
   session, node, wait, ref, life (spawn and exit), gap, group (marks drawn
   as one). The SVG <title> strings they replace are gone.

   The elements that take a tooltip carry data-tip (an index into the
   registry render() fills) and data-tip-kind. None of them had a click of
   its own: the clicks the picture already has are the legend's boxes and
   the range buttons, and those take no tooltip, so pinning changes none of
   them. */
const TIP_DELAY = 300;
/* how long a tooltip waits for the pointer that left its element to reach
   it (d21-reach): the gap between the two is a few pixels */
const TIP_GRACE = 150;
const TIP_MARGIN = 8;
const TIP_LIST_MAX = 12;
const TIP_VARS = ["--bg", "--surface", "--line", "--line-2", "--text", "--muted", "--faint", "--wait", "--irrev", "--attn", "--link", "--ref", "--spawn", "--mine", "--guest", "--halo", "--tip-shadow"];
/* the destinations the links drawn now lead to: the tooltip's (refilled
   each time one shows) and the open waits list's (each draw), told apart
   by the data-go prefix */
const goReg = { t: [], w: [] };
const tip = { reg: [], el: null, target: null, pinned: false, timer: 0, leave: 0, key: null, ptr: null };
/* the scroll positions the last draw set itself, each until its scroll
   event comes (claunch-5cijd.25): a redraw restores where the person
   scrolled, and that restore is no reason to close a tooltip */
let selfScroll = [];
function selfScrolled(e) {
  const el = e.target === document ? document.scrollingElement : e.target;
  const i = selfScroll.findIndex((s) => s.el === el);
  if (i < 0) return false;
  const s = selfScroll[i];
  selfScroll.splice(i, 1);
  return el.scrollLeft === s.x && el.scrollTop === s.y;
}
function tipReset() { tip.reg = []; }
/* what an element's tooltip is about, across redraws: its kind and the
   fields that name the thing (a session, a moment, an edge), not its
   position, which moves as the range grows (claunch-5cijd.24) */
const TIP_ID = ["session", "child", "what", "kind", "at", "a", "b", "id"];
function tipKey(t) {
  const e = t && tip.reg[Number(t.dataset.tip)];
  if (!e) return null;
  const d = e.data || {};
  return `${e.kind}|${TIP_ID.map((k) => (d[k] == null ? "" : String(d[k]))).join("|")}`;
}
/* the element of this draw that has the key, the one under the pointer
   first */
function tipFind(key) {
  if (!key) return null;
  const kind = key.slice(0, key.indexOf("|"));
  const all = [...env.root.querySelectorAll(`[data-tip-kind="${kind}"]`)].filter((t) => tipKey(t) === key);
  if (all.length < 2) return all[0] || null;
  const under = tipUnder();
  return all.find((t) => t === under) || all[0];
}
/* the element under the pointer's last position, if it takes a tooltip */
function tipUnder() {
  if (!tip.ptr) return null;
  const el = document.elementFromPoint(tip.ptr.x, tip.ptr.y);
  return el ? tipTarget(el) : null;
}
function tipAttr(kind, data) {
  tip.reg.push({ kind, data });
  return ` data-tip="${tip.reg.length - 1}" data-tip-kind="${kind}" tabindex="0"`;
}
function markTip(mk) {
  if (mk.n > 1) return tipAttr("group", mk);
  return tipAttr(mk.kind, mk);
}

/* the session's record off the dashboard's session poll (attnpanel.js
   passes sessionInfo); the standalone page has none */
const sessionRec = (name) => {
  try { return env.sessionInfo ? env.sessionInfo(name) || null : null; } catch { return null; }
};
const firstLine = (s) => String(s || "").split("\n").map((l) => l.trim()).find(Boolean) || "";
/* the briefing digest in the session tab's order and labels (app.js
   briefingTabTooltip), d20-brief */
function briefLines(b) {
  if (!b) return null;
  const one = String(b.one_line || "").trim();
  const rows = ["goal", "now", "progress"].map((k) => [k, String(b[k] || "").trim()]).filter(([, v]) => v);
  if (!one && !rows.length) return null;
  return { one, rows, state: String(b.state || "").trim() };
}
const tipHead = (kind, label, title) => `<div class="tip-head"><span class="tip-kind" data-k="${kind}">${esc(label)}</span><b class="tip-title">${esc(title)}</b></div>`;
const tipDl = (rows) => {
  const r = rows.filter(([, v]) => v != null && v !== "" && !(typeof v === "object" && !v.html));
  return r.length ? `<dl class="tip-dl">${r.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${typeof v === "object" ? v.html : esc(v)}</dd>`).join("")}</dl>` : "";
};
const tipList = (items, line) => `<ul class="tip-list">${items.slice(0, TIP_LIST_MAX).map((x) => `<li>${line(x)}</li>`).join("")}${items.length > TIP_LIST_MAX ? `<li class="tip-more">… 외 ${items.length - TIP_LIST_MAX}건</li>` : ""}</ul>`;
const SHAPE_KO = { read: "읽음", change: "되돌릴 수 있는 변경", irreversible: "되돌릴 수 없는 승인" };
const MARK_KO = { wait: "대기", ref: "참조", msg: "thread" };
/* A thread message's writer (claunch-5cijd.32): the person, an agent (the
   thread owner's), a guest session writing in another session's thread. */
const MSG_KO = { user: "사람", agent: "에이전트", guest: "guest" };
/* its mark: the person ● filled (the .27 colour of the person's messages),
   an agent □, a guest ◇ (d-form A) */
function msgGlyph(author, x, cy) {
  const cls = `mk-msg mk-msg-${author}`;
  if (author === "user") return `<circle class="${cls}" cx="${fmtN(x)}" cy="${cy}" r="3"/>`;
  if (author === "guest") return `<path class="${cls}" d="M${fmtN(x)},${cy - 4} L${fmtN(x + 4)},${cy} L${fmtN(x)},${cy + 4} L${fmtN(x - 4)},${cy} Z"/>`;
  return `<rect class="${cls}" x="${fmtN(x - 3)}" y="${cy - 3}" width="6" height="6"/>`;
}
/* who wrote it, as plain text: 「s7341-m → s7341의 thread」 for a guest
   (d-guest A), the writer kind and the owner otherwise */
const msgWho = (x) => (x.author === "guest" ? `${x.by || x.writer || x.session} → ${x.owner}의 thread`
  : `${MSG_KO[x.author] || x.author} · ${x.owner || x.session}의 thread`);
/* the same as html, each session linked */
const msgWhoHtml = (x) => (x.author === "guest"
  ? `${sessLink(x.by || x.writer)} → ${sessLink(x.owner)}의 thread`
  : `${esc(MSG_KO[x.author] || x.author)} · ${sessLink(x.owner)}의 thread`);
/* where it leads: the owner's thread pane at that thread (panelFocus) */
const msgDest = (x) => (x && x.thread ? { session: x.owner || x.session, pane: "threads", tid: x.thread } : null);
const refSrc = (src) => (src === "model" ? "모델 추정" : "코드 추출");
/* one line of a group, its sessions and its wait linked (html) */
const markLine = (mk) => {
  if (mk.kind === "msg") return `${esc(hhmm(mk.at))} ${msgWhoHtml(mk)} ${tipLink(msgDest(mk), esc(mk.thread_title || mk.thread))}${mk.body ? ` — ${esc(mk.body)}` : ""}`;
  if (mk.kind === "wait") return `${esc(hhmm(mk.at))} ${tipLink(waitDest(mk), esc(SOURCE_KO[mk.source] || mk.source || ""))} ${esc(mk.dur != null ? span(mk.dur) : "대기 중")}${mk.what ? ` — ${esc(mk.what)}` : ""}`;
  return `${esc(hhmm(mk.at))} ${sessLink(mk.from)} ${esc(mk.rel)} ${sessLink(mk.to)}${mk.quote ? ` — ${esc(mk.quote)}` : ""}`;
};
function sessionBlock(name, parent) {
  const rec = sessionRec(name);
  const out = [tipDl([["상태", rec && rec.status], ["부모", { html: sessLink((rec && rec.parent) || parent) }], ["이슈", { html: issueLink(rec && rec.issue) }]])];
  const b = briefLines(rec && rec.briefing);
  if (b) {
    out.push(`<div class="tip-sec" data-sec="briefing"><div class="tip-sub">briefing${b.state ? ` · ${esc(b.state)}` : ""}</div>${b.one ? `<p class="tip-one">${esc(b.one)}</p>` : ""}${tipDl(b.rows)}</div>`);
  } else {
    // no briefing: the opening task's first line and the issue (d20-brief)
    const task = firstLine(rec && rec.task);
    // (the issue id is already in the lines above)
    out.push(`<div class="tip-sec" data-sec="fallback"><div class="tip-sub">briefing 없음</div>${task
      ? tipDl([["태스크", trunc(task, 200)]])
      : `<p class="tip-none">${!rec ? "세션 목록에 이 세션의 기록이 없습니다." : rec.issue ? "오프닝 태스크 기록이 없습니다." : "오프닝 태스크와 이슈 기록도 없습니다."}</p>`}</div>`);
  }
  return out.join("");
}
/* ---- where an item leads (claunch-5cijd.21) -----------------------------
   A destination is { session, pane?, tid?, qid? } (the session page, with
   one of its panes opened at that item: the same shape as ctxsum/app.js
   eventFocus and the timeline's panelFocus), { issue } (the board with that
   issue open) or { wf } (a run's own page, only when its directory is
   known). Each becomes a real <a href> to the dashboard's route for it, so
   a middle click or "open in new tab" works whatever the panel does with a
   plain click. The pane and item ride in the address (#/s/<name>?pane=&item=,
   app.js takePaneFromAddress). A plain click moves the window the page is
   in (target=_top: the dashboard, also around a framed ctxsum page);
   Ctrl/Cmd+click and a middle click keep the browser's new tab
   (claunch-5cijd.29, th-8ee12f m-1f950feb, replacing d21-dest's new tab).
   A plain click is offered first to env.open(dest) when the host gave one
   (attnpanel.js: on the canvas a session's floating tile, kept from
   d21-dest); a host that does not take it leaves the move. An item with no
   destination keeps its id as plain text. */
const THREAD_KEY = /^(?:tmsg|umsg|ask):(th-[0-9a-z]+)/i;
const PANE_OF = { threads: "threads", thread: "threads", qa: "qa", plan: "plan", wrapup: "wrapup", run: "run", gate: "run" };
/* a node's event: the panel its pane and ref name, else the session page */
function eventDest(e) {
  if (!e || !e.session) return null;
  const session = e.session, ref = String(e.ref || ""), pane = String(e.pane || "");
  // a pane opened or focused carries "<kind>:<session>", not an item
  if (e.kind === "panel.open" || e.kind === "panel.focus") return PANE_OF[pane] ? { session, pane: PANE_OF[pane] } : { session };
  const th = THREAD_KEY.exec(ref) || (PANE_OF[pane] === "threads" && /(th-[0-9a-z]+)/i.exec(ref));
  if (th) return { session, pane: "threads", tid: th[1] };
  const qa = /^qa:(.+)$/.exec(ref);
  if (qa) return { session, pane: "qa", qid: qa[1] };
  for (const [pre, p] of [["plan:", "plan"], ["wrapup:", "wrapup"], ["gate:", "run"]]) if (ref.startsWith(pre)) return { session, pane: p };
  if (PANE_OF[pane] && PANE_OF[pane] !== "threads" && PANE_OF[pane] !== "qa") return { session, pane: PANE_OF[pane] };
  return { session };
}
/* The waits list's lines: the open, unignored decisions of a session that
   has not exited, oldest first. tl is a timeline/view answer, whole or of
   shape "waits" or "path" (claunch-5cijd.28). */
function openWaitsOf(tl) {
  const alive = (s) => { const r = (tl.sessions || {})[s]; return !r || r.status !== "exited"; };
  const asks = (tl.decisions || []).filter((d) => !d.ignored && d.state === "open" && d.session && alive(d.session))
    .map((d) => ({ session: d.session, source: d.source, title: d.title || "", t: toEpoch(d.t), key: d.key, payload: d.payload || null }));
  // the other direction (claunch-5cijd.27): the person's thread messages no
  // agent has answered yet -- the person waits on the agent. The daemon sends
  // them apart from the decisions (timeline/projection.py user_waits)
  const mine = mineOf(tl).filter((u) => !u.done);
  return asks.concat(mine).filter((d) => d.t != null).sort((a, b) => a.t - b.t);
}
/* The person's thread messages of a session that has not exited, as waits
   lines; an answered one (written in the range, claunch-5cijd.27 SCOPE ADD)
   carries done and the time of its answer. */
function mineOf(tl) {
  const alive = (s) => { const r = (tl.sessions || {})[s]; return !r || r.status !== "exited"; };
  return (tl.user_waits || []).filter((u) => u.session && alive(u.session))
    .map((u) => ({ session: u.session, source: "mine", mine: true, title: u.body || u.title || "", t: toEpoch(u.t), key: u.key,
      done: !!u.answered, answered: u.answered ? toEpoch(u.answered) : null,
      payload: { thread: u.thread, thread_title: u.thread_title, seq: u.seq } }));
}
/* the range's answered messages: listed dimmed, never counted as waiting */
function answeredOf(tl) {
  return mineOf(tl).filter((u) => u.done && u.t != null).sort((a, b) => a.t - b.t);
}
/* a wait: the timeline's panelFocus rule over the decision it was drawn from */
function waitDest(mk) {
  if (!mk || !mk.session) return null;
  const session = mk.session, p = mk.payload || {}, key = String(mk.key || "");
  if (mk.source === "qa") { const id = p.id || (/^qa:(.+)$/.exec(key) || [])[1]; return id ? { session, pane: "qa", qid: id } : { session, pane: "qa" }; }
  const th = (mk.source === "ask" && p.thread) || (THREAD_KEY.exec(key) || [])[1];
  if (th) return { session, pane: "threads", tid: th };
  if (mk.source === "gate") return p.cwd ? { session, wf: `${p.scope || "default"}|${p.cwd}` } : { session, pane: "run" };
  if (mk.source === "plan" || mk.source === "wrapup") return { session, pane: mk.source };
  return { session };
}
function destHash(d) {
  if (d.wf) return `#/wf/${encodeURIComponent(d.wf)}`;
  if (d.issue) return `#/beads/${encodeURIComponent(d.issue)}`;
  const item = d.qid || d.tid || "";
  const q = d.pane ? `?pane=${encodeURIComponent(d.pane)}${item ? `&item=${encodeURIComponent(item)}` : ""}` : "";
  return `#/s/${encodeURIComponent(d.session)}${q}`;
}
function destHint(d) {
  if (d.wf) return `run 페이지 ${d.wf.split("|")[0]}`;
  if (d.issue) return `이슈 ${d.issue}`;
  const pane = d.pane ? ` · ${PANE_KO[d.pane] || d.pane}${d.tid ? ` ${d.tid}` : d.qid ? ` ${d.qid}` : ""}` : "";
  return `세션 ${d.session}${pane}`;
}
/* the link's html; html is the already-escaped text it wraps */
function tipLink(d, html, reg = "t") {
  if (!d || (!d.session && !d.issue && !d.wf)) return html;
  goReg[reg].push(d);
  const href = new URL(destHash(d), DASH).href;
  return `<a class="tip-link" href="${esc(href)}" data-go="${reg}${goReg[reg].length - 1}" target="_top" title="${esc(destHint(d))}">${html}</a>`;
}
const sessLink = (name) => (name ? tipLink({ session: name }, esc(name)) : "");
const issueLink = (id) => (id ? tipLink({ issue: id }, esc(id)) : "");
const tipHeadHtml = (kind, label, html) => `<div class="tip-head"><span class="tip-kind" data-k="${kind}">${esc(label)}</span><b class="tip-title">${html}</b></div>`;

const TIP_RENDER = {
  session: (d) => tipHeadHtml("session", "세션", sessLink(d.session)) + sessionBlock(d.session, d.parent),
  node: (n) => {
    const one = n.members.length === 1;
    return tipHeadHtml("node", SHAPE_KO[n.shape] || n.shape, one ? tipLink(eventDest(n.members[0]), esc(n.label)) : esc(n.label))
      + tipDl([["시각", n.n > 1 && n.t1 > n.at ? `${hhmm(n.at)}–${hhmm(n.t1)}` : hhmm(n.at)], ["세션", { html: sessLink(n.session) }], ["참조", n.refs || ""], ["건수", n.n > 1 ? `×${n.n}` : ""]])
      // the content only when it says more than the label in the head line
      + (n.content && n.content !== n.label ? `<p class="tip-body">${esc(n.content)}</p>` : "")
      + (n.members.length > 1 ? tipList(n.members, (e) => `${esc(hhmm(e.at))} ${tipLink(eventDest(e), esc(nodeLabel(e)))}${e.ref ? ` <span class="tip-muted">· ${esc(e.ref)}</span>` : ""}`) : "");
  },
  wait: (mk) => tipHeadHtml("wait", "대기", tipLink(waitDest(mk), esc(SOURCE_KO[mk.source] || mk.source || "")))
    + tipDl([["시작", hhmm(mk.at)], ["지속", mk.dur != null ? span(mk.dur) : "대기 중"], ["세션", { html: sessLink(mk.session) }],
      // a wait drawn from a thread message says so (claunch-5cijd.32)
      ["작성", mk.msg ? { html: msgWhoHtml(mk.msg) } : ""],
      ["thread", mk.msg ? { html: tipLink(msgDest(mk.msg), esc(mk.msg.thread_title || mk.msg.thread)) } : ""]])
    + (mk.what ? `<p class="tip-body">${esc(mk.what)}</p>` : ""),
  msg: (mk) => tipHeadHtml("msg", `thread · ${MSG_KO[mk.author] || mk.author}`, msgWhoHtml(mk))
    + `<p class="tip-thread">${tipLink(msgDest(mk), esc(mk.thread_title || mk.thread))}</p>`
    + tipDl([["시각", hhmm(mk.at)]])
    + (mk.body ? `<p class="tip-body">${esc(mk.body)}</p>` : ""),
  ref: (mk) => tipHeadHtml("ref", "참조", `${sessLink(mk.from)} ${esc(mk.rel)} ${sessLink(mk.to)}`)
    + tipDl([["시각", hhmm(mk.at)], ["출처", refSrc(mk.src)], ["확신도", mk.src === "model" && mk.conf != null ? `${Math.round(mk.conf * 100)}%` : ""]])
    + (mk.quote ? `<p class="tip-body">${esc(mk.quote)}</p>` : ""),
  life: (d) => (d.what === "exit"
    ? tipHeadHtml("life", "세션 종료", sessLink(d.child)) + tipDl([["시각", d.at != null ? hhmm(d.at) : ""]])
    : tipHeadHtml("life", "spawn", `${d.parent ? `${sessLink(d.parent)} → ` : ""}${sessLink(d.child)}`) + tipDl([["시각", d.at != null ? hhmm(d.at) : d.before ? "범위 시작 전 spawn" : ""], ["부모", { html: sessLink(d.parent) }], ["자식", { html: sessLink(d.child) }]])),
  fold: (d) => tipHeadHtml("fold", "접힌 자식", `${sessLink(d.parent)}의 자식 ${d.members.length}개`)
    + tipList(d.members, (s) => sessLink(s))
    + `<p class="tip-none">이 범위에 열린 대기·되돌릴 수 없는 승인·표시 중인 참조가 없는 자식을 한 줄로 접었습니다. ▸로 펼칩니다.</p>`,
  gap: (d) => tipHead("gap", "공백", span(d.len)) + tipDl([["구간", `${hhmm(d.a)}–${hhmm(d.b)}`]])
    + `<p class="tip-none">${IDLE_GAP / 60}분 넘게 주의 사건이 없던 구간을 접었습니다.</p>`,
  group: (mk) => tipHead("group", "겹친 표식", `${mk.n}건`)
    + tipList(mk.items, (x) => `<span class="tip-kind" data-k="${x.kind}">${esc(MARK_KO[x.kind] || x.kind)}</span> ${markLine(x)}`),
};

const tipTarget = (el) => {
  // a mark's hit box (drawn under the rows) stands for its mark
  const hit = el && el.closest ? el.closest("[data-tip-for]") : null;
  if (hit) el = env.root.querySelector(`[data-tip="${hit.dataset.tipFor}"]`);
  const t = el && el.closest ? el.closest("[data-tip]") : null;
  return t && env.root.contains(t) ? t : null;
};
function tipPaint() {
  if (!tip.el) return;
  const cs = getComputedStyle(env.root);
  for (const v of TIP_VARS) tip.el.style.setProperty(v, cs.getPropertyValue(v));
  tip.el.style.colorScheme = cs.colorScheme;
}
/* below the element, else above it; moved in from the right and bottom
   edges so the whole tooltip stays inside the window */
function tipPlace() {
  const el = tip.el, t = tip.target;
  if (!el || !t || !t.isConnected) return;
  // measured at the window's corner: left where it was, near the right
  // edge, a fixed box shrinks to the room left and would measure narrow
  el.style.left = "0px"; el.style.top = "0px";
  const r = t.getBoundingClientRect(), vw = window.innerWidth, vh = window.innerHeight;
  const w = el.offsetWidth, h = el.offsetHeight;
  let left = Math.min(r.left, vw - w - TIP_MARGIN);
  left = Math.max(TIP_MARGIN, left);
  let top = r.bottom + 6;
  if (top + h > vh - TIP_MARGIN) top = r.top - h - 6;
  if (top < TIP_MARGIN) top = Math.max(TIP_MARGIN, vh - h - TIP_MARGIN);
  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(top)}px`;
}
function tipShow(target, pinned) {
  clearTimeout(tip.timer);
  const entry = tip.reg[Number(target.dataset.tip)];
  const render = entry && TIP_RENDER[entry.kind];
  if (!render) return;
  if (!tip.el) {
    tip.el = document.createElement("div");
    tip.el.id = "ap-tip";
    tip.el.className = "ap-tip";
    tip.el.setAttribute("role", "tooltip");
    // the pointer on the tooltip keeps it (d21-reach); leaving it for
    // anything but its element closes an unpinned one
    tip.el.addEventListener("mouseenter", () => clearTimeout(tip.leave));
    tip.el.addEventListener("mouseleave", (e) => {
      if (tip.pinned || (e.relatedTarget && tip.target && tipTarget(e.relatedTarget) === tip.target)) return;
      tipLeave();
    });
    tip.el.addEventListener("click", tipFollow);
    document.body.appendChild(tip.el);
  }
  if (tip.target && tip.target !== target) tip.target.removeAttribute("aria-describedby");
  tip.target = target;
  tip.key = tipKey(target);
  tip.pinned = !!pinned;
  tipPaint();
  tip.el.dataset.kind = entry.kind;
  tip.el.classList.toggle("pinned", tip.pinned);
  goReg.t = [];
  tip.el.innerHTML = render(entry.data)
    + `<div class="tip-foot">${tip.pinned ? "고정됨 · Esc 또는 바깥을 누르면 닫힘" : "누르면 고정"}</div>`;
  target.setAttribute("aria-describedby", "ap-tip");
  tipPlace();
}
function tipHide() {
  clearTimeout(tip.timer);
  clearTimeout(tip.leave);
  if (tip.target) tip.target.removeAttribute("aria-describedby");
  if (tip.el) tip.el.remove();
  tip.el = null; tip.target = null; tip.pinned = false; tip.key = null;
}
/* an unpinned tooltip whose element the pointer left: closed unless the
   pointer reaches the tooltip within TIP_GRACE */
function tipLeave() {
  clearTimeout(tip.leave);
  tip.leave = setTimeout(() => {
    if (!tip.el || tip.pinned || tip.el.matches(":hover")) return;
    if (tip.target && document.activeElement === tip.target) return;
    tipHide();
  }, TIP_GRACE);
}
/* a link (the tooltip's, the open waits list's): a plain left click is
   offered to the host's open(), which returns true when it opened the
   destination itself (the canvas's tile, d21-dest); otherwise the browser
   follows the href in the window the page is in (target=_top), and a
   Ctrl/Cmd or middle click into a new tab (claunch-5cijd.29) */
function tipFollow(e) {
  const a = !e.defaultPrevented && e.target.closest && e.target.closest("a.tip-link");
  if (!a) return;
  if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || !env.open) return;
  const go = String(a.dataset.go || "");
  const d = (goReg[go[0]] || [])[Number(go.slice(1))];
  if (!d || !env.open(d)) return;
  e.preventDefault();
  tipHide();
}
function tipLater(target) {
  clearTimeout(tip.timer);
  const key = tipKey(target);
  tip.timer = setTimeout(() => {
    if (tip.pinned) return;
    // a redraw during the delay drew the element again: the pointer
    // resting on the new one still asked for it (claunch-5cijd.24)
    const t = target.isConnected ? target : tipFind(key);
    if (t && (t === target || tipUnder() === t)) tipShow(t, false);
  }, TIP_DELAY);
}

function render(m) {
  tipReset();
  const out = [];
  if (m.priorWaits) out.push(`<div class="prior-wait" data-n="${m.priorWaits}">이전부터 대기 ${m.priorWaits}건 · 세션 ${m.priorSessions}개 (목록은 오른쪽 「이전부터 열린 기다림」)</div>`);
  out.push(`<section class="ep tree" data-order="${m.order}"><div class="tree-wrap">${renderNames(m)}<div class="ep-scroll" id="ap-tree-scroll">${renderTree(m)}</div></div></section>`);
  return out.join("");
}

/* The legend's hover (claunch-5cijd.23 d23-legend-hover): resting on an
   item for LG_DELAY ms keeps what it names in the drawing and fades the
   rest; leaving it brings the rest back. Each key names the elements the
   item stands for; an item without one (the scale, ×N) fades nothing. */
const LG_DELAY = 150;
const LG_SEL = {
  work: ".st-work", wait: ".st-wait", idle: ".st-idle",
  attn: "path.attn",
  read: ".nd-read", change: ".nd-change", irrev: ".nd-irrev, .lbl-irreversible",
  exit: ".exit", fork: ".fork", thin: ".branch.thin, .lane-name.thin", fold: ".branch.fold, .lane-name.fold, .fold-btn", gap: ".gap",
  "wait-mark": ".mark.mk-wait", "ref-code": ".ref-code", "ref-model": ".ref-model",
  "msg-user": ".mk-msg-user", "msg-agent": ".mk-msg-agent", "msg-guest": ".mk-msg-guest",
};
const lg = { timer: 0, key: null };
function lgApply(key) {
  const svg = $(".tree-svg");
  for (const el of env.root.querySelectorAll(".lg-on")) el.classList.remove("lg-on");
  lg.key = key;
  if (!svg) return;
  const sel = key && LG_SEL[key];
  svg.classList.toggle("lg-dim", !!sel);
  if (!sel) return;
  for (const el of svg.querySelectorAll(sel)) el.classList.add("lg-on");
  const item = $(`#ap-legend .lg[data-lg="${key}"]`);
  if (item) item.classList.add("lg-on");
}

function legendHtml(m, rels) {
  const sample = (cls, dash) => `<svg width="38" height="12" aria-hidden="true"><line class="${cls}" x1="2" y1="6" x2="36" y2="6"${dash ? ` stroke-dasharray="${dash}"` : ""}/></svg>`;
  const items = [
    `<span class="lg" data-lg="work">${sample("st st-work", "")}작업 중(활동 간격 ≤${BUSY_GAP / 60}분 기준 추정)</span>`,
    `<span class="lg" data-lg="wait">${sample("st st-wait", STATE_DASH.wait)}사용자 대기(열린 게이트·질문 기준 추정)</span>`,
    `<span class="lg" data-lg="idle">${sample("st st-idle", STATE_DASH.idle)}유휴</span>`,
    `<span class="lg" data-lg="attn">${sample("attn", "")}사용자의 주의 경로${m.pathShown ? "" : `(${m.pathMax}시간 넘는 범위에서는 숨김, 노드만)`}</span>`,
    `<span class="lg" data-lg="read"><svg width="14" height="14" aria-hidden="true"><circle class="nd nd-read" cx="7" cy="7" r="5"/></svg>읽음</span>`,
    `<span class="lg" data-lg="change"><svg width="14" height="14" aria-hidden="true"><path class="nd nd-change" d="M7,1 L13,7 L7,13 L1,7 Z"/></svg>되돌릴 수 있는 변경</span>`,
    `<span class="lg" data-lg="irrev"><svg width="14" height="14" aria-hidden="true"><path class="nd nd-irrev" d="M7,1 L13,7 L7,13 L1,7 Z"/></svg>되돌릴 수 없는 승인</span>`,
    `<span class="lg">라벨의 ×N: 같은 종류 연속 N건</span>`,
    `<span class="lg" data-lg="exit"><svg width="10" height="14" aria-hidden="true"><line class="exit" x1="5" y1="1" x2="5" y2="13"/></svg>세션 종료</span>`,
    `<span class="lg" data-lg="fork"><svg width="22" height="16" aria-hidden="true"><path class="fork" d="M2,3 C10,3 10,14 20,14"/></svg>spawn(부모 행에서 갈라짐, 보라)</span>`,
    `<span class="lg" data-lg="thin"><svg width="38" height="12" aria-hidden="true"><line class="st st-work thin-sample" x1="2" y1="6" x2="36" y2="6"/></svg>얇은 행: 주의 경로가 지나지 않은 세션</span>`,
    `<span class="lg" data-lg="fold">▸ +N개 자식: 대기·승인·참조가 없는 얇은 행을 부모별로 접은 줄(▸ 펼침, ▾ 접기)</span>`,
    `<span class="lg" data-lg="gap"><svg width="14" height="14" aria-hidden="true"><rect class="gap-sample" x="4" y="1" width="6" height="12"/></svg>${IDLE_GAP / 60}분 넘는 공백(접음)</span>`,
    `<span class="lg" data-lg="scale">가로: 범위 ${m.hours}시간 선형(분당 ${fmtN(m.pxPerMin)}px)</span>`,
    `<span class="lg" data-lg="wait-mark"><svg width="10" height="16" aria-hidden="true"><line class="mk-wait" x1="5" y1="1" x2="5" y2="15" stroke-dasharray="3 2"/></svg>이 기간에 열린 대기</span>`,
    `<span class="lg" data-lg="ref-code"><svg width="14" height="16" aria-hidden="true"><path class="ref ref-code" d="M7,1 L7,15"/></svg>참조(코드 추출, 녹색 실선)</span>`,
    `<span class="lg" data-lg="msg-user"><svg width="10" height="14" aria-hidden="true">${msgGlyph("user", 5, 7)}</svg>thread 메시지: 사람</span>`,
    `<span class="lg" data-lg="msg-agent"><svg width="10" height="14" aria-hidden="true">${msgGlyph("agent", 5, 7)}</svg>thread 메시지: 에이전트</span>`,
    `<span class="lg" data-lg="msg-guest"><svg width="12" height="14" aria-hidden="true">${msgGlyph("guest", 6, 7)}</svg>thread 메시지: guest(쓴 세션의 행, 툴팁에 「쓴 세션 → 소유 세션의 thread」)</span>`,
    `<span class="lg" data-lg="ref-model"><svg width="14" height="16" aria-hidden="true"><path class="ref ref-model" d="${wavy(7, 1, 15, 3, 4)}"/></svg>참조(모델 추정, 녹색 물결선, 투명도=확신도)</span>`,
  ];
  const all = [...new Set([...Object.keys(m.relCounts), ...DEFAULT_RELS])].sort();
  const boxes = all.map((rel) => {
    const n = m.relCounts[rel] || 0;
    return `<label class="rel${n ? "" : " empty"}" title="${n ? `오늘 ${n}건` : "오늘 간선 없음"}"><input type="checkbox" data-rel="${esc(rel)}"${rels.has(rel) ? " checked" : ""}${n ? "" : " disabled"}> ${esc(rel)} <span class="muted">${n}</span></label>`;
  });
  const on = all.filter((rel) => rels.has(rel));
  // folded by default to one line (claunch-5cijd.31): the toggle and what
  // the folded rows hold; the reference filter applies either way
  const open = st.legendOpen;
  const sum = `범례 항목 ${items.length}개 · 표시할 참조 ${on.length}/${all.length}종${on.length ? `: ${on.map(esc).join(", ")}` : ""}`;
  return `<div class="lg-head"><button type="button" class="lg-toggle" aria-expanded="${open}" aria-controls="ap-legend-body">${open ? "▾" : "▸"} 범례</button>`
    + `<span class="lg-sum muted" title="${sum}">${sum}</span></div>`
    + `<div id="ap-legend-body" class="lg-body"${open ? "" : " hidden"}><div class="lg-row">${items.join("")}</div><div class="lg-row rels"><span class="muted">표시할 참조:</span>${boxes.join("")}</div></div>`;
}

/* The legend's fold (claunch-5cijd.31): opened or folded in place, kept for
   the next visit; the picture is not drawn again for it. */
function legendToggle() {
  st.legendOpen = !st.legendOpen;
  save();
  const b = $("#ap-legend .lg-toggle"), body = $("#ap-legend-body");
  if (!b || !body) return;
  body.hidden = !st.legendOpen;
  b.setAttribute("aria-expanded", String(st.legendOpen));
  b.textContent = `${st.legendOpen ? "▾" : "▸"} 범례`;
  if (!st.legendOpen && lg.key) lgApply(null);
}

/* ------------------------------------------------------------------ */
/* loading                                                            */
/* ------------------------------------------------------------------ */
const st = { busy: 0, data: null, model: null, rels: new Set(DEFAULT_RELS), range: null, error: "", expanded: new Set(), legendOpen: false };
const STORE = "claunch.ctxsum.path";
try {
  const saved = JSON.parse(localStorage.getItem(STORE) || "null");
  if (saved && Array.isArray(saved.rels)) st.rels = new Set(saved.rels);
  if (saved && saved.range) st.range = saved.range;
  if (saved && Array.isArray(saved.expanded)) st.expanded = new Set(saved.expanded);
  if (saved && saved.legend === true) st.legendOpen = true;
} catch { /* storage off */ }
/* the page's choices, kept for the next visit; the page works without */
function save() {
  try { localStorage.setItem(STORE, JSON.stringify({ rels: [...st.rels], range: st.range, expanded: [...st.expanded], legend: st.legendOpen })); } catch { /* storage off */ }
}

let relogging = null;
function relogin() {
  if (!relogging) {
    relogging = (async () => {
      let token = null;
      try { token = localStorage.getItem(`claunch_token:${DASH.pathname}`); } catch { token = null; }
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
async function get(path) {
  st.busy += 1;
  try {
    let r = await fetch(API + path, { credentials: "same-origin" });
    if (r.status === 401 && await relogin()) r = await fetch(API + path, { credentials: "same-origin" });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
    return d;
  } finally { st.busy -= 1; }
}

/* Both APIs answer at most PAGE rows, oldest first, so a long range is
   read in pieces: the events again from the last one read, the edges in
   halves of the span (their API has no cursor). A piece still full at
   EDGE_SPLIT_MIN seconds is drawn as read and the page says so. */
const PAGE = 5000;
const EVENT_PAGES = 20;
const EDGE_SPLIT_MIN = 600;
async function readEvents(since, until) {
  const out = new Map();
  let from = since, full = false, lost = false;
  for (let k = 0; k < EVENT_PAGES; k++) {
    const d = await get(`attention/events?since=${from}&until=${until}&limit=${PAGE}`);
    const rows = d.events || [];
    for (const e of rows) out.set(e.id, e);
    full = !!d.truncated;
    if (!full || !rows.length) break;
    const last = rows[rows.length - 1].at;
    // rows of the last second may run past the page: read that second
    // again. A page all of one second cannot move on: the rest of that
    // second is skipped and the read says so.
    if (last > from) from = last;
    else { lost = true; from = last + 1; }
  }
  return { events: [...out.values()], truncated: full || lost, full, lost };
}
async function readEdges(since, until) {
  const d = await get(`refgraph/edges?since=${since}&until=${until}&owners=1&limit=${PAGE}`);
  const edges = d.edges || [];
  if (edges.length < PAGE) return { edges, owners: d.owners || {}, truncated: false };
  if (until - since <= EDGE_SPLIT_MIN) return { edges, owners: d.owners || {}, truncated: true };
  const mid = Math.round((since + until) / 2);
  const [a, b] = await Promise.all([readEdges(since, mid), readEdges(mid, until)]);
  return { edges: a.edges.concat(b.edges), owners: { ...a.owners, ...b.owners }, truncated: a.truncated || b.truncated };
}

/* What a ledger change names (the control socket's "ledger" frame,
   claunch-5cijd.19) and what it re-reads: an attention event moves the events
   and the sessions' state, a reference edge moves the edges and their counts,
   a context-ledger write moves the sessions' state. */
const PART_READS = { events: ["events", "timeline"], edges: ["edges", "stats"], ledger: ["timeline"], timeline: ["timeline"] };
function readsOf(parts) {
  if (!parts) return null;
  const out = new Set();
  for (const p of parts) for (const r of (PART_READS[p] || [])) out.add(r);
  return out;
}

/* Read the range. parts (a list of ledger part names) re-reads only those
   and keeps the rest of the last read; none, a first read or a changed range
   reads everything. */
async function load(parts) {
  st.range = rangeOf(env.params().get("range"), st.range);
  const { since, until, hours } = rangeWindow(Math.floor(Date.now() / 1000), st.range);
  const prev = st.data;
  const only = prev && prev.hours === hours ? readsOf(parts) : null;
  const want = (r) => !only || only.has(r);
  const w = `since=${since}&until=${until}`;
  const notes = { ...(only ? st.notesBy || {} : {}) };
  const soft = (p, what, key) => p.catch((e) => { notes[key] = (notes[key] || []).concat(`${what}: ${e.message}`); return null; });
  for (const r of ["events", "edges", "stats", "timeline"]) if (want(r)) delete notes[r];
  const keep = Symbol("keep");
  // a first read (or a new range) has no list on the page yet: the light
  // answer draws it while the picture's reads are still on the way; a later
  // read redraws the list with the picture
  let settled = false;
  if (want("timeline") && (!prev || prev.hours !== hours)) {
    get(`timeline/view?hours=${hours}&shape=waits`)
      .then((w) => { if (!settled && w) { drawWaits(openWaitsOf(w), since, until, answeredOf(w)); st.waitsEarly = (st.waitsEarly || 0) + 1; } })
      .catch(() => {});
  }
  const [ev, edges, stats, tl] = await Promise.all([
    want("events") ? readEvents(since, until) : keep,
    want("edges") ? soft(readEdges(since, until), "참조 그래프", "edges") : keep,
    want("stats") ? soft(get(`refgraph/stats?${w}`), "참조 통계", "stats") : keep,
    want("timeline") ? soft(get(`timeline/view?hours=${hours}&shape=path`), "세션 상태", "timeline") : keep,
  ]);
  settled = true;
  if (ev !== keep) {
    const en = [];
    if (ev.full) en.push(`주의 사건이 ${PAGE * EVENT_PAGES}건을 넘어 ${hours}시간 전체를 읽지 못했습니다(앞부분만 그림)`);
    if (ev.lost) en.push(`한 초 안에 주의 사건이 ${PAGE}건을 넘는 때가 있어 그 초의 나머지를 건너뛰었습니다`);
    notes.events = en;
  }
  if (edges !== keep && edges && edges.truncated) notes.edges = (notes.edges || []).concat(`참조 간선이 ${EDGE_SPLIT_MIN / 60}분 안에 ${PAGE}건을 넘는 구간이 있어 그 구간의 일부만 그렸습니다`);
  const edgesOf = edges === keep ? null : edges;
  st.data = {
    since, until, hours,
    events: ev === keep ? prev.events : ev.events,
    edges: edges === keep ? prev.edges : (edgesOf && edgesOf.edges) || [],
    owners: edges === keep ? prev.owners : (edgesOf && edgesOf.owners) || {},
    stats: stats === keep ? prev.stats : stats || {},
    timeline: tl === keep ? prev.timeline : tl || {},
    truncated: { events: ev === keep ? prev.truncated.events : ev.truncated,
      edges: edges === keep ? prev.truncated.edges : !!(edgesOf && edgesOf.truncated) },
  };
  st.notesBy = notes;
  st.notes = ["events", "edges", "stats", "timeline"].flatMap((k) => notes[k] || []);
  st.reads = only ? [...only] : ["events", "edges", "stats", "timeline"];
}

function rangesHtml() {
  return RANGES.map((h) => `<button type="button" data-range="${h}" aria-pressed="${h === st.range}">${h}h</button>`).join("");
}

function draw() {
  const order = env.params().get("order");
  // the picture as wide as the column leaves it, the names and the last
  // labels' room aside
  const wrap = $("#ap-chart-wrap");
  const fit = (wrap && wrap.clientWidth ? wrap.clientWidth : 1000) - NAME_W - LEFT_PAD - RIGHT - 4;
  const pm = Number(env.params().get("pathmax"));
  const m = buildModel(st.data, [...st.rels], { order: order === "attention" ? "attention" : CHILD_ORDER, width: fit,
    pathMaxHours: pm > 0 ? pm : PATH_MAX_HOURS, expanded: st.expanded });
  st.model = m;
  $("#ap-ranges").innerHTML = rangesHtml();
  $("#ap-day").textContent = `${mmdd(m.since)} ${hhmm(m.since)} – ${mmdd(m.until)} ${hhmm(m.until)}`;
  $("#ap-counts").textContent = `세션 ${m.rows.length} · 주의 사건 ${m.events} · 노드 ${m.nodes.length} · 참조 ${m.refs}`;
  $("#ap-legend").innerHTML = legendHtml(m, st.rels);
  const first = !st.drawn;
  const keep = viewY();
  const old = $("#ap-tree-scroll");
  const keepX = old ? old.scrollLeft : null;
  // a person reading the present (the right end) keeps reading it as the
  // range grows
  const atEnd = !!old && old.scrollLeft + old.clientWidth >= old.scrollWidth - 4;
  const before = first ? null : snapshot();
  // a hover tooltip goes with the picture it described; a pinned one stays
  // where it was until it is closed, and so does one the pointer or the
  // focus is in (on its way to a link, d21-reach): a poll redraws every
  // pollMs, and took it from under the pointer (claunch-5cijd.21). Its
  // element is gone with the picture; leaving the tooltip closes it.
  // A redraw can also land while the pointer is still on the element or
  // between it and the tooltip (1 of 10 harness runs): that tooltip gets
  // the TIP_GRACE the pointer has after leaving its element.
  // The new picture usually draws the same thing again: the tooltip then
  // moves onto the new element and stays while the pointer rests on it,
  // as if nothing had been redrawn (claunch-5cijd.24 — the panel redraws
  // on every ledger frame, so a person reading a tooltip lost it
  // whenever any session acted).
  const held = tip.el && !tip.pinned ? tip.key : null;
  if (tip.el && !tip.pinned) {
    if (tip.target) tip.target.removeAttribute("aria-describedby");
    tip.target = null;
  }
  $("#ap-chart").innerHTML = m.rows.length ? render(m)
    : `<p class="empty">이 기간에 기록된 주의 사건이 없습니다.</p>`;
  if (tip.el && !tip.pinned) {
    const again = tipFind(held);
    const inTip = tip.el.matches(":hover") || tip.el.contains(document.activeElement);
    if (again) {
      // the pointer in the tooltip keeps what it reads (a link it is on
      // its way to); otherwise the tooltip says what the new draw knows
      if (inTip) { tip.target = again; again.setAttribute("aria-describedby", "ap-tip"); }
      else tipShow(again, false);
    }
    if (inTip || (again && tipUnder() === again)) clearTimeout(tip.leave);
    else tipLeave();
  }
  // the first draw opens at the right end (the present); a redraw keeps
  // where the person scrolled
  const sc = $("#ap-tree-scroll");
  if (!first) { setViewY(keep); if (sc && keepX != null) sc.scrollLeft = atEnd ? sc.scrollWidth : keepX; }
  else if (sc) sc.scrollLeft = sc.scrollWidth;
  // what this draw scrolled: the new tree starts at 0 and is put back where
  // the old one was, which fires a scroll the person did not make
  // (claunch-5cijd.25)
  selfScroll = [sc, env.scroller || document.scrollingElement].filter(Boolean)
    .map((el) => ({ el, x: el.scrollLeft, y: el.scrollTop }));
  st.drawn = true;
  // a redraw under a held legend item keeps the item's emphasis
  if (lg.key) lgApply(lg.key);
  $("#ap-folded").innerHTML = m.folded.length
    ? `<details><summary>주의 경로가 지나지 않은 그 밖 ${m.folded.length}개 세션</summary><div class="folded-list">${m.folded.map(esc).join(", ")}</div></details>` : "";
  const un = Object.entries(m.unresolved);
  $("#ap-unresolved").textContent = un.length ? `미확인 참조(그리지 않음): ${un.map(([k, n]) => `${k} ${n}`).join(" · ")}` : "";
  drawWaits(m.openWaits, m.since, m.until, m.answered);
  drawNotice();
  animate(before);
}

/* The waits column from waits (openWaitsOf) over the range since..until.
   draw() writes it with the picture; a first read writes it as soon as the
   light "waits" answer comes, before the picture's four reads
   (claunch-5cijd.28: the whole view of an hour took 0.13 to 5.4 s). */
function drawWaits(waits, since, until, done = []) {
  // the count is what still waits; the answered messages are listed only
  $("#ap-waits-count").textContent = String(waits.length);
  // the host's minimized button shows the same count (claunch-5cijd.30 SCOPE CHANGE)
  env.root.dispatchEvent(new CustomEvent("ap-waits", { detail: { count: waits.length } }));
  // waits opened in this period first; the ones open since an earlier day
  // are folded under one line (they are still open, only older)
  // each line leads where the wait's tooltip does: its source and title to
  // the wait's pane, its session to the session page (claunch-5cijd.21)
  goReg.w = [];
  const waitLi = (w) => {
    const d = waitDest(w);
    // who waits on whom (claunch-5cijd.27): "ask" -- an agent waits on the
    // person; "mine" -- the person's own message waits on an agent, with the
    // thread it is in
    const dir = w.mine ? "mine" : "ask";
    const where = w.mine && d && d.tid ? ` <span class="w-thread">${tipLink(d, esc(trunc((w.payload && w.payload.thread_title) || d.tid, 40)), "w")}</span>` : "";
    // an answered message: dimmed, when it was written and how long its
    // answer took (claunch-5cijd.27 SCOPE ADD)
    const when = w.done
      ? `<span class="muted">${esc(span(until - w.t))} 전</span> <span class="w-done">답 받음 · ${esc(span(Math.max(0, w.answered - w.t)))}</span>`
      : `<span class="muted">${esc(span(until - w.t))} 전부터</span>`;
    return `<li data-session="${esc(w.session)}" data-dir="${dir}"${w.done ? ` data-done="1"` : ""}><span class="w-src">${tipLink(d, esc(SOURCE_KO[w.source] || w.source), "w")}</span> <b>${tipLink({ session: w.session }, esc(w.session), "w")}</b>${where} ${when}<div class="w-title">${tipLink(d, esc(trunc(w.title, 90)), "w")}</div></li>`;
  };
  // the open ones first, the answered ones gathered under them: answered
  // messages at the top hid the gates and threads still waiting (th-8ee12f
  // m-90564f09); newest first inside each group
  const newest = (a, b) => b.t - a.t;
  const recent = waits.filter((w) => w.t >= since).sort(newest).concat(done.filter((w) => w.t >= since).sort(newest));
  const older = waits.filter((w) => w.t < since);
  $("#ap-waits-list").innerHTML = (recent.map(waitLi).join("") || `<li class="muted">이 기간에 열린 기다림이 없습니다.</li>`)
    + (older.length ? `<li class="older"><details><summary>이전부터 열린 기다림 ${older.length}건</summary><ol>${older.map(waitLi).join("")}</ol></details></li>` : "");
}

/* The summary switch (claunch-64kom): the context summary's own setting
   (daemon.ctxsum, GET/PUT /api/ctxsum), the one the old page's settings
   line writes. It is read once the first read of the picture is done and on 새로 고침,
   not on every ledger frame: that answer also carries the budget and the targets. The daemon
   sets enabled_at only when the setting turns from off to on, so a second
   "on" while it is on (a double click, two windows) starts nothing again. */
async function send(method, path, body) {
  const go = () => fetch(API + path, {
    method, credentials: "same-origin",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  let r = await go();
  if (r.status === 401 && await relogin()) r = await go();
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}
// The notice line holds the picture's notes, the failed read's reason and the
// switch's save error. Each lives in st, so a redraw or the other writer does
// not wipe the rest: a read error stays until a read succeeds, a save error
// until the next save or read of the setting.
function drawNotice() {
  const lines = (st.notes || []).concat(st.readError ? [st.readError] : [], st.sumError ? [st.sumError] : []);
  const notice = $("#ap-notice");
  notice.hidden = !lines.length;
  notice.textContent = lines.join(" · ");
}
function drawSummary() {
  const box = $("#ap-sum-on"), label = $("#ap-sum-state");
  if (!box) return;
  const known = typeof st.sum === "boolean";
  box.disabled = !known || st.sumSaving;
  box.checked = known && st.sum;
  if (label) label.textContent = !known ? "" : st.sum ? "켜짐" : "꺼짐 · 새 요약을 만들지 않습니다";
}
async function loadSummary() {
  try {
    const d = await get("ctxsum");
    st.sum = !!(d && d.settings && d.settings.enabled);
    st.sumError = "";
  } catch { st.sum = null; }   // an older daemon or no answer: the switch stays disabled
  drawSummary();
  drawNotice();
}
async function saveSummary(on) {
  if (st.sumSaving) return;
  st.sumSaving = true;
  drawSummary();
  try {
    const d = await send("PUT", "ctxsum", { enabled: on });
    st.sum = !!(d && d.settings && d.settings.enabled);
    st.sumError = "";
  } catch (e) {
    st.sumError = `요약 생성 설정을 저장하지 못했습니다: ${e.message}`;
  } finally {
    st.sumSaving = false;
    drawSummary();
    drawNotice();
  }
}

/* One read at a time: a change that comes while a read runs is kept and
   read after it, the parts of several changes as one. */
let reading = null, queued = undefined;
const ALL = "all";
function refresh(parts) {
  if (reading) {
    queued = queued === ALL || !parts ? ALL : [...new Set([...(queued || []), ...parts])];
    return reading;
  }
  reading = (async () => {
    try {
      await load(parts);
      st.readError = "";
      draw();
    } catch (e) {
      st.readError = `읽지 못했습니다: ${e.message}`;
      drawNotice();
    }
    st.refreshes = (st.refreshes || 0) + 1;
    env.root.dataset.booted = "1";
    if (env.standalone) document.documentElement.dataset.booted = "1";
  })().finally(() => {
    reading = null;
    if (queued !== undefined) { const q = queued; queued = undefined; refresh(q === ALL ? undefined : q); }
  });
  return reading;
}
/* A read that starts over: the first draw opens at the right end. */
function reload() {
  st.drawn = false;
  return refresh();
}

/* ------------------------------------------------------------------ */
/* the update's motion (claunch-5cijd.19 d19-motion)                  */
/* ------------------------------------------------------------------ */
/* A redraw that follows a read is compared with the picture it replaces:
   what is new appears (ap-enter, ANIM.enter ms) and is marked changed
   (ap-changed, ANIM.highlight ms); what is in both and moved slides from its
   old place (FLIP, ANIM.move ms). Under prefers-reduced-motion nothing
   slides or fades; the changed mark is drawn without motion for the same
   time (path.css). Keys are what stays the same across reads: a node is its
   session, time and shape; a row its session; a wait its session and title. */
const ANIM = { enter: 200, move: 300, highlight: 1500, maxMoves: 400 };
const KEYED = [
  ["#ap-chart .node", (e) => `n|${e.dataset.session}|${e.dataset.at}|${e.dataset.shape}`, true],
  ["#ap-chart .branch", (e) => `b|${e.dataset.session}`, false],
  ["#ap-chart .lane-name", (e) => `l|${e.dataset.session}`, false],
  ["#ap-chart .mark", (e) => `m|${e.dataset.kind}|${e.dataset.session}|${e.dataset.rel || ""}|${e.dataset.src || ""}`, true],
  ["#ap-waits-list li[data-session]", (e) => `w|${e.dataset.session}|${(e.querySelector(".w-title") || e).textContent}`, true],
];
function keyedEls() {
  const out = new Map();
  for (const [sel, keyOf, flag] of KEYED) {
    const seen = new Map();
    for (const el of env.root.querySelectorAll(sel)) {
      const k0 = keyOf(el), n = seen.get(k0) || 0;
      seen.set(k0, n + 1);
      out.set(n ? `${k0}#${n}` : k0, { el, flag });
    }
  }
  return out;
}
/* where each keyed element is before a redraw */
function snapshot() {
  const out = new Map();
  for (const [k, { el }] of keyedEls()) { const r = el.getBoundingClientRect(); out.set(k, { x: r.left, y: r.top }); }
  return out;
}
const reducedMotion = () => !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
function animate(before) {
  const res = { entered: 0, moved: 0, changed: 0, reduced: reducedMotion() };
  st.anim = res;
  if (!before) return res;
  const after = keyedEls();
  const moves = [];
  for (const [k, { el, flag }] of after) {
    const was = before.get(k);
    if (!was) {
      res.entered += 1;
      el.classList.add("ap-enter");
      if (flag) { el.classList.add("ap-changed"); res.changed += 1; }
      setTimeout(() => el.classList.remove("ap-enter"), ANIM.enter + 50);
      if (flag) setTimeout(() => el.classList.remove("ap-changed"), ANIM.highlight);
      continue;
    }
    if (res.reduced) continue;
    const r = el.getBoundingClientRect(), dx = was.x - r.left, dy = was.y - r.top;
    if (Math.abs(dx) >= 1 || Math.abs(dy) >= 1) moves.push([el, dx, dy]);
  }
  if (moves.length > ANIM.maxMoves) return res;
  for (const [el, dx, dy] of moves) {
    el.style.transition = "none";
    el.style.transform = `translate(${dx}px, ${dy}px)`;
    el.classList.add("ap-moving");
  }
  res.moved = moves.length;
  if (moves.length) {
    void env.root.offsetWidth;   // the old place is laid out before the slide starts
    for (const [el] of moves) {
      el.style.transition = `transform ${ANIM.move}ms ease`;
      el.style.transform = "";
      // the slide ends at its place even when the page got no frames
      // meanwhile (a background tab, a starved headless browser): "none"
      // cancels a transition still running, the read applies it
      setTimeout(() => {
        el.style.transition = "none";
        void getComputedStyle(el).transform;
        el.style.transition = "";
        el.classList.remove("ap-moving");
      }, ANIM.move + 50);
    }
  }
  return res;
}

/* ------------------------------------------------------------------ */
/* mounting                                                           */
/* ------------------------------------------------------------------ */
const SKELETON = (treeHref) => `<header id="ap-top">
  <div class="brand">주의 경로</div>
  <div class="day"><span id="ap-day"></span> <span id="ap-counts" class="muted"></span></div>
  <div id="ap-ranges" class="ranges" role="group" aria-label="포커스 범위"></div>
  <div class="tools">
    <label id="ap-sum" class="ap-sum" title="켜면 턴이 끝날 때마다 세션 대화를 요약합니다. 끄면 이 기능의 LLM 호출이 없습니다. 바꾸면 바로 저장합니다"><input type="checkbox" id="ap-sum-on" disabled> 요약 생성 <span id="ap-sum-state" class="muted"></span></label>
    <a id="ap-tree-link" href="${esc(treeHref)}" target="${treeHref === "tree.html" ? "_self" : "_top"}" title="이전 맥락 트리 화면(claunch-5cijd.14에서 제거 예정)">맥락 트리</a>
    <button type="button" id="ap-reload" title="다시 읽습니다">새로 고침</button>
  </div>
</header>
<div id="ap-legend" aria-label="범례"></div>
<div id="ap-notice" hidden></div>
<main id="ap-main">
  <section id="ap-chart-wrap" aria-label="주의 경로">
    <div id="ap-scroller"><div id="ap-chart"></div></div>
    <div id="ap-folded" class="muted"></div>
    <div id="ap-unresolved" class="muted"></div>
  </section>
  <aside id="ap-waits" aria-label="열린 기다림">
    <h2>열린 기다림 <span id="ap-waits-count" class="muted"></span></h2>
    <ol id="ap-waits-list"></ol>
  </aside>
</main>`;

/* Draw the page in root. opts: standalone (the page of its own: the URL's
   parameters, the window scrolls), scroller (the element that scrolls it),
   popHost (where the popover goes; it must be position: relative unless it
   is <body>), listen (where its listeners sit; default root, or document
   for the standalone page), dash (the dashboard's base URL), query (the
   parameters a panel keeps instead of the URL's), treeHref, open (a
   link's destination -> true when the host opened it). Returns the
   controller: refresh(parts) re-reads those ledger parts, reload() reads
   all again, redraw() draws the last read again, waitsCount() reads the
   open waits' count alone, destroy(). Each draw of the waits list sends an
   "ap-waits" event ({count}) on root. */
let current = null;
function mount(root, opts = {}) {
  if (current) current.destroy();
  const ac = new AbortController();
  env.root = root;
  env.standalone = !!opts.standalone;
  env.scroller = opts.scroller || null;
  env.popHost = opts.popHost || (env.standalone ? document.body : root);
  env.listen = opts.listen || (env.standalone ? document : root);
  env.query = new URLSearchParams(opts.query || "");
  env.sessionInfo = typeof opts.sessionInfo === "function" ? opts.sessionInfo : null;
  env.open = typeof opts.open === "function" ? opts.open : null;
  env.params = env.standalone ? () => new URLSearchParams(location.search) : () => env.query;
  if (opts.dash) { DASH = new URL(opts.dash, location.href); API = new URL("api/", DASH).href; }
  root.classList.add("attnpath");
  if (!root.querySelector("#ap-chart")) root.insertAdjacentHTML("afterbegin", SKELETON(opts.treeHref || "tree.html"));
  wire(ac.signal);
  st.data = null;
  const ctl = {
    st, root,
    refresh: (parts) => refresh(parts),
    reload,
    redraw: () => { if (st.data) draw(); },
    // the open waits' count alone, off the light answer: what a minimized
    // panel reads on its poll, nothing else (claunch-5cijd.30 SCOPE CHANGE)
    waitsCount: async () => {
      st.range = rangeOf(env.params().get("range"), st.range);
      const { hours } = rangeWindow(Math.floor(Date.now() / 1000), st.range);
      const w = await get(`timeline/view?hours=${hours}&shape=waits`);
      return w ? openWaitsOf(w).length : null;
    },
    destroy() { ac.abort(); tipHide(); clearTimeout(resizing); if (current === ctl) current = null; },
  };
  current = ctl;
  // the switch is read once the picture's first read is done, so its request
  // does not take a connection from the reads the picture waits on
  reload().then(loadSummary, loadSummary);
  return ctl;
}

/* The listeners of one mount, taken off together when it ends. */
let resizing = null;
function wire(signal) {
  const on = (el, type, fn, capture = false) => el.addEventListener(type, fn, { signal, capture });
  // where the pointer is, for a redraw that replaces what it rests on
  on(document, "mousemove", (e) => { tip.ptr = { x: e.clientX, y: e.clientY }; }, true);
  // the legend's hover (d23-legend-hover); its clicks stay as they were
  on(env.listen, "mouseover", (e) => {
    const it = e.target.closest && e.target.closest("#ap-legend .lg[data-lg]");
    if (!it || it.dataset.lg === lg.key) return;
    clearTimeout(lg.timer);
    lg.timer = setTimeout(() => { if (it.isConnected && it.matches(":hover")) lgApply(it.dataset.lg); }, LG_DELAY);
  });
  on(env.listen, "mouseout", (e) => {
    const it = e.target.closest && e.target.closest("#ap-legend .lg[data-lg]");
    if (!it || (e.relatedTarget && it.contains(e.relatedTarget))) return;
    clearTimeout(lg.timer);
    if (lg.key) lgApply(null);
  });
  // the fold buttons (SCOPE ADD 2): the opened parents are kept
  const fold = (b) => {
    const p = b.dataset.fold;
    if (st.expanded.has(p)) st.expanded.delete(p); else st.expanded.add(p);
    save();
    if (st.data) draw();
    const again = [...env.root.querySelectorAll(".fold-btn")].find((x) => x.dataset.fold === p);
    // the page stays where it was: a focus that scrolls would move the
    // picture under the pointer that just clicked
    if (again) again.focus({ preventScroll: true });
  };
  on(env.listen, "click", (e) => {
    const b = e.target.closest && e.target.closest(".fold-btn");
    if (b) fold(b);
    if (e.target.closest && e.target.closest("#ap-legend .lg-toggle")) legendToggle();
  });
  on(env.listen, "keydown", (e) => {
    const b = e.target.closest && e.target.closest(".fold-btn");
    if (!b || (e.key !== "Enter" && e.key !== " ")) return;
    e.preventDefault();
    fold(b);
  });
  // the open waits list's links (the tooltip's are taken on the tooltip)
  on(env.listen, "click", tipFollow);
  // the tooltips (d20-tip-trigger): hover shows after TIP_DELAY, focus at
  // once, a click or Enter/Space pins; Escape, or a press outside the
  // tooltip and its element, closes a pinned one
  on(env.listen, "mouseover", (e) => {
    const t = tipTarget(e.target);
    if (!t || tip.pinned || t === tip.target) return;
    tipLater(t);
  });
  on(env.listen, "mouseout", (e) => {
    const t = tipTarget(e.target);
    if (!t || tip.pinned || (e.relatedTarget && (t.contains(e.relatedTarget) || tipTarget(e.relatedTarget) === t))) return;
    clearTimeout(tip.timer);
    if (tip.el && e.relatedTarget && tip.el.contains(e.relatedTarget)) return;
    if (tip.target === t && document.activeElement !== t) tipLeave();
  });
  on(env.listen, "focusin", (e) => {
    const t = tipTarget(e.target);
    if (t && !tip.pinned) tipShow(t, false);
  });
  on(env.listen, "focusout", (e) => {
    const t = tipTarget(e.target);
    if (t && !tip.pinned && tip.target === t) tipHide();
  });
  on(env.listen, "click", (e) => {
    const t = tipTarget(e.target);
    if (!t) return;
    if (tip.pinned && tip.target === t) tipHide(); else tipShow(t, true);
  });
  on(env.listen, "keydown", (e) => {
    const t = tipTarget(e.target);
    if (!t || (e.key !== "Enter" && e.key !== " ")) return;
    e.preventDefault();
    if (tip.pinned && tip.target === t) tipHide(); else tipShow(t, true);
  });
  on(document, "click", (e) => {
    if (!tip.pinned || tipTarget(e.target) || (tip.el && tip.el.contains(e.target))) return;
    tipHide();
  });
  on(document, "keydown", (e) => {
    if (e.key === "Escape" && tip.el) {
      tipHide();
    }
  });
  // (a scroll inside the tooltip itself is its reader's, d21-reach)
  // (a draw putting the picture back where it was is nobody's scroll,
  // claunch-5cijd.25)
  on(window, "scroll", (e) => { if (selfScrolled(e)) return; if (tip.el && !tip.el.contains(e.target)) { if (tip.pinned) tipPlace(); else tipHide(); } }, true);
  on(window, "claunch-theme", () => { if (tip.el) tipPaint(); });
  on(env.listen, "change", (e) => {
    const rel = e.target && e.target.dataset && e.target.dataset.rel;
    if (!rel) return;
    if (e.target.checked) st.rels.add(rel); else st.rels.delete(rel);
    save();
    if (st.data) draw();
  });
  on($("#ap-reload"), "click", () => { reload(); loadSummary(); });
  on($("#ap-sum-on"), "change", (e) => { saveSummary(e.target.checked); });
  on($("#ap-ranges"), "click", (e) => {
    const b = e.target.closest && e.target.closest("[data-range]");
    if (!b) return;
    const h = Number(b.dataset.range);
    if (env.standalone) {
      const u = new URL(location.href);
      u.searchParams.set("range", String(h));
      try { history.replaceState(null, "", u.href); } catch { /* a frame that refuses */ }
    } else env.query.set("range", String(h));
    st.range = h;
    save();
    reload();
  });
  on(window, "resize", () => {
    clearTimeout(resizing);
    resizing = setTimeout(() => { if (st.data) draw(); }, 200);
  });
}

window.attnPath = { st, buildModel, makeAxis, orderRows, crossings, classify, laneStates, rangeOf, rangeWindow,
  mount, refresh, reload, animate, snapshot, readsOf, PART_READS, ANIM,
  BUSY_GAP, IDLE_GAP, GAP_PX, MERGE_PX, MIN_W, CHILD_ORDER, RANGES, RANGE_DEFAULT, PAGE, PATH_MAX_HOURS, JUMP_X, MOVE_LANES, THIN_DY, ROW_DY, DEFAULT_RELS };
globalThis.AttnPath = window.attnPath;
// the standalone page (index.html) mounts itself; the dashboard mounts it
// in its panel (attnpanel.js)
if (document.body && document.body.hasAttribute("data-attnpath-standalone")) mount(document.body, { standalone: true });
})();
