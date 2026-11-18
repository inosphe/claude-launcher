/* The attention path page (claunch-5cijd.12): one day of where the person
   looked, drawn as the reference picture (th-dc1fb9, th-6b1831
   m-e38ecf6f) draws a flow, one picture per episode (th-ae189f m-b09dc3ff,
   th-6b1831 m-768a64ea).

   An episode is a run of the person's events with no silence longer than
   EPISODE_GAP and one root session (the top of the visited session's spawn
   chain); an episode that would hold more than MAX_BRANCHES sessions is
   cut where the next one would enter. The episodes stack top to bottom in
   time order, a line between two of them saying the silence or the root
   change. Inside one: every visited session is a branch, in order of first
   visit, BRANCH_DY apart; the first is the trunk the others curve off at
   their first visit. The branch's line kind is the session's estimated
   state; the highlighted path runs through the person's nodes in order,
   curving to another branch when the person moved there and back when the
   person returned. A branch ends with its last node's label (and ▏ when
   the session exited); spawns, waits and reference edges are small marks
   on the branch, the detail in their tooltip. docs/context-summary.md
   「주의 경로 화면」 is the rule this file implements.

   Read only, from four existing APIs (no store of its own):
     GET /api/attention/events   the person's events (claunch-5cijd.11)
     GET /api/refgraph/edges     reference edges, with owners=1 (claunch-5cijd.15)
     GET /api/refgraph/stats     edge counts per rel and the unresolved tally
     GET /api/timeline/view      open decisions and activity per session

   The branch state (working / waiting on the person / idle) is an
   estimate: the daemon keeps no history of a session's state
   (claunch-vzg5l). Waiting is a decision of the timeline opened in the
   period and open over that span; working is a span where the session's
   timeline activity comes at most BUSY_GAP apart; the rest is idle. The
   legend says so.

   What is pure (buildModel, episodes, classify, laneStates) is exposed on
   window.attnPath so the browser harness (tests/web/attnpath_browser.cjs)
   measures the same code that draws. */
"use strict";

/* Activity this close together counts as one working span (seconds). The
   one place the estimate's threshold lives (th-ae189f m-1e5734fd). */
const BUSY_GAP = 600;
/* A silence longer than this ends an episode (seconds). */
const EPISODE_GAP = 600;
const MAX_BRANCHES = 6;    // sessions in one episode before it is cut
/* A change of the visited root session also ends an episode when true.
   Off: on 2026-11-18 the person changed root between two consecutive
   events 134 times, which made 145 episodes of mostly one branch. */
const SPLIT_ON_ROOT = false;
const BRANCH_DY = 90;      // px between two branches
const NODE_DX = 64;        // px at least between two nodes of a picture
const MIN_NODE_DX = 30;    // ... when the picture is scaled to the page's width
const PX_PER_MIN = 12;     // px per minute where nodes are further apart
const LEFT = 150;          // px of the branch-name column
const RIGHT = 290;         // room for the last node's label (LABEL_CHARS wide)
const TOP = 34;            // px above the first branch
const BRANCH_LEAD = 24;    // px of a branch before its first node
const MARK_DX = 10;        // px between two marks under one branch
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
  plan: "plan", qa: "QA", spawn: "spawn" };

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const trunc = (s, n) => { s = String(s == null ? "" : s); return s.length > n ? `${s.slice(0, n - 1)}…` : s; };
const toEpoch = (v) => (v == null ? null : typeof v === "number" ? v : (Date.parse(v) / 1000) || null);
const hhmm = (t) => { const d = new Date(t * 1000); return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; };
function span(sec) {
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}시간 ${m}분` : `${m}분`;
}

const DASH = new URL("../../", location.href);
const API = new URL("api/", DASH).href;

/* ------------------------------------------------------------------ */
/* the day                                                            */
/* ------------------------------------------------------------------ */
function dayWindow(now, dayParam) {
  let start;
  if (dayParam && /^\d{4}-\d{2}-\d{2}$/.test(dayParam)) {
    const [y, m, d] = dayParam.split("-").map(Number);
    start = new Date(y, m - 1, d).getTime() / 1000;
  } else {
    const d = new Date(now * 1000);
    start = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000;
  }
  const end = Math.min(now, start + 86400);
  return { since: start, until: Math.max(end, start + 60) };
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
/* pure model                                                         */
/* ------------------------------------------------------------------ */
/* The person's events cut into episodes: a new one starts after a silence
   longer than EPISODE_GAP, where the visited root changes, or where a
   session beyond MAX_BRANCHES would enter. */
function episodes(person, rootOf) {
  const out = [];
  let cur = null;
  for (const e of person) {
    const root = rootOf(e.session);
    const why = !cur ? "start"
      : e.at - cur.t1 > EPISODE_GAP ? "gap"
        : SPLIT_ON_ROOT && root !== cur.root ? "root"
          : !cur.sessions.includes(e.session) && cur.sessions.length >= MAX_BRANCHES ? "full" : null;
    if (why) {
      cur = { t0: e.at, t1: e.at, root, roots: [], sessions: [], events: [], why, gap: out.length ? e.at - out[out.length - 1].t1 : 0 };
      out.push(cur);
    }
    if (!cur.sessions.includes(e.session)) cur.sessions.push(e.session);
    if (!cur.roots.includes(root)) cur.roots.push(root);
    cur.events.push(e);
    cur.t1 = e.at;
  }
  return out;
}

/* data: {since, until, events, edges, owners, stats, timeline}. */
function buildModel(data, rels, fitWidth) {
  const { since, until } = data;
  const events = (data.events || []).filter((e) => e.at >= since && e.at <= until)
    .sort((a, b) => a.at - b.at || (a.id || 0) - (b.id || 0));
  const person = events.filter(isPerson);
  const parentOf = new Map();
  for (const e of events) for (const r of e.refs || []) if (r.startsWith("parent:")) parentOf.set(e.session, r.slice(7));
  for (const ed of data.edges || []) {
    if (ed.rel === "spawned" && ed.from.startsWith("session:") && ed.to.startsWith("session:"))
      parentOf.set(ed.to.slice(8), ed.from.slice(8));
  }
  const rootOf = (n) => {
    let r = n;
    const seen = new Set([n]);
    while (parentOf.has(r) && !seen.has(parentOf.get(r))) { r = parentOf.get(r); seen.add(r); }
    return r;
  };

  const tl = data.timeline || {};
  // a decision the timeline marks ignored waits on nobody
  const decisions = (tl.decisions || []).filter((d) => !d.ignored);
  const activity = (tl.events || []).concat(tl.spans || []);
  const span0 = (d) => [toEpoch(d.t), d.t_close ? toEpoch(d.t_close) : until];
  // only a decision opened in the period draws a waiting span; the ones
  // open since before it are counted once above the pictures (m-b040e087)
  const waitsOf = (s) => decisions.filter((d) => d.session === s).map(span0)
    .filter(([a, b]) => a != null && b != null && a >= since && b > a);
  const actsOf = (s) => activity.filter((a) => a.session === s).map((a) => toEpoch(a.t)).filter((t) => t != null);

  // the end of an edge is placed on a session: thread/tmsg by the thread's
  // owner (owners=1), an issue by its assignee, a commit by its committer,
  // a mesh message by its author, a gate (ask2-…) by the session of the run
  // that asked it (the timeline's decision for it)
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
  // a spawned edge whose spawn event is in the log is already its spawn mark
  const spawnPairs = new Set(events.filter((e) => e.kind === "session.spawn" && parentOf.has(e.session))
    .map((e) => `${parentOf.get(e.session)}>${e.session}`));
  const refs = [];
  for (const ed of data.edges || []) {
    if (!on.has(ed.rel) || ed.at < since || ed.at > until) continue;
    const a = sessionOf(ed.from), b = sessionOf(ed.to);
    if (!a || !b || a === b) continue;
    if (ed.rel === "spawned" && spawnPairs.has(`${a}>${b}`)) continue;
    refs.push({ at: ed.at, rel: ed.rel, src: ed.src, conf: ed.conf, from: a, to: b, quote: ed.quote || "" });
  }

  // what a node is about (th-ae189f m-62d49262 3): the title of the
  // timeline decision the event answered (its ref is the decision's key),
  // else the title of the thread it is in, else the session's issue and
  // task; the kind is already the node's shape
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

  const eps = episodes(person, rootOf).map((ep, i) => {
    // nodes: a run of one shape within one visit is one node with its count
    // (○×5); a red ◆ is never merged
    const nodes = [];
    let prev = null;
    for (const e of ep.events) {
      const shape = classify(e);
      if (prev && prev.session === e.session && prev.shape === shape && shape !== "irreversible") {
        prev.n += 1; prev.refs = Math.max(prev.refs, (e.refs || []).length); prev.members.push(e); prev.t1 = e.at;
        continue;
      }
      prev = { at: e.at, t1: e.at, kind: e.kind, pane: e.pane, ref: e.ref, session: e.session, shape,
        label: nodeLabel(e), content: contentOf(e), refs: (e.refs || []).length, n: 1, members: [e] };
      nodes.push(prev);
    }
    // x: time at PX_PER_MIN, but never closer than NODE_DX to the last
    // node; a picture wider than fitWidth (the page's width) is scaled to
    // it, two nodes kept at least MIN_NODE_DX apart (th-ae189f m-3209685a)
    const gaps = nodes.map((n, k) => (k ? Math.max(NODE_DX, ((n.at - nodes[k - 1].t1) / 60) * PX_PER_MIN) : 0));
    const room = (fitWidth || Infinity) - RIGHT - (LEFT + 40);
    const total = gaps.reduce((a, g) => a + g, 0);
    const f = total > room && room > 0 ? room / total : 1;
    let x = LEFT + 40;
    nodes.forEach((n, k) => {
      if (k) x += Math.max(MIN_NODE_DX, gaps[k] * f);
      n.x = x;
    });
    const xOf = (t) => {
      if (t <= nodes[0].at) return nodes[0].x - Math.min(30, ((nodes[0].at - t) / 60) * PX_PER_MIN);
      for (let k = 0; k < nodes.length; k++) {
        const n = nodes[k], nx = nodes[k + 1];
        if (t <= n.t1) return n.x;
        if (!nx) return n.x + Math.min(30, ((t - n.t1) / 60) * PX_PER_MIN);
        if (t < nx.at) return n.x + ((t - n.t1) / Math.max(1, nx.at - n.t1)) * (nx.x - n.x);
      }
      return x;
    };
    const t1 = ep.t1, end = t1 + EPISODE_GAP;
    const branches = ep.sessions.map((s, k) => {
      const mine = nodes.filter((n) => n.session === s);
      const first = mine[0], last = mine[mine.length - 1];
      const exit = events.find((e) => e.kind === "session.exit" && e.session === s && e.at >= first.at && e.at <= end);
      // the branch runs from BRANCH_LEAD px before its first node to its
      // last node; nothing joins it to another branch but the path
      const b = {
        session: s, k, y: TOP + 26 + k * BRANCH_DY, t0: first.at, t1: last.t1,
        x0: first.x - BRANCH_LEAD, x1: last.x, last, exit: exit ? exit.at : null,
      };
      b.states = laneStates(b.t0 - 60, Math.max(b.t1, b.t0 + 1), waitsOf(s), actsOf(s)).map((p) => ({
        ...p, x0: p.t0 <= b.t0 ? b.x0 : xOf(p.t0), x1: p.t1 >= b.t1 ? b.x1 : xOf(p.t1) }));
      if (b.exit) b.exitX = b.x1 + 9;
      return b;
    });
    const by = new Map(branches.map((b) => [b.session, b]));
    for (const n of nodes) n.y = by.get(n.session).y;
    // marks on a branch: spawns by or of its session, waits it opened, the
    // reference edges with an end on it -- in the episode's time
    const marks = [];
    const inEp = (t) => t >= ep.t0 - 60 && t <= end;
    for (const e of events) {
      if (e.kind !== "session.spawn" || !inEp(e.at)) continue;
      const parent = parentOf.get(e.session);
      const b = by.get(parent) || by.get(e.session);
      if (b) marks.push({ kind: "spawn", at: e.at, session: b.session, title: `${hhmm(e.at)} spawn ${parent ? `${parent} → ` : ""}${e.session}` });
    }
    for (const d of decisions) {
      const b = by.get(d.session);
      const [a, z] = span0(d);
      if (!b || a == null || a < since || !inEp(a)) continue;
      // a wait answered within BUSY_GAP is already the answer's node
      if (d.t_close && z - a < BUSY_GAP) continue;
      marks.push({ kind: "wait", at: a, session: b.session, open: !d.t_close,
        title: `${hhmm(a)} ${SOURCE_KO[d.source] || d.source} 대기 ${d.t_close ? span(z - a) : "중"} — ${d.title || ""}` });
    }
    for (const r of refs) {
      if (!inEp(r.at)) continue;
      const b = by.get(r.from) || by.get(r.to);
      if (!b) continue;
      marks.push({ kind: "ref", at: r.at, session: b.session, rel: r.rel, src: r.src, conf: r.conf,
        title: `${hhmm(r.at)} ${r.from} ${r.rel} ${r.to}${r.quote ? ` — ${r.quote}` : ""}` });
    }
    marks.sort((p, q) => p.at - q.at);
    for (const mk of marks) {
      const b = by.get(mk.session);
      mk.x = Math.max(b.x0, Math.min(b.x1, xOf(mk.at)));
      mk.y = b.y;
    }
    // marks sit on one row under their branch, at least MARK_DX apart
    const lastMark = new Map();
    for (const mk of marks) {
      const prev = lastMark.get(mk.session);
      if (prev != null && mk.x < prev + MARK_DX) mk.x = prev + MARK_DX;
      lastMark.set(mk.session, mk.x);
    }
    const width = Math.max(...branches.map((b) => Math.max(b.exitX || b.x1, lastMark.get(b.session) || 0))) + RIGHT;
    return { i, t0: ep.t0, t1, root: ep.root, roots: ep.roots, why: ep.why, gap: ep.gap, sessions: ep.sessions, nodes, branches, marks,
      width, height: TOP + 26 + (branches.length - 1) * BRANCH_DY + 44 };
  });

  const visited = new Set(person.map((e) => e.session));
  let priorWaits = 0;
  const priorBy = new Set();
  for (const d of decisions) {
    if (!d.session || !visited.has(d.session)) continue;
    const [a, b] = span0(d);
    if (a != null && a < since && b > since) { priorWaits += 1; priorBy.add(d.session); }
  }
  // sessions of the day the path did not pass through
  const others = new Set();
  for (const e of events) if (e.session && !visited.has(e.session)) others.add(e.session);

  // waits still open now, sessions alive
  const alive = (s) => { const r = (tl.sessions || {})[s]; return !r || r.status !== "exited"; };
  const openWaits = decisions.filter((d) => d.state === "open" && d.session && alive(d.session))
    .map((d) => ({ session: d.session, source: d.source, title: d.title || "", t: toEpoch(d.t), key: d.key }))
    .filter((d) => d.t != null).sort((a, b) => a.t - b.t);

  // rel counts of the day (stats) and the unresolved tally per kind
  const relCounts = {};
  const st = data.stats || {};
  for (const src of Object.keys(st.edges || {})) for (const [rel, n] of Object.entries(st.edges[src])) relCounts[rel] = (relCounts[rel] || 0) + n;
  const unresolved = {};
  for (const r of st.unresolved || []) unresolved[r.kind] = (unresolved[r.kind] || 0) + (r.count || 0);

  return {
    since, until, episodes: eps, visited: [...visited], priorWaits, priorSessions: priorBy.size,
    nodes: eps.reduce((a, ep) => a + ep.nodes.length, 0), events: person.length,
    refs: eps.reduce((a, ep) => a + ep.marks.filter((mk) => mk.kind === "ref").length, 0),
    folded: [...others].sort(), openWaits, relCounts, unresolved,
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
function curve(x0, y0, x1, y1) {
  if (y0 === y1) return ` L${x1},${y1}`;
  const mx = (x0 + x1) / 2;
  return ` C${mx},${y0} ${mx},${y1} ${x1},${y1}`;
}
function shapeSvg(n) {
  const { x, y } = n;
  if (n.shape === "read") return `<circle class="nd nd-read" cx="${x}" cy="${y}" r="5"/>`;
  const cls = n.shape === "irreversible" ? "nd nd-irrev" : "nd nd-change";
  return `<path class="${cls}" d="M${x},${y - 6} L${x + 6},${y} L${x},${y + 6} L${x - 6},${y} Z"/>`;
}
const fmtN = (x) => Math.round(x * 10) / 10;

/* The width a label takes at 11px: a Hangul syllable or other wide
   character about 11px, the rest about 6.5px. */
const textW = (t) => [...String(t)].reduce((a, c) => a + (c.charCodeAt(0) > 0x2e80 ? 11 : 6.5), 0);

function renderEpisode(ep) {
  const out = [];
  out.push(`<svg class="ep-svg" xmlns="http://www.w3.org/2000/svg" width="${fmtN(ep.width)}" height="${ep.height}" viewBox="0 0 ${fmtN(ep.width)} ${ep.height}">`);
  // branches: a line from just before the session's first node to its last
  // one, the line kind its estimated state; nothing vertical joins them
  for (const b of ep.branches) {
    out.push(`<g class="branch" data-session="${esc(b.session)}" data-k="${b.k}">`);
    out.push(`<text class="lane-name" x="12" y="${b.y + 4}">${esc(trunc(b.session, 18))}</text>`);
    for (const p of b.states) {
      if (p.x1 - p.x0 < 0.5) continue;
      out.push(`<line class="st st-${p.state}" data-state="${p.state}" x1="${fmtN(p.x0)}" y1="${b.y}" x2="${fmtN(p.x1)}" y2="${b.y}"${STATE_DASH[p.state] ? ` stroke-dasharray="${STATE_DASH[p.state]}"` : ""}/>`);
    }
    if (b.exit) out.push(`<line class="exit" data-session="${esc(b.session)}" x1="${fmtN(b.exitX)}" y1="${b.y - 8}" x2="${fmtN(b.exitX)}" y2="${b.y + 8}"><title>${esc(`${hhmm(b.exit)} ${b.session} 종료`)}</title></line>`);
    out.push("</g>");
  }
  // the attention path: the only thing that moves between branches
  const b0 = ep.branches[0];
  let d = `M${fmtN(b0.x0)},${b0.y}`;
  let px = b0.x0, py = b0.y;
  for (const n of ep.nodes) { d += curve(px, py, n.x, n.y); px = n.x; py = n.y; }
  out.push(`<path class="attn" d="${d}"/>`);
  // marks: one row under the branch, the detail in the tooltip
  for (const mk of ep.marks) {
    const x = fmtN(mk.x), y = mk.y + 12;
    let g;
    if (mk.kind === "spawn") g = `<path class="mk-spawn" d="M${x - 4},${y} C${x},${y} ${x},${y + 8} ${x + 4},${y + 8}"/>`;
    else if (mk.kind === "wait") g = `<line class="mk-wait" x1="${x}" y1="${y}" x2="${x}" y2="${y + 8}" stroke-dasharray="2 2"/>${mk.open ? `<circle class="mk-wait-open" cx="${x}" cy="${y + 9}" r="2"/>` : ""}`;
    else {
      const op = mk.src === "model" ? Math.max(0.25, Math.min(1, mk.conf || 0.6)) : 0.75;
      g = `<path class="ref ref-${mk.src}" opacity="${op.toFixed(2)}" d="${mk.src === "model" ? wavy(x, y, y + 8, 2, 4) : `M${x},${y} L${x},${y + 8}`}"/>`;
    }
    out.push(`<g class="mark mk-${mk.kind}" data-kind="${mk.kind}" data-session="${esc(mk.session)}"${mk.rel ? ` data-rel="${esc(mk.rel)}" data-src="${mk.src}"` : ""}>${g}<title>${esc(mk.title)}</title></g>`);
  }
  // nodes. A label is what the node is about, LABEL_CHARS long, with ×N;
  // it sits above the node from its left, and only where it does not run
  // into the branch's previous label. The branch's last node carries its
  // label to the right. The time is under a visit's first node.
  const labelEnd = new Map(), timeEnd = new Map();
  let prevSession = null;
  for (const n of ep.nodes) {
    const head = `${hhmm(n.at)} ${n.label} · ${n.session}${n.refs ? ` · 참조 ${n.refs}` : ""}\n${n.content}`;
    const rest = n.members.slice(1).map((e) => `${hhmm(e.at)} ${nodeLabel(e)} · ${e.session}${e.ref ? ` · ${e.ref}` : ""}`);
    out.push(`<g class="node" data-shape="${n.shape}" data-kind="${esc(n.kind)}" data-session="${esc(n.session)}" data-n="${n.n}">${shapeSvg(n)}<title>${esc([head, ...rest].join("\n"))}</title>`);
    const text = `${trunc(n.content, LABEL_CHARS)}${n.n > 1 ? ` ×${n.n}` : ""}`;
    const branch = ep.branches.find((b) => b.session === n.session);
    const isEnd = branch.last === n;
    const visitStart = n.session !== prevSession;
    if (isEnd) {
      const lx = n.x + (branch.exit ? 16 : 10);
      out.push(`<text class="lbl lbl-end lbl-${n.shape}" x="${fmtN(lx)}" y="${n.y + 4}">${esc(text)}</text>`);
    } else if (visitStart || n.n > 1 || n.shape === "irreversible") {
      const lx = n.x - 6;
      if (lx >= (labelEnd.get(n.session) || -Infinity) + 8) {
        labelEnd.set(n.session, lx + textW(text));
        out.push(`<text class="lbl lbl-${n.shape}" x="${fmtN(lx)}" y="${n.y - 11}">${esc(text)}</text>`);
      }
    }
    if (visitStart && n.x - 15 >= (timeEnd.get(n.session) || -Infinity) + 4) {
      timeEnd.set(n.session, n.x + 15);
      out.push(`<text class="when" x="${fmtN(n.x)}" y="${n.y + 33}" text-anchor="middle">${hhmm(n.at)}</text>`);
    }
    out.push("</g>");
    prevSession = n.session;
  }
  out.push("</svg>");
  return out.join("");
}

function render(m) {
  const out = [];
  if (m.priorWaits) out.push(`<div class="prior-wait" data-n="${m.priorWaits}">이전부터 대기 ${m.priorWaits}건 · 세션 ${m.priorSessions}개 (목록은 오른쪽 「이전부터 열린 기다림」)</div>`);
  for (const ep of m.episodes) {
    if (ep.i) {
      const why = ep.why === "gap" ? `${span(ep.gap)} 공백` : ep.why === "root" ? "루트 세션 바뀜" : `세션 ${MAX_BRANCHES}개 초과로 나눔`;
      out.push(`<div class="ep-sep" data-why="${ep.why}" data-gap="${Math.round(ep.gap)}"><span>${esc(why)}</span></div>`);
    }
    out.push(`<section class="ep" data-i="${ep.i}" data-root="${esc(ep.root)}"><h3 class="ep-title">${hhmm(ep.t0)}–${hhmm(ep.t1)} · ${esc(ep.roots.slice(0, 3).join(", "))}${ep.roots.length > 3 ? ` 외 ${ep.roots.length - 3}` : ""} · 방문 세션 ${ep.sessions.length}개</h3>`
      + `<div class="ep-scroll">${renderEpisode(ep)}</div></section>`);
  }
  return out.join("");
}

function legendHtml(m, rels) {
  const sample = (cls, dash) => `<svg width="38" height="12" aria-hidden="true"><line class="${cls}" x1="2" y1="6" x2="36" y2="6"${dash ? ` stroke-dasharray="${dash}"` : ""}/></svg>`;
  const items = [
    `<span class="lg" data-lg="work">${sample("st st-work", "")}작업 중(활동 간격 ≤${BUSY_GAP / 60}분 기준 추정)</span>`,
    `<span class="lg" data-lg="wait">${sample("st st-wait", STATE_DASH.wait)}사용자 대기(열린 게이트·질문 기준 추정)</span>`,
    `<span class="lg" data-lg="idle">${sample("st st-idle", STATE_DASH.idle)}유휴</span>`,
    `<span class="lg" data-lg="attn">${sample("attn", "")}사용자의 주의 경로</span>`,
    `<span class="lg"><svg width="14" height="14" aria-hidden="true"><circle class="nd nd-read" cx="7" cy="7" r="5"/></svg>읽음</span>`,
    `<span class="lg"><svg width="14" height="14" aria-hidden="true"><path class="nd nd-change" d="M7,1 L13,7 L7,13 L1,7 Z"/></svg>되돌릴 수 있는 변경</span>`,
    `<span class="lg"><svg width="14" height="14" aria-hidden="true"><path class="nd nd-irrev" d="M7,1 L13,7 L7,13 L1,7 Z"/></svg>되돌릴 수 없는 승인</span>`,
    `<span class="lg">라벨의 ×N: 같은 종류 연속 N건</span>`,
    `<span class="lg"><svg width="10" height="14" aria-hidden="true"><line class="exit" x1="5" y1="1" x2="5" y2="13"/></svg>세션 종료</span>`,
    `<span class="lg"><svg width="20" height="16" aria-hidden="true"><path class="mk-spawn" d="M2,3 C8,3 8,14 16,14"/></svg>spawn</span>`,
    `<span class="lg"><svg width="10" height="16" aria-hidden="true"><line class="mk-wait" x1="5" y1="1" x2="5" y2="15" stroke-dasharray="3 2"/></svg>이 기간에 열린 대기</span>`,
    `<span class="lg" data-lg="ref-code"><svg width="14" height="16" aria-hidden="true"><path class="ref ref-code" d="M7,1 L7,15"/></svg>참조(코드 추출)</span>`,
    `<span class="lg" data-lg="ref-model"><svg width="14" height="16" aria-hidden="true"><path class="ref ref-model" d="${wavy(7, 1, 15, 3, 4)}"/></svg>참조(모델 추정, 투명도=확신도)</span>`,
  ];
  const all = [...new Set([...Object.keys(m.relCounts), ...DEFAULT_RELS])].sort();
  const boxes = all.map((rel) => {
    const n = m.relCounts[rel] || 0;
    return `<label class="rel${n ? "" : " empty"}" title="${n ? `오늘 ${n}건` : "오늘 간선 없음"}"><input type="checkbox" data-rel="${esc(rel)}"${rels.has(rel) ? " checked" : ""}${n ? "" : " disabled"}> ${esc(rel)} <span class="muted">${n}</span></label>`;
  });
  return `<div class="lg-row">${items.join("")}</div><div class="lg-row rels"><span class="muted">표시할 참조:</span>${boxes.join("")}</div>`;
}

/* ------------------------------------------------------------------ */
/* loading                                                            */
/* ------------------------------------------------------------------ */
const st = { busy: 0, data: null, model: null, rels: new Set(DEFAULT_RELS), error: "" };
const STORE = "claunch.ctxsum.path";
try {
  const saved = JSON.parse(localStorage.getItem(STORE) || "null");
  if (saved && Array.isArray(saved.rels)) st.rels = new Set(saved.rels);
} catch { /* storage off */ }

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

async function load() {
  const params = new URLSearchParams(location.search);
  const now = Date.now() / 1000;
  const { since, until } = dayWindow(now, params.get("day"));
  const w = `since=${since}&until=${until}`;
  const hours = Math.min(24 * 14, Math.max(0.5, Math.ceil((now - since) / 3600)));
  const notes = [];
  const soft = (p, what) => p.catch((e) => { notes.push(`${what}: ${e.message}`); return null; });
  const [ev, edges, stats, tl] = await Promise.all([
    get(`attention/events?${w}&limit=5000`),
    soft(get(`refgraph/edges?${w}&describe=1&owners=1&limit=5000`), "참조 그래프"),
    soft(get(`refgraph/stats?${w}`), "참조 통계"),
    soft(get(`timeline/view?hours=${hours}`), "세션 상태"),
  ]);
  if (ev.truncated) notes.push("사건이 5000건을 넘어 앞부분만 그렸습니다");
  st.data = {
    since, until, events: ev.events || [], edges: (edges && edges.edges) || [],
    owners: (edges && edges.owners) || {}, stats: stats || {}, timeline: tl || {},
  };
  st.notes = notes;
}

function draw() {
  const m = buildModel(st.data, [...st.rels], $("#scroller").clientWidth);
  st.model = m;
  const d = new Date(m.since * 1000);
  $("#day").textContent = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${hhmm(m.since)}–${hhmm(m.until)}`;
  $("#counts").textContent = `에피소드 ${m.episodes.length} · 방문 세션 ${m.visited.length} · 주의 사건 ${m.events} · 참조 ${m.refs}`;
  $("#legend").innerHTML = legendHtml(m, st.rels);
  // the legend stays on top while the pictures scroll; the waits column
  // sticks under it
  document.documentElement.style.setProperty("--legend-h", `${$("#legend").offsetHeight}px`);
  const first = !st.drawn;
  const keep = window.scrollY;
  $("#chart").innerHTML = m.episodes.length ? render(m)
    : `<p class="empty">이 기간에 기록된 주의 사건이 없습니다.</p>`;
  // the first draw of a period that runs up to now opens at the latest
  // episode (the present); a redraw keeps where the person scrolled
  if (!first) window.scrollTo(0, keep);
  else if (Date.now() / 1000 - m.until < 120 && m.episodes.length) {
    const last = document.querySelector("section.ep:last-of-type");
    if (last) last.scrollIntoView({ block: "end" });
  }
  st.drawn = true;
  $("#folded").innerHTML = m.folded.length
    ? `<details><summary>주의 경로가 지나지 않은 그 밖 ${m.folded.length}개 세션</summary><div class="folded-list">${m.folded.map(esc).join(", ")}</div></details>` : "";
  const un = Object.entries(m.unresolved);
  $("#unresolved").textContent = un.length ? `미확인 참조(그리지 않음): ${un.map(([k, n]) => `${k} ${n}`).join(" · ")}` : "";
  $("#waits-count").textContent = String(m.openWaits.length);
  // waits opened in this period first; the ones open since an earlier day
  // are folded under one line (they are still open, only older)
  const waitLi = (w) => `<li data-session="${esc(w.session)}"><span class="w-src">${esc(SOURCE_KO[w.source] || w.source)}</span> <b>${esc(w.session)}</b> <span class="muted">${esc(span(m.until - w.t))} 전부터</span><div class="w-title">${esc(trunc(w.title, 90))}</div></li>`;
  const recent = m.openWaits.filter((w) => w.t >= m.since).reverse();
  const older = m.openWaits.filter((w) => w.t < m.since);
  $("#waits-list").innerHTML = (recent.map(waitLi).join("") || `<li class="muted">이 기간에 열린 기다림이 없습니다.</li>`)
    + (older.length ? `<li class="older"><details><summary>이전부터 열린 기다림 ${older.length}건</summary><ol>${older.map(waitLi).join("")}</ol></details></li>` : "");
  const notice = $("#notice");
  notice.hidden = !(st.notes && st.notes.length);
  notice.textContent = (st.notes || []).join(" · ");
}

async function refresh() {
  st.drawn = false;
  try {
    await load();
    draw();
  } catch (e) {
    $("#notice").hidden = false;
    $("#notice").textContent = `읽지 못했습니다: ${e.message}`;
  }
  document.documentElement.dataset.booted = "1";
}

document.addEventListener("change", (e) => {
  const rel = e.target && e.target.dataset && e.target.dataset.rel;
  if (!rel) return;
  if (e.target.checked) st.rels.add(rel); else st.rels.delete(rel);
  try { localStorage.setItem(STORE, JSON.stringify({ rels: [...st.rels] })); } catch { /* storage off */ }
  if (st.data) draw();
});
$("#reload").addEventListener("click", () => { refresh(); });
let resizing = null;
window.addEventListener("resize", () => {
  clearTimeout(resizing);
  resizing = setTimeout(() => { if (st.data) draw(); }, 200);
});

window.attnPath = { st, buildModel, episodes, classify, laneStates, dayWindow,
  BUSY_GAP, EPISODE_GAP, MAX_BRANCHES, DEFAULT_RELS };
refresh();
