/* The notification history, run against a stub daemon (claunch-l978l).

   A card in the corner used to be the only record of what the page said, and
   the restart gate's card could not be put away without answering it. The
   history keeps every notice and every gate request this browser saw, and the
   panel behind the rail's bell shows them again.

   What is checked here: notify() writes a history row; the restart card has a
   Hide press that takes the card down without posting anything, and the poll
   does not put it back; the request stays in the bell's count and in the
   panel's waiting list with its buttons, and Show card brings the card back;
   the panel's decisions post to the gate's own endpoints; a settled request
   gets the daemon's word for how it ended; a hidden id is forgotten once its
   request leaves the pending set; and all of it survives a reload through
   localStorage, while a page without storage still works. Time, storage and
   the network belong to the harness.

   QA requests (claunch-k7c32): a question a session files, or an answered
   one it rewrites (stale), puts up a card that opens the session and writes
   a history row naming it; each request is announced once per browser, the
   first poll of a fresh browser announces nothing, and the card goes when
   the request stops waiting.

   Opening from the history (claunch-x76l8): a row about a thread reply or a
   QA request keeps its target, and clicking the row opens that session on
   that thread or that question, as the card did, and leaves the panel open
   (claunch-0fdx7) so the next row can be opened from it too — the same for
   a waiting request's Open press. A row written before rows kept a target
   opens nothing. Every card carries ×, which puts it away without following
   it.

   An open panel hides the corner strip (claunch-k2khb): a notice that
   arrives while it is open is written to the history only and puts up no
   card, now or after the panel closes. Opening the panel puts every card
   away for good (claunch-paqfs): notices are dismissed and waiting requests
   hidden, so closing it brings none back; a request that came in while it
   was open is hidden on close, unless "Show card" put it back in the panel.

   The panel is a column of the layout on a desktop (claunch-w8q00): open, it
   narrows the session area, so a run's approve strip stays on screen beside
   it. A phone lays it over the page.

   Marks and the All / Kept filter (claunch-knuet; Kept was labelled Marked
   before claunch-v995u): ☆ on a history row marks
   it ★ without reading it or opening its target; Kept shows only those
   rows and All every row again; the filter and the marks survive a reload;
   Clear and the 100-row cap keep marked rows; Clear is only in the All view
   and the cap gives way rather than drop a marked row (claunch-knuet.1).
   Not read (claunch-v995u) shows only the unread rows; a row read there
   leaves the view, a filter stored as "marked" still opens on Kept.

   Marking a waiting request read (claunch-qqy2i): Mark read on a row of the
   panel's "Waiting on you" list takes the request off that heading's count
   and off the bell, and lists it under "Read, still open" with its buttons
   and countdown. Nothing is posted — the request stays pending on the daemon
   — and Mark unread counts it again. The flag survives a reload and reaches
   this browser's other tabs; a request that leaves the pending set is
   forgotten, so a later one the daemon gives the same id is unread again.

   Reminders (claunch-6scxn, claunch-gnlui): beside Hide sit three exclusive
   waits, 1h, 6h and 24h. A pick puts the card aside and brings it back once,
   that long after the press rather than after the request arrived; a second
   pick replaces the first, and a fired reminder is gone. A record the staged
   first cut saved is read as the one wait it was on. Every gate kind is put
   through the presses and its own poll (s490-rev: one kind reverting to the
   old Hide path used to leave this green). It is a state of its own — Hide
   clears a reminder, Show card ends one, and a reminder whose request
   settles is forgotten with it — and the one-second tick that carries it
   writes nothing while nothing is due, which is the cost contract
   claunch-qnq1c.

   A deleted request stays deleted on every browser of the daemon
   (claunch-nc3lk): × files `gate:<kind>:<id>` with `deleted: true` on the
   notice sync, and a browser that pressed nothing takes the card, the bell
   count and the history row down from that answer alone — the gap
   claunch-hdlfs left open, when the delete lived in one browser's
   localStorage and a second browser put the card back. The panel lists such
   a request under "Deleted, still waiting" with a Restore press that brings
   it back in that browser only (the daemon's flag goes one way), and a later
   delete wins over a restore. The local delete set is stamped and expires
   after a week, or past four hundred entries, oldest first. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web",
                         "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8").replace(/\r\n/g, "\n"); // CRLF on a Windows checkout
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8").replace(/\r\n/g, "\n");
const css = fs.readFileSync(path.join(STATIC, "style.css"), "utf8").replace(/\r\n/g, "\n");

/* build() runs once per case and cuts the same stretches out of the same
   source each time; a cut depends only on its two markers, so it is kept
   (claunch-lefli). */
const sliced = new Map();
function slice(from, to) {
  const key = from + "\u0000" + to;
  let hit = sliced.get(key);
  if (hit === undefined) { hit = cut(from, to); sliced.set(key, hit); }
  return hit;
}
function cut(from, to) {
  const a = src.indexOf(from);
  const b = src.indexOf(to, a + 1);
  if (a < 0 || b < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return src.slice(a, b);
}

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

const BASE = 1700000000000;

/* A world with layout (`build({layout: true})`) stacks one row per child, so
   a node's `top` is its index times this. The number is arbitrary; what the
   FLIP code reads is only that a node that changed place has a different
   top, and a node that did not has the same one. */
const LAYOUT_ROW_H = 48;

function memoryStorage() {
  const data = new Map();
  return {
    data,
    getItem: (k) => (data.has(k) ? data.get(k) : null),
    setItem: (k, v) => { data.set(k, String(v)); },
    removeItem: (k) => { data.delete(k); },
  };
}

/* ---- stub world ------------------------------------------------------- */
function build(opts) {
  const o = opts || {};

  function node(cls, text) {
    const n = {
      className: cls || "", textContent: text === undefined ? "" : text,
      title: "", children: [], parentNode: null, on: {},
      disabled: false, type: "",
      classList: {
        contains: (c) => n.className.split(" ").includes(c),
        toggle: (c, on) => {
          const has = n.classList.contains(c);
          if (on === undefined ? has : !on) {
            n.className = n.className.split(" ").filter((x) => x !== c).join(" ");
          } else if (!has) { n.className = `${n.className} ${c}`.trim(); }
        },
        add: (c) => n.classList.toggle(c, true),
        remove: (c) => n.classList.toggle(c, false),
      },
      appendChild: (c) => { c.parentNode = n; n.children.push(c); return c; },
      // The corner strip puts a new card on top (claunch-efpoi).
      insertBefore: (c, ref) => {
        const i = n.children.indexOf(ref);
        c.parentNode = n;
        if (i < 0) n.children.push(c); else n.children.splice(i, 0, c);
        return c;
      },
      get firstChild() { return n.children[0] || null; },
      removeChild: (c) => {
        const i = n.children.indexOf(c);
        if (i >= 0) n.children.splice(i, 1);
        c.parentNode = null;
      },
      addEventListener: (ev, fn) => { n.on[ev] = fn; },
      click: (ev) => n.on.click && n.on.click(ev || { stopPropagation() {} }),
      querySelector: (sel) => {
        const cls = sel.slice(1);
        const walk = (x) => {
          for (const c of x.children) {
            if (c.classList.contains(cls)) return c;
            const deep = walk(c);
            if (deep) return deep;
          }
          return null;
        };
        return walk(n);
      },
      isConnected: true,
      text: () => [n.textContent, ...n.children.map((c) => c.text())].join(" "),
    };
    // A world with layout (o.layout): every node has a box, stacked one row
    // per child under its parent's first row. That is all the FLIP code
    // reads — a top before the change and a top after it — so a card or a
    // row that moves is a number that moved, and one that does not is not.
    if (o.layout) {
      n.style = {};
      n.getBoundingClientRect = () => {
        const top = (x) => (x.parentNode
          ? top(x.parentNode) + x.parentNode.children.indexOf(x) * LAYOUT_ROW_H : 0);
        const at = top(n);
        return { top: at, bottom: at + LAYOUT_ROW_H, height: LAYOUT_ROW_H,
                 left: 0, right: 0, width: 100 };
      };
    }
    Object.defineProperty(n, "innerHTML", {
      get: () => "",
      set: () => { n.children.forEach((c) => { c.parentNode = null; }); n.children = []; },
    });
    return n;
  }

  const bell = node("notice-bell");
  bell.appendChild(node("notice-bell-count"));
  const nodes = {
    notices: node(),
    "daemon-info": node(),
    "notice-bell": bell,
    "notice-panel": node("hidden"),
    "notice-panel-body": node(),
    "notice-settings": node("hidden"),
    "notice-settings-body": node(),
  };

  const timers = [];
  let ticket = 0;
  const setTimeoutStub = (fn, ms) => { timers.push({ id: ++ticket, fn, ms }); return ticket; };
  const clearTimeoutStub = (id) => {
    const i = timers.findIndex((t) => t.id === id);
    if (i >= 0) timers.splice(i, 1);
  };

  const clock = { at: BASE };
  class FakeDate extends Date {
    constructor(...a) { super(...(a.length ? a : [clock.at])); }
    static now() { return clock.at; }
  }

  const apiCalls = [];
  const apiBodies = [];
  const gate = { restart: null, goto: [], reposync: [], nudges: [], meshjoin: [],
                 spawn: [], resume: [], kill: [], adopt: [], execute: [], hold: null };
  const apiStub = async (p, opts) => {
    apiCalls.push(p);
    if (opts && opts.body) apiBodies.push([p, JSON.parse(opts.body)]);
    const answer = (body) => ({ ok: true, json: async () => JSON.parse(JSON.stringify(body)) });
    if (p === "/api/cflow2/approve" || p === "/api/cflow2/select" ||
        p === "/api/cflow2/move/resolve" || p === "/api/cflow2/extend" ||
        p === "/api/cflow/approve") return answer({ ok: true });
    if (p === "/api/daemon/restart-request") return answer({ request: gate.restart });
    // The restart hold (claunch-uvm1o): its card's one button is a person's
    // restart; pressing it ends the hold.
    if (p === "/api/daemon/restart-hold") return answer({ hold: gate.hold });
    if (p === "/api/daemon/restart-hold/override") {
      gate.hold = null;
      return answer({ ok: true, restarting: true });
    }
    if (p === "/api/cflow/goto-requests") return answer({ requests: gate.goto });
    if (p === "/api/reposync/requests") return answer({ requests: gate.reposync });
    if (p === "/api/flow-nudges") return answer({ requests: gate.nudges });
    if (p === "/api/mesh-join-requests") return answer({ requests: gate.meshjoin });
    // The three session gates (claunch-6scxn's per-kind loop draws one card
    // of every kind, so these are answered even where no other block asks).
    if (p === "/api/spawn-requests") return answer({ requests: gate.spawn });
    if (p === "/api/resume-requests") return answer({ requests: gate.resume });
    if (p === "/api/kill-requests") return answer({ requests: gate.kill });
    if (p === "/api/adopt-requests") return answer({ requests: gate.adopt });
    if (p === "/api/execute-requests") return answer({ requests: gate.execute });
    if (p === "/api/daemon/restart-request/reject") {
      gate.restart = { ...gate.restart, status: "rejected" };
      return answer({ ok: true });
    }
    if (p === "/api/daemon/restart-request/extend") {
      gate.restart = { ...gate.restart, extensions: (gate.restart.extensions || 0) + 1 };
      return answer({ ok: true });
    }
    if (/\/(approve|deny|reject)$/.test(p)) return answer({ ok: true });
    if (p === "/api/notices/sync" && o.daemon) {
      if (o.daemon.down) throw new Error("offline");
      if (o.daemon.missing) return { ok: false, status: 404, json: async () => ({}) };
      return answer(o.daemon.sync(JSON.parse(opts.body)));
    }
    throw new Error(`unexpected api call ${p}`);
  };

  const storage = o.storage === undefined ? memoryStorage() : o.storage;
  const loc = { hash: "" };
  const layouts = {};   // session -> split layout, as setSessLayout left it
  // This page's clock minus the daemon's (claunch-l9znm.1) is declared with
  // the rail cache, outside the notices slice below, so its **own**
  // declaration is sliced in here: its initial value is part of what is
  // being checked — `0` is a reading the minimum can never rise above, so a
  // page whose clock runs ahead of its daemon's would keep it and age every
  // card by the whole difference, while `null` means "no reading yet".
  const skew = { value: o.railSkew };
  const code = "\n" +
    slice("/* This page's clock minus the daemon's, in seconds",
          "// Ownership is independent of whether") +
    // railOpenedSecs / railSkewOf feed the rows' `opened` (claunch-l9znm.1);
    // they sit with the rail cache, outside the notices slice below.
    "\n" + slice("/* A gate's `opened_at` (epoch seconds, the daemon's clock) as the history",
                  "/* The two polls each hand the channel the whole set") +
    "\n" + slice("function openSession(", "function bindSessionLinkClicks(") +
    // refreshNudgeGate asks jsonSame whether the nudge notes moved before it
    // redraws the run's card (claunch-1aayg.1.2). It sits with the batch
    // cache, far outside the notices slice, and the redraw is guarded by
    // `typeof jsonSame === "function"` — without it here the branch never
    // ran in this harness and no check could see it go missing.
    "\n" + slice("function jsonSame(", "function batchKeep(") +
    "\n" + slice("/* notices — the page's own voice",
          "pollTimer = setInterval(pollTick, DASHBOARD_POLL_MS);") +
    // commitRef / commitText (claunch-tb145): the gate's tips line uses them.
    "\n" + slice("/* A commit hash drawn as a link", "function wsWorktreeList(") +
    // The page-wide Escape and `storage` listeners of the panel
    // (claunch-efpoi.1) sit with the other top-level listeners, outside the
    // notices section; they run here against a document and window of
    // their own, so the section above still sees no `document`.
    "\n;(function (document, window) {\n" +
    slice('document.addEventListener("keydown", (ev) => {\n  if (ev.key !== "Escape") return;\n',
          '$("refresh-all").addEventListener') +
    "\n})(__doc, __win);";
  const listeners = { document: {}, window: {} };
  // what window.confirm / window.prompt answer, and what they were asked
  const dialogs = { confirm: true, prompt: "", asked: [] };
  const target = (on) => ({ addEventListener: (ev, fn) => { on[ev] = fn; } });
  const noop = () => {};
  const api = new Function(
    "$", "el", "setTimeout", "clearTimeout", "Date", "api", "location",
    "localStorage", "daemonHealth",
    "renderRelayBadge", "refreshProfiles", "refreshHarnesses", "refreshRoles",
    "refreshWorkspaces", "refreshSessions", "refreshMeshList", "refreshCflow",
    "refreshTermQueued", "reconnectNow", "route", "refreshNewWorktree",
    "refreshProjects", "ensureControlSocket", "refreshCflow2Rail",
    "refreshTermWindow", "refreshTermTimers",
    "sessLayoutFor", "setSessLayout", "talkShows", "BroadcastChannel",
    "confirm", "prompt",
    "__doc", "__win", "sessionsCache",
    code +
    // The page modelled here already had each kind's first answer, so a
    // request a read lists arrives after it and puts up its card
    // (claunch-0a5nk.1.1: the first answer's requests are kept quiet).
    (o.unprimed ? "" : "\nfor (const s of NOTICE_SOURCES) gateFirstLoadPrimed.add(s.id);") +
    "\nreturn {notify, refreshRestartGate, refreshGotoGate, refreshReposyncGate, runGateSync," +
    " refreshNudgeGate, refreshMeshJoinGate, refreshRestartHold, noticeGatePoll," +
    " refreshSpawnGate, refreshResumeGate, refreshKillGate, refreshAdoptGate, refreshExecuteGate," +
    " noticePanelToggle, noticeHistory, qaNoticeSync, threadNoticeSync, threadNoticeClear," +
    " threadNudgeSync," +
    " noticeSyncTick, noticeSync, noticeMarkRead, noticeTabs, gateIsHidden," +
    " killReapedNotify," +
    " NOTICE_SOURCES, gatePending, gateHistoryOpen, noticeSourceSet, noticePanelPaint," +
    " noticeSettingsToggle, noticeBellPaint, noticeSourceOf, noticeGateRefresh," +
    " noticeAgesPaint, gateHistorySettle, gateSeenAt, gateHistoryOpened," +
    " noticeCursorMove, noticeCursorJump, noticeCursorKeyOf, noticeCursorIndex, noticeStripCards, dismissNotice," +
    " noticePhoneRowPaint, noticePhoneRowHidden," +
    " gateRemind, gateRemindOf, gateRemindDown, gateRemindLabel, gateRemindClear," +
    " noticeRemindPaint, gateCardAside, NOTICE_REMIND_CHOICES, gateUnhide, gateHide," +
    " railSkewOf, noteRailReconnect, openedOnThisClock," +
    " get railSkew() { return railClockSkew; }," +
    // The rail poll is outside this slice, so a check that needs the page's
    // clock to differ from the daemon's sets the reading here, exactly as
    // refreshCflow2Rail does from an answer's `now`.
    " setRailSkew(v) { railClockSkew = v; }," +
    " noticeClocksPaint," +
    " noticeCardAdd, noticeFlipRead, noticeFlipMove, noticeNewerFirst," +
    " noticePanelTabSet, noticeCriteriaOf," +
    // The panel opens on In-order (claunch-u7mcb B), so every check that reads
    // the History or Waiting list asks for that tab first. This keeps those
    // checks about their list instead of about which tab an open lands on.
    " setPanelTab: (t) => noticePanelTabSet(t)," +
    // A delete shared by every browser of the daemon (claunch-nc3lk): the
    // record the daemon answers with, what this page does with it, and the
    // local set's expiry.
    " noticeSyncApply, gateIsDeleted, gateDelete, gateRestore," +
    " noticeDeletedPrune, gateDeletedAt," +
    " get gateDeletedRemote() { return [...gateDeletedRemote]; }," +
    " get gateDeletedIds() { return [...gateDeletedIds]; }," +
    " get gateRestoredIds() { return [...gateRestoredIds]; }," +
    " get noticePanelTab() { return noticePanelTab; }," +
    " mk: (cls, text) => el(\"div\", cls, text)," +
    " get cards() { return [...notices.keys()]; }};"
  )(
    (id) => nodes[id],
    (tag, cls, text) => node(cls, text),
    setTimeoutStub, clearTimeoutStub, FakeDate, apiStub, loc,
    storage, async () => null,
    noop, noop, noop, noop, noop, noop, noop, noop, noop, noop, noop, noop,
    noop, noop, noop, noop, noop,
    (name) => layouts[name] || { split: false, pane: "run" },
    (name, patch) => { layouts[name] = { ...(layouts[name] || { split: false, pane: "run" }), ...patch }; },
    (pane, what) => pane === what || pane === "both",
    // Node has a real BroadcastChannel; a world joins a tab hub only when
    // the test gives it one, so worlds never hear each other by accident.
    o.hub ? o.hub.Channel : undefined,
    (q) => { dialogs.asked.push(["confirm", q]); return dialogs.confirm; },
    (q) => { dialogs.asked.push(["prompt", q]); return dialogs.prompt; },
    target(listeners.document), target(listeners.window), [],
  );

  const all = (n, out) => { out.push(n); n.children.forEach((c) => all(c, out)); return out; };
  return {
    api, nodes, clock, gate, apiCalls, apiBodies, storage, loc, layouts, timers, listeners,
    dialogs,
    strip: () => nodes.notices.children,
    said: () => nodes.notices.children.map((c) => c.text()).join(" | "),
    panel: () => nodes["notice-panel-body"].text(),
    badge: () => bell.children[0].textContent,
    panelRows: () => nodes["notice-panel-body"].children.filter((c) => c.classList.contains("notice-row")),
    // The sub tab bar (claunch-slab3): which tab is open, and the number the
    // "Waiting on you" tab's badge shows (0 when the badge is left out).
    tabBar: () => nodes["notice-panel-body"].children.find((c) => c.classList.contains("notice-tabs")),
    tabOpen: () => {
      const bar = nodes["notice-panel-body"].children.find((c) => c.classList.contains("notice-tabs"));
      const on = bar && bar.children.find((c) => c.classList.contains("active"));
      return on ? on.textContent : null;
    },
    waitingBadge: () => {
      const bar = nodes["notice-panel-body"].children.find((c) => c.classList.contains("notice-tabs"));
      const badge = bar && bar.querySelector(".notice-tab-badge");
      return badge ? Number(badge.textContent) : 0;
    },
    press: (root, label) => all(root, []).find((n) => n.textContent === label),
  };
}

/* The daemon's notice store (daemon/notice_sync.py), its rules only:
   dismissed and deleted each go one way, a read change made against an older
   base than the stored read is refused and the stored record comes back. */
function fakeNoticeDaemon() {
  const d = { epoch: "e1", seq: 0, records: new Map(), bodies: [], down: false, missing: false };
  d.sync = (body) => {
    d.bodies.push(body);
    const conflicts = [];
    for (const ch of body.changes || []) {
      const rec = d.records.get(ch.id) ||
        { id: ch.id, read: null, read_seq: 0, dismissed: false, deleted: false, seq: 0 };
      let moved = false;
      let readMoved = false;
      if (ch.dismissed && !rec.dismissed) { rec.dismissed = true; moved = true; }
      if (ch.deleted && !rec.deleted) { rec.deleted = true; moved = true; }
      if ("read" in ch && rec.read !== ch.read) {
        if (rec.read !== null && rec.read_seq > (ch.base || 0)) conflicts.push({ ...rec });
        else { rec.read = ch.read; moved = readMoved = true; }
      }
      if (!moved) continue;
      d.seq += 1;
      if (readMoved) rec.read_seq = d.seq;
      rec.seq = d.seq;
      d.records.set(ch.id, rec);
    }
    const since = body.epoch === d.epoch ? body.since : 0;
    const changes = [...d.records.values()].filter((r) => r.seq > since)
      .sort((a, b) => a.seq - b.seq).map((r) => ({ ...r }));
    return { epoch: d.epoch, seq: d.seq, changes, conflicts };
  };
  return d;
}

/* The tabs of one browser (claunch-j6lg0): a BroadcastChannel stand-in that
   hands a message to every other channel of the same name, the way the real
   one does (later, so a tab never hears itself). `sent` keeps every post. */
function tabHub() {
  const hub = { members: [], sent: [], queue: [] };
  hub.Channel = class {
    constructor(name) { this.name = name; this.onmessage = null; hub.members.push(this); }
    postMessage(data) {
      const copy = JSON.parse(JSON.stringify(data));
      hub.sent.push(copy);
      for (const m of hub.members) {
        if (m !== this && m.name === this.name) hub.queue.push(() => m.onmessage && m.onmessage({ data: copy }));
      }
    }
  };
  hub.flush = async () => {
    while (hub.queue.length) hub.queue.shift()();
    await new Promise((r) => setImmediate(r));
    while (hub.queue.length) hub.queue.shift()();
  };
  return hub;
}

function restartRec(rec) {
  return { id: "r1", session: "s9", reason: "serve master 1234abcd",
           requested_at: new Date(BASE).toISOString(),
           deadline: new Date(BASE + 300000).toISOString(),
           status: "pending", extensions: 0, ...(rec || {}) };
}

function gotoRec(rec) {
  return { id: "g1", session: "lead", target_session: "w1", from: "work",
           step: "rebase", reason: "parked wrong", status: "pending",
           deadline: new Date(BASE + 240000).toISOString(), ...(rec || {}) };
}

(async () => {
  /* --- notify() keeps what it said ------------------------------------- */
  {
    const w = build();
    w.api.notify("daemon back", "the same daemon answered again", { key: "daemon-link" });
    check("a notice writes a history row",
          w.api.noticeHistory.length === 1 && w.api.noticeHistory[0].title === "daemon back",
          w.api.noticeHistory);
    check("and the row is stored in this browser",
          /daemon back/.test(w.storage.getItem("claunch.noticeHistory") || ""),
          [...w.storage.data.keys()]);
    check("an unread row lights the bell", w.nodes["notice-bell"].classList.contains("unread"),
          w.nodes["notice-bell"].className);
    w.api.noticePanelToggle(true);
    check("opening the panel shows it", /daemon back/.test(w.panel()), w.panel());
    check("opening it does not read it (claunch-x76l8)",
          w.nodes["notice-bell"].classList.contains("unread") && w.badge() === "1",
          [w.nodes["notice-bell"].className, w.badge()]);
    check("while it is open the strip is hidden (claunch-k2khb)",
          w.nodes.notices.classList.contains("panel-open"), w.nodes.notices.className);
    w.api.noticePanelToggle(false);
    check("and shown again once it closes", !w.nodes.notices.classList.contains("panel-open"),
          w.nodes.notices.className);
  }

  /* --- an open panel takes the notice, no card (claunch-k2khb) ---------- */
  {
    const w = build();
    w.api.notify("before", "a", { key: "k0", sticky: true });
    w.api.noticePanelToggle(true);
    check("opening the panel puts the card up before it away (claunch-paqfs)",
          w.strip().length === 0 && w.api.cards.length === 0, w.said());
    check("its row stays in the history, unread",
          w.api.noticeHistory.some((e) => e.title === "before" && e.read === false), w.api.noticeHistory);
    const node = w.api.notify("while open", "b", { key: "k1", sticky: true });
    check("a notice while the panel is open puts up no card",
          node === null && w.strip().length === 0, w.said());
    check("it is still written to the history and shown in the panel",
          w.api.noticeHistory[0].title === "while open" && /while open/.test(w.panel()),
          w.panel());
    check("and still counts as unread", w.badge() === "2", w.badge());
    w.api.noticePanelToggle(false);
    check("closing the panel brings no card back, before or while open",
          w.strip().length === 0, w.said());
    w.api.notify("after", "c", { key: "k2", sticky: true });
    check("a notice after it closes puts up a card again", /after/.test(w.said()), w.said());
  }

  /* --- read marks (claunch-x76l8) -------------------------------------- */
  {
    const w = build();
    w.api.notify("one", "a", { key: "k1", sticky: true });
    w.api.notify("two", "b", { key: "k2", sticky: true });
    w.api.notify("three", "c", { key: "k3", sticky: true });
    check("each new row is unread and counted", w.badge() === "3" &&
            w.api.noticeHistory.every((e) => e.read === false), [w.badge(), w.api.noticeHistory]);
    w.strip().find((c) => /one/.test(c.text())).click();
    check("clicking a floating card marks its row read",
          w.api.noticeHistory.find((e) => e.title === "one").read === true && w.badge() === "2",
          [w.badge(), w.api.noticeHistory]);
    w.press(w.strip().find((c) => /two/.test(c.text())), "×").click();
    check("× does not read it", w.api.noticeHistory.find((e) => e.title === "two").read === false &&
            w.badge() === "2", w.badge());
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("history");
    const rowOf = (t) => w.panelRows().find((r) => r.querySelector(".notice-title").textContent === t);
    check("an unread row is marked so", rowOf("two").classList.contains("unread") &&
            rowOf("one").classList.contains("read"), [rowOf("two").className, rowOf("one").className]);
    rowOf("two").click();
    check("clicking a history row marks it read",
          w.api.noticeHistory.find((e) => e.title === "two").read === true && w.badge() === "1",
          w.badge());
    // The row is drawn again when its own read flag moves (noticeRowShape is
    // part of its key), so the press is looked up on the current row and
    // reported as a check rather than crashing the harness if it is missing.
    const unmark = w.press(rowOf("two"), "Mark unread");
    check("a read row offers Mark unread", !!unmark, rowOf("two").text());
    if (unmark) unmark.click();
    check("Mark unread counts it again",
          w.api.noticeHistory.find((e) => e.title === "two").read === false && w.badge() === "2" &&
            rowOf("two").classList.contains("unread"), w.badge());
    check("and stays in this browser",
          JSON.parse(w.storage.getItem("claunch.noticeHistory")).find((e) => e.title === "two").read === false);
    const markRead = w.press(rowOf("three"), "Mark read");
    check("an unread row offers Mark read", !!markRead, rowOf("three").text());
    if (markRead) markRead.click();
    check("Mark read on a row reads only it", w.badge() === "1" &&
            w.api.noticeHistory.find((e) => e.title === "three").read === true, w.badge());
    w.press(w.nodes["notice-panel-body"], "Mark all read").click();
    check("Mark all read empties the count", w.badge() === "" &&
            w.api.noticeHistory.every((e) => e.read), [w.badge(), w.api.noticeHistory]);
    check("and leaves nothing to mark", !w.press(w.nodes["notice-panel-body"], "Mark all read"), w.panel());
  }

  /* --- routine notices (claunch-ewk3x) --------------------------------- */
  /* The reviewer reap repeats whenever a workflow ends one and needs no
     answer: its card is short-lived and its history row is born read, so the
     bell never turns a night of them into a backlog. The ordinary notice's
     own timing and unread row are checked beside it so the routine flag is
     what made the difference. */
  {
    const w = build();
    w.api.killReapedNotify([]);   // a browser's first poll only remembers
    check("a fresh browser says nothing about reaps already on the board",
          w.strip().length === 0 && w.timers.length === 0, w.said());
    w.api.killReapedNotify([
      { id: "k1", status: "reaped", session: "s9", target: "s9-rev", reason: "settle-reap" },
    ]);
    const row = w.api.noticeHistory[0];
    check("a reaped reviewer still gets its card",
          row && row.title === "reviewer ended by its workflow: s9-rev", row && row.title);
    check("its history row is born read, so the bell does not count it",
          row.read === true && w.badge() === "", [row.read, w.badge()]);
    check("and its card leaves after 5 s",
          w.timers.length === 1 && w.timers[0].ms === 5000, w.timers);
    w.timers[0].fn();
    check("the card is gone after that timer", w.strip().length === 0, w.said());

    w.api.notify("ordinary", "x", { key: "k9" });
    const ordinary = w.api.noticeHistory.find((e) => e.title === "ordinary");
    check("an ordinary notice stays 8 s and stays unread",
          w.timers.length === 1 && w.timers[0].ms === 8000 && ordinary.read === false && w.badge() === "1",
          [w.timers, ordinary.read, w.badge()]);

    // The copy confirmation (claunch-ewk3x.1): routine AND an explicit 1500 ms,
    // so the short card is kept and only the unread row goes away.
    w.api.notify("Copied session name", "s1", { key: "term-title-copy", ms: 1500, routine: true });
    const copied = w.api.noticeHistory.find((e) => e.title === "Copied session name");
    check("a routine notice keeps its explicit ms and is born read",
          w.timers[w.timers.length - 1].ms === 1500 && copied.read === true && w.badge() === "1",
          [w.timers, copied.read, w.badge()]);
  }

  /* --- the session link inside a history row (claunch-49fvl) ----------- */
  {
    const w = build();
    w.api.notify("s2 asks", "why", { key: "k1", sticky: true, session: "s2" });
    w.api.notify("no session", "a plain notice", { key: "k2", sticky: true });
    w.api.noticePanelToggle(true);
    const row = () => w.panelRows().find((r) => r.querySelector(".notice-title").textContent === "s2 asks");
    const entry = (t) => w.api.noticeHistory.find((e) => e.title === t);
    check("a row with a session starts unread",
          entry("s2 asks").read === false && w.badge() === "2", [w.api.noticeHistory, w.badge()]);
    w.press(row(), "s2").click();
    check("its session link moves to that session and marks the row read",
          w.loc.hash === "#/s/s2" && entry("s2 asks").read === true && w.badge() === "1",
          [w.loc.hash, w.api.noticeHistory, w.badge()]);
    check("and reads only that row", entry("no session").read === false, w.api.noticeHistory);
  }
  {
    const storage = memoryStorage();
    storage.setItem("claunch.noticeSeen", JSON.stringify(BASE));
    storage.setItem("claunch.noticeHistory", JSON.stringify([
      { id: "h2", at: BASE + 10, title: "after", sub: "", kind: "" },
      { id: "h1", at: BASE - 10, title: "before", sub: "", kind: "" }]));
    const w = build({ storage });
    check("a row saved before read marks is read if the panel was opened after it",
          w.api.noticeHistory.find((e) => e.id === "h1").read === true &&
            w.api.noticeHistory.find((e) => e.id === "h2").read === false, w.api.noticeHistory);
  }

  /* --- marks and the All / Kept filter (claunch-knuet) ----------------- */
  {
    const w = build();
    let opened = 0;
    w.api.notify("one", "a", { key: "k1", sticky: true });
    w.api.notify("two", "b", { key: "k2", sticky: true, session: "s1",
                               target: { thread: "th-1" }, open: () => { opened += 1; } });
    w.api.notify("three", "c", { key: "k3", sticky: true });
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("history");
    const rowOf = (t) => w.panelRows().find((r) => r.querySelector(".notice-title").textContent === t);
    const entry = (t) => w.api.noticeHistory.find((e) => e.title === t);
    const head = () => w.nodes["notice-panel-body"].children
      .find((c) => c.classList.contains("notice-panel-section-row"));
    check("the filter starts at All", w.press(head(), "All").classList.contains("active") &&
            !w.press(head(), "Kept").classList.contains("active") &&
            !w.press(head(), "Not read").classList.contains("active") &&
            !w.press(head(), "Marked"), head().text());
    check("each row has an unmarked ☆", w.panelRows().every((r) => r.querySelector(".notice-star").textContent === "☆"),
          w.panel());
    w.press(rowOf("two"), "☆").click();
    check("☆ marks the row", entry("two").marked === true &&
            rowOf("two").querySelector(".notice-star").textContent === "★" &&
            rowOf("two").querySelector(".notice-star").classList.contains("on"), entry("two"));
    check("without reading it or opening it", entry("two").read === false && opened === 0 &&
            w.loc.hash === "" && w.badge() === "3", [entry("two"), opened, w.badge()]);
    check("and the mark is stored",
          JSON.parse(w.storage.getItem("claunch.noticeHistory")).find((e) => e.title === "two").marked === true);
    w.press(head(), "Kept").click();
    check("Kept shows only the marked rows",
          w.panelRows().length === 1 && rowOf("two") && /History \(1\)/.test(w.panel()) &&
            w.press(head(), "Kept").classList.contains("active"), w.panel());
    check("and the choice is stored", JSON.parse(w.storage.getItem("claunch.noticeFilter")) === "marked");
    check("Kept offers no Clear, which would forget rows it hides (claunch-knuet.1)",
          !w.press(head(), "Clear"), head().text());
    check("Mark all read there reads only what it shows", (() => {
      w.press(head(), "Mark all read").click();
      return entry("two").read === true && entry("one").read === false && w.badge() === "2";
    })(), [w.api.noticeHistory, w.badge()]);
    const second = build({ storage: w.storage });
    second.api.noticePanelToggle(true);
    second.api.setPanelTab("history");
    check("a reload keeps the filter and the mark",
          second.panelRows().length === 1 && /two/.test(second.panel()), second.panel());
    w.press(rowOf("two"), "★").click();
    check("★ unmarks it, and Kept says it is empty",
          entry("two").marked === false && w.panelRows().length === 0 &&
            /no row is kept/.test(w.panel()), w.panel());
    w.press(head(), "All").click();
    check("All shows every row again", w.panelRows().length === 3, w.panel());
    w.press(rowOf("three"), "☆").click();
    w.press(head(), "Clear").click();
    check("Clear keeps the marked row",
          w.api.noticeHistory.length === 1 && entry("three").marked === true, w.api.noticeHistory);
    check("and offers nothing more to clear", !w.press(head(), "Clear"), w.panel());
  }
  /* --- the Not read filter (claunch-v995u) ---------------------------- */
  {
    const w = build();
    w.api.notify("one", "a", { key: "k1", sticky: true });
    w.api.notify("two", "b", { key: "k2", sticky: true });
    w.api.notify("three", "c", { key: "k3", sticky: true });
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("history");
    const rowOf = (t) => w.panelRows().find((r) => r.querySelector(".notice-title").textContent === t);
    const entry = (t) => w.api.noticeHistory.find((e) => e.title === t);
    const head = () => w.nodes["notice-panel-body"].children
      .find((c) => c.classList.contains("notice-panel-section-row"));
    rowOf("one").click();
    w.press(rowOf("three"), "☆").click();
    check("Not read sits after Kept in the filter", (() => {
      const labels = head().children.find((c) => c.classList.contains("notice-filter"))
        .children.map((b) => b.textContent);
      return labels.join(",") === "All,Kept,Not read";
    })(), head().text());
    w.press(head(), "Not read").click();
    check("Not read shows only the unread rows",
          w.panelRows().length === 2 && rowOf("two") && rowOf("three") && !rowOf("one") &&
            /History \(2\)/.test(w.panel()) &&
            w.press(head(), "Not read").classList.contains("active"), w.panel());
    check("and the choice is stored", JSON.parse(w.storage.getItem("claunch.noticeFilter")) === "unread");
    check("Not read offers no Clear, which would forget rows it hides",
          !w.press(head(), "Clear"), head().text());
    w.press(rowOf("two"), "Mark read").click();
    check("a row read there leaves the view", entry("two").read === true &&
            w.panelRows().length === 1 && rowOf("three"), w.panel());
    const second = build({ storage: w.storage });
    second.api.noticePanelToggle(true);
    second.api.setPanelTab("history");
    check("a reload keeps the Not read filter",
          second.panelRows().length === 1 && /three/.test(second.panel()), second.panel());
    w.press(head(), "Mark all read").click();
    check("Mark all read empties it and it says so",
          entry("three").read === true && w.panelRows().length === 0 &&
            /every row has been read/.test(w.panel()) && w.badge() === "", [w.panel(), w.badge()]);
    w.press(head(), "All").click();
    check("All shows the read rows again", w.panelRows().length === 3, w.panel());
  }
  {
    /* A filter stored before the relabel ("marked") opens on Kept; an
       unknown value falls back to All. */
    const storage = build().storage;
    storage.setItem("claunch.noticeFilter", JSON.stringify("marked"));
    const w = build({ storage });
    w.api.notify("one", "a", { key: "k1" });
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("history");
    const head = () => w.nodes["notice-panel-body"].children
      .find((c) => c.classList.contains("notice-panel-section-row"));
    check("a stored \"marked\" filter opens on Kept",
          w.press(head(), "Kept").classList.contains("active"), head().text());
    storage.setItem("claunch.noticeFilter", JSON.stringify("bogus"));
    const v = build({ storage });
    v.api.noticePanelToggle(true);
    v.api.setPanelTab("history");
    const vhead = v.nodes["notice-panel-body"].children
      .find((c) => c.classList.contains("notice-panel-section-row"));
    check("an unknown stored filter falls back to All",
          v.press(vhead, "All").classList.contains("active"), vhead.text());
  }
  {
    const w = build();
    w.api.notify("kept", "", { key: "kept" });
    w.api.noticeHistory[0].marked = true;
    for (let i = 0; i < 120; i += 1) w.api.notify(`n${i}`, "", { key: `n${i}` });
    check("the 100-row cap drops unmarked rows first",
          w.api.noticeHistory.length === 100 && w.api.noticeHistory.some((e) => e.title === "kept") &&
            w.api.noticeHistory[0].title === "n119", w.api.noticeHistory.length);
  }
  {
    /* Every row marked: the cap gives way instead of a ★ row (claunch-knuet.1). */
    const w = build();
    for (let i = 0; i < 100; i += 1) {
      w.api.notify(`m${i}`, "", { key: `m${i}` });
      w.api.noticeHistory[0].marked = true;
    }
    w.api.notify("new1", "", { key: "new1" });
    check("over the cap with every older row marked, no marked row goes",
          w.api.noticeHistory.length === 101 && w.api.noticeHistory.filter((e) => e.marked).length === 100 &&
            w.api.noticeHistory[0].title === "new1", w.api.noticeHistory.length);
    w.api.notify("new2", "", { key: "new2" });
    check("the next row pushes out the unmarked one before it",
          w.api.noticeHistory.length === 101 && w.api.noticeHistory[0].title === "new2" &&
            !w.api.noticeHistory.some((e) => e.title === "new1"), w.api.noticeHistory.slice(0, 3));
    const second = build({ storage: w.storage });
    check("a reload keeps every marked row past the cap",
          second.api.noticeHistory.length === 101 &&
            second.api.noticeHistory.filter((e) => e.marked).length === 100,
          second.api.noticeHistory.length);
  }

  /* --- × puts a card away without following it (claunch-x76l8) --------- */
  {
    const w = build();
    let opened = 0;
    w.api.notify("s1 asks you", "which?", { key: "qa-x", sticky: true, session: "s1",
                                            open: () => { opened += 1; } });
    const x = w.press(w.nodes.notices, "×");
    check("a card carries ×", !!x && x.className === "notice-close", w.said());
    x.click();
    check("× takes the card down", w.strip().length === 0, w.said());
    check("without opening what it points at", opened === 0 && w.loc.hash === "", [opened, w.loc.hash]);
    check("and the history keeps it", w.api.noticeHistory.length === 1, w.api.noticeHistory);
  }

  /* --- the restart card can be hidden without answering ---------------- */
  {
    const w = build();
    w.gate.restart = restartRec();
    await w.api.refreshRestartGate();
    check("a pending restart draws its card", w.strip().length === 1, w.said());
    check("the bell counts the waiting request", w.badge() === "1", w.badge());
    const hide = w.press(w.nodes.notices, "Hide");
    check("the restart card offers Hide", !!hide, w.said());
    hide.click();
    check("Hide takes the card down", w.strip().length === 0, w.said());
    check("and posts nothing",
          w.apiCalls.every((p) => !/approve|reject|extend/.test(p)), w.apiCalls);
    await w.api.refreshRestartGate();
    check("the next poll does not put it back", w.strip().length === 0, w.said());
    check("the bell still counts it — its deadline is running",
          w.badge() === "1" && w.nodes["notice-bell"].classList.contains("has-hidden"),
          [w.badge(), w.nodes["notice-bell"].className]);

    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    check("the panel lists it as waiting, with the reason and the countdown",
          w.waitingBadge() === 1 && /restart requested/.test(w.panel()) &&
            /serve master 1234abcd/.test(w.panel()) && /auto-approves in 5:00/.test(w.panel()),
          w.panel());
    const body = w.nodes["notice-panel-body"];
    check("with the gate's own buttons",
          ["Approve", "+5 min", "Reject", "Show card"].every((l) => w.press(body, l)),
          w.panel());

    w.clock.at += 61000;
    await w.api.refreshRestartGate();
    // The panel is no longer rebuilt for the clock alone (claunch-n39r2):
    // the same answer leaves the body where it is, and the one-second tick
    // carries the countdown.
    check("a poll that returned the same answer leaves the panel alone",
          /auto-approves in 5:00/.test(w.panel()), w.panel());
    w.api.noticeClocksPaint();
    check("the panel's countdown moves on the one-second tick",
          /auto-approves in 3:59/.test(w.panel()),
          w.panel());

    w.press(w.nodes["notice-panel-body"], "Show card").click();
    await new Promise((r) => setImmediate(r));
    check("Show card puts the card back in the corner", w.strip().length === 1, w.said());
  }

  /* --- deciding from the panel ------------------------------------------ */
  {
    const w = build();
    w.gate.restart = restartRec();
    await w.api.refreshRestartGate();
    w.press(w.nodes.notices, "Hide").click();
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    w.press(w.nodes["notice-panel-body"], "+5 min").click();
    await new Promise((r) => setImmediate(r));
    check("+5 min in the panel posts the gate's extend",
          w.apiCalls.includes("/api/daemon/restart-request/extend"), w.apiCalls);
    check("and nothing settles", w.gate.restart.status === "pending", w.gate.restart);

    w.press(w.nodes["notice-panel-body"], "Reject").click();
    await new Promise((r) => setImmediate(r));
    await w.api.refreshRestartGate();
    check("Reject in the panel posts the gate's reject",
          w.apiCalls.includes("/api/daemon/restart-request/reject"), w.apiCalls);
    check("the waiting list empties", w.waitingBadge() === 0, w.panel());
    check("and the history row says how it ended",
          w.api.noticeHistory.some((e) => e.gate && e.gate.rid === "r1" && e.status === "rejected"),
          w.api.noticeHistory);
    check("the bell stops counting", w.badge() === "", w.badge());
    check("the settled id no longer silences a card",
          !/restart:r1/.test(w.storage.getItem("claunch.noticeHidden") || "[]"),
          w.storage.getItem("claunch.noticeHidden"));
  }

  /* --- a waiting request can be marked read (claunch-qqy2i) ------------- */
  {
    const storage = memoryStorage();
    const w = build({ storage });
    w.gate.restart = restartRec();
    w.gate.goto = [gotoRec()];
    await w.api.refreshRestartGate();
    await w.api.refreshGotoGate();
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    const body = w.nodes["notice-panel-body"];
    check("two requests wait and the panel counts both",
          w.waitingBadge() === 2 && w.badge() === "2", [w.panel(), w.badge()]);
    check("each waiting row carries Mark read", !!w.press(body, "Mark read"), w.panel());

    w.press(body, "Mark read").click();
    check("Mark read takes the request off the waiting count",
          w.waitingBadge() === 1, w.panel());
    check("and lists it under Read, still open",
          /Read, still open \(1\)/.test(w.panel()) && w.panelRows().length === 2, w.panel());
    check("with its countdown and its buttons still there",
          /auto-approves in 5:00/.test(w.panel()) && !!w.press(body, "Approve"), w.panel());
    check("the request itself is still open on the daemon and nothing was posted",
          w.gate.restart.status === "pending" &&
            w.apiCalls.every((p) => !/restart-request\/(approve|reject|extend)/.test(p)),
          w.apiCalls);
    check("the bell stops counting it", w.badge() === "1", w.badge());
    check("and this browser remembers which request was read",
          /restart:r1/.test(storage.getItem("claunch.noticeRead") || "[]"),
          storage.getItem("claunch.noticeRead"));

    w.press(body, "Mark unread").click();
    check("Mark unread counts it again",
          w.waitingBadge() === 2 && !/Read, still open/.test(w.panel()),
          w.panel());
    check("and the bell counts it again", w.badge() === "2", w.badge());

    w.press(body, "Mark read").click();
    const again = build({ storage });
    again.gate.restart = restartRec();
    again.gate.goto = [gotoRec()];
    await again.api.refreshRestartGate();
    await again.api.refreshGotoGate();
    again.api.noticePanelToggle(true);
    again.api.setPanelTab("waiting");
    check("a reload keeps the read request read",
          again.waitingBadge() === 1 &&
            /Read, still open \(1\)/.test(again.panel()), again.panel());
    check("and out of the bell", again.badge() === "1", again.badge());

    again.press(again.nodes["notice-panel-body"], "Mark read").click();
    check("with every request read the list says so",
          again.waitingBadge() === 0 &&
            /every waiting request has been read/.test(again.panel()) &&
            /Read, still open \(2\)/.test(again.panel()), again.panel());
    check("and the bell counts none", again.badge() === "", again.badge());

    again.gate.restart = null;                 // answered while nobody looked
    await again.api.refreshRestartGate();
    check("a request that left the pending set is forgotten by the read set",
          !/restart:r1/.test(storage.getItem("claunch.noticeRead") || "[]"),
          storage.getItem("claunch.noticeRead"));
    again.gate.restart = restartRec();         // the daemon gives the id again
    await again.api.refreshRestartGate();
    check("so a later request with the same id waits again",
          again.waitingBadge() === 1, again.panel());
  }

  /* --- a reload keeps the history and the hidden card ------------------- */
  {
    const storage = memoryStorage();
    const first = build({ storage });
    first.gate.restart = restartRec();
    await first.api.refreshRestartGate();
    first.press(first.nodes.notices, "Hide").click();

    const second = build({ storage });
    second.gate.restart = restartRec();
    await second.api.refreshRestartGate();
    check("after a reload the hidden card stays hidden", second.strip().length === 0,
          second.said());
    check("and the request is still counted", second.badge() === "1", second.badge());
    check("one history row per request, not one per page load",
          second.api.noticeHistory.filter((e) => e.gate && e.gate.rid === "r1").length === 1,
          second.api.noticeHistory);

    second.gate.restart = null;               // settled while nobody looked
    await second.api.refreshRestartGate();
    check("a request gone from the daemon is marked as no longer pending",
          second.api.noticeHistory.some((e) => e.gate && e.status === "no longer pending"),
          second.api.noticeHistory);
  }

  /* --- the goto and reposync cards hide the same way -------------------- */
  {
    const w = build();
    w.gate.goto = [gotoRec()];
    w.gate.reposync = [{ id: "p1", session: "s4", status: "pending",
                         deadline: new Date(BASE + 120000).toISOString(),
                         plan: { workspace: "claude-launcher", summary: "push master" } }];
    await w.api.refreshGotoGate();
    await w.api.refreshReposyncGate();
    check("both cards are drawn", w.strip().length === 2, w.said());
    check("the bell counts both", w.badge() === "2", w.badge());
    for (let i = 0; i < 2; i += 1) w.press(w.nodes.notices, "Hide").click();
    check("both hide", w.strip().length === 0, w.said());
    await w.api.refreshGotoGate();
    await w.api.refreshReposyncGate();
    check("and stay hidden on the next poll", w.strip().length === 0, w.said());
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    check("the panel lists both with their own words",
          /run move requested/.test(w.panel()) && /repository sync wants to push/.test(w.panel()) &&
            /expires \(as a refusal\)/.test(w.panel()),
          w.panel());
    w.press(w.nodes["notice-panel-body"], "Deny").click();
    await new Promise((r) => setImmediate(r));
    check("Deny in the panel posts the goto gate's deny",
          w.apiCalls.includes("/api/cflow/goto-requests/g1/deny"), w.apiCalls);
  }

  /* --- opening the panel hides the request cards too (claunch-paqfs) ---- */
  {
    const w = build();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    check("a request card is up", w.strip().length === 1, w.said());
    w.api.noticePanelToggle(true);
    await new Promise((r) => setImmediate(r));
    check("opening the panel hides it", w.strip().length === 0, w.said());
    check("the request is still counted", w.badge() === "1", w.badge());
    w.gate.reposync = [{ id: "p1", session: "s4", status: "pending",
                         deadline: new Date(BASE + 120000).toISOString(),
                         plan: { workspace: "claude-launcher", summary: "push master" } }];
    await w.api.refreshReposyncGate();
    w.api.noticePanelToggle(false);
    await new Promise((r) => setImmediate(r));
    check("closing it hides a request that came in while it was open",
          w.strip().length === 0, w.said());
    await w.api.refreshGotoGate();
    await w.api.refreshReposyncGate();
    check("and neither comes back on the next poll", w.strip().length === 0 && w.badge() === "2",
          [w.said(), w.badge()]);
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    w.press(w.panelRows().find((r) => /run move requested/.test(r.text())), "Show card").click();
    await new Promise((r) => setImmediate(r));
    w.api.noticePanelToggle(false);
    await new Promise((r) => setImmediate(r));
    await w.api.refreshGotoGate();
    check("a card put back with Show card while the panel is open stays up after it closes",
          w.strip().length === 1 && /run move requested/.test(w.said()), w.said());
  }

  /* --- QA requests become notices (claunch-k7c32) ---------------------- */
  {
    const ask = (id, title, extra) => ({ id, title, status: "open", revision: 1,
                                         answer_revision: null, ...(extra || {}) });
    const storage = memoryStorage();
    const w = build({ storage });
    const revealed = [];
    globalThis.QaPane = { reveal: (s, id) => revealed.push([s, id]) };
    w.api.qaNoticeSync({ s1: { unresolved: 1, waiting: [ask("qa-old", "what was asked before")] } });
    check("a fresh browser's first poll announces nothing", w.strip().length === 0, w.said());
    check("and remembers what it saw",
          /qa-old:open/.test(storage.getItem("claunch.qaNoticed") || ""), [...storage.data.keys()]);
    w.api.qaNoticeSync({ s1: { unresolved: 2, waiting: [ask("qa-old", "what was asked before"),
                                                         ask("qa-new", "which base branch?")] } });
    check("a new question puts up one card", w.strip().length === 1 && /s1 asks you/.test(w.said()) &&
            /which base branch\?/.test(w.said()), w.said());
    const row = w.api.noticeHistory[0];
    check("and writes a history row naming the session",
          row && row.title === "s1 asks you" && row.sub === "which base branch?" && row.session === "s1",
          row);
    check("and keeping the question it is about", row && row.target && row.target.qa === "qa-new", row);
    w.api.qaNoticeSync({ s1: { unresolved: 2, waiting: [ask("qa-old", "what was asked before"),
                                                         ask("qa-new", "which base branch? (edited)",
                                                             { revision: 2 })] } });
    check("editing a question nobody answered is not a second request",
          w.api.noticeHistory.length === 1, w.api.noticeHistory);
    w.strip()[0].click();
    check("clicking the card opens the session on that question",
          w.loc.hash === "#/s/s1" && JSON.stringify(revealed) === JSON.stringify([["s1", "qa-new"]]) &&
            w.layouts.s1 && w.layouts.s1.split === true && w.layouts.s1.pane === "qa",
          { hash: w.loc.hash, revealed, layout: w.layouts.s1 });
    check("and puts the card away", w.strip().length === 0, w.said());
    w.api.noticePanelToggle(true);
    check("the panel shows the row with the session", /s1 asks you/.test(w.panel()) &&
            /session/.test(w.panel()), w.panel());
    w.api.noticePanelToggle(false);

    w.loc.hash = "";
    revealed.length = 0;
    w.layouts.s1 = { split: true, pane: "threads" };
    w.api.noticePanelToggle(true);
    const qrow = w.panelRows().find((r) => /which base branch/.test(r.text()));
    check("the history row of a QA request can be opened",
          qrow && qrow.classList.contains("openable"), qrow && qrow.className);
    qrow.click();
    check("clicking it opens the session on that question",
          w.loc.hash === "#/s/s1" && JSON.stringify(revealed) === JSON.stringify([["s1", "qa-new"]]),
          { hash: w.loc.hash, revealed });
    check("over an open threads view the QA pane joins it", w.layouts.s1.pane === "both", w.layouts.s1);
    check("and leaves the panel open (claunch-0fdx7)",
          !w.nodes["notice-panel"].classList.contains("hidden"),
          w.nodes["notice-panel"].className);

    // The rest of this block reads the corner, where no card is drawn while
    // the panel is open: close it the way a person would.
    w.api.noticePanelToggle(false);
    check("the panel's × closes it", w.nodes["notice-panel"].classList.contains("hidden"),
          w.nodes["notice-panel"].className);
    w.api.qaNoticeSync({ s2: { unresolved: 1, waiting: [ask("qa-b", "pick one")] } });
    check("a card per request", w.strip().length === 1, w.said());
    w.api.qaNoticeSync({ s2: { unresolved: 0, waiting: [] } });
    check("an answered request takes its card down", w.strip().length === 0, w.said());
    check("the history keeps it", w.api.noticeHistory.some((e) => e.sub === "pick one"),
          w.api.noticeHistory);
    const stale = (rev, arev) => ({ s2: { unresolved: 1, waiting: [
      ask("qa-b", "pick one, again", { status: "stale", revision: rev, answer_revision: arev })] } });
    w.api.qaNoticeSync(stale(3, 2));
    check("a rewritten answered question asks again",
          w.strip().length === 1 && /s2 asks again/.test(w.said()), w.said());
    const n = w.api.noticeHistory.length;
    w.api.qaNoticeSync(stale(4, 2));
    check("further edits before the answer are the same request", w.api.noticeHistory.length === n,
          w.api.noticeHistory.length);

    const tab = build({ storage });
    tab.api.qaNoticeSync(stale(4, 2));
    check("another tab of the same browser does not announce it again",
          tab.strip().length === 0 && tab.api.noticeHistory.length === n, tab.said());
    delete globalThis.QaPane;
  }

  /* --- a muted thread's replies put up no card (claunch-1a6ol) ---------- */
  {
    const reply = (seq, thread, title, excerpt, notify) =>
      ({ seq, thread, title, excerpt, at: "t", ...(notify === undefined ? {} : { notify }) });
    const storage = memoryStorage();
    const w = build({ storage });
    globalThis.ThreadsPane = { focus: () => {} };
    w.api.threadNoticeSync({ s1: { open: 1, agent_seq: 1, replies: [reply(1, "th-q", "review", "seed")] } });
    w.api.threadNoticeSync({ s1: { open: 1, agent_seq: 3, replies: [
      reply(2, "th-q", "review", "quiet report", false), reply(3, "th-l", "loud", "loud report", true)] } });
    check("a reply the daemon marks notify:false puts up no card, the others do",
          w.strip().length === 1 && /loud report/.test(w.said()) && !/quiet report/.test(w.said()), w.said());
    check("and writes no history row", !w.api.noticeHistory.some((e) => e.sub === "quiet report"),
          w.api.noticeHistory);
    check("yet counts as announced", JSON.parse(storage.getItem("claunch.threadNoticed") || "{}").s1 === 3,
          [...storage.data.keys()]);
    w.api.threadNoticeSync({ s1: { open: 1, agent_seq: 4, replies: [
      reply(2, "th-q", "review", "quiet report", false), reply(4, "th-q", "review", "now loud", true)] } });
    check("once unmuted the next reply puts up a card and the muted one stays quiet",
          /now loud/.test(w.said()) && !/quiet report/.test(w.said()), w.said());
    delete globalThis.ThreadsPane;
  }

  /* --- thread replies become notices (claunch-gfv7l) -------------------- */
  {
    const reply = (seq, thread, title, excerpt) => ({ seq, thread, title, excerpt, at: "t" });
    const storage = memoryStorage();
    const w = build({ storage });
    const focused = [];
    globalThis.ThreadsPane = { focus: (s, t) => focused.push([s, t]) };
    w.api.threadNoticeSync({ s1: { open: 1, agent_seq: 4, replies: [reply(4, "th-a", "deploy", "old answer")] } });
    check("a fresh browser's first threads poll announces nothing", w.strip().length === 0, w.said());
    check("and remembers the last reply it saw",
          JSON.parse(storage.getItem("claunch.threadNoticed") || "{}").s1 === 4, [...storage.data.keys()]);
    w.api.threadNoticeSync({ s1: { open: 1, agent_seq: 4, replies: [reply(4, "th-a", "deploy", "old answer")] } });
    check("the same reply is not announced again", w.strip().length === 0, w.said());
    w.api.threadNoticeSync({ s1: { open: 2, agent_seq: 9, replies: [
      reply(4, "th-a", "deploy", "old answer"), reply(7, "th-a", "deploy", "use the blue one"),
      reply(9, "th-b", "flaky", "it was the clock")] } });
    check("each thread with a new reply puts up one card", w.strip().length === 2 &&
            /s1 replied in “deploy”/.test(w.said()) && /use the blue one/.test(w.said()) &&
            /s1 replied in “flaky”/.test(w.said()) && /it was the clock/.test(w.said()), w.said());
    const rows = w.api.noticeHistory.filter((e) => /replied in/.test(e.title));
    check("and each reply writes a history row naming the session",
          rows.length === 2 && rows.every((e) => e.session === "s1") &&
            rows.some((e) => e.sub === "it was the clock"), rows);
    w.api.threadNoticeSync({ s1: { open: 2, agent_seq: 10, replies: [
      reply(7, "th-a", "deploy", "use the blue one"), reply(9, "th-b", "flaky", "it was the clock"),
      reply(10, "th-a", "deploy", "and restart it")] } });
    check("a newer reply in the same thread replaces its card",
          w.strip().length === 2 && /and restart it/.test(w.said()) && !/use the blue one/.test(w.said()),
          w.said());
    check("while the history keeps both", w.api.noticeHistory.filter((e) => /deploy/.test(e.title)).length === 2,
          w.api.noticeHistory);
    const card = w.strip().find((c) => /and restart it/.test(c.text()));
    card.click();
    check("clicking the card opens the session on that thread",
          w.loc.hash === "#/s/s1" && JSON.stringify(focused) === JSON.stringify([["s1", "th-a"]]) &&
            w.layouts.s1 && w.layouts.s1.split === true && w.layouts.s1.pane === "threads",
          { hash: w.loc.hash, focused, layout: w.layouts.s1 });
    check("and puts that card away", w.strip().length === 1, w.said());
    w.api.threadNoticeClear("s1");
    check("showing the session's threads takes its remaining cards down", w.strip().length === 0, w.said());
    w.layouts.s2 = { split: true, pane: "qa" };
    w.api.threadNoticeSync({ s2: { open: 1, agent_seq: 12, replies: [reply(12, "th-c", "q", "see qa")] } });
    check("a session not seen before announces its replies once the list is kept",
          w.strip().length === 1 && /s2 replied/.test(w.said()), w.said());
    w.strip()[0].click();
    check("over an open QA pane the threads join it", w.layouts.s2.pane === "both", w.layouts.s2);

    focused.length = 0;
    w.loc.hash = "";
    w.api.noticePanelToggle(true);
    const trow = w.panelRows().find((r) => /it was the clock/.test(r.text()));
    check("the history row of a thread reply can be opened",
          trow && trow.classList.contains("openable"), trow && trow.className);
    trow.click();
    check("clicking it opens the session on that thread",
          w.loc.hash === "#/s/s1" && JSON.stringify(focused) === JSON.stringify([["s1", "th-b"]]),
          { hash: w.loc.hash, focused });
    check("and leaves the panel open (claunch-0fdx7)",
          !w.nodes["notice-panel"].classList.contains("hidden"),
          w.nodes["notice-panel"].className);

    const tab = build({ storage });
    tab.api.threadNoticeSync({ s1: { open: 2, agent_seq: 10, replies: [reply(10, "th-a", "deploy", "and restart it")] },
                               s2: { open: 1, agent_seq: 12, replies: [reply(12, "th-c", "q", "see qa")] } });
    check("another tab of the same browser does not announce them again",
          tab.strip().length === 0, tab.said());
    delete globalThis.ThreadsPane;
  }

  /* --- a nudge for an ask that keeps waiting (claunch-8aw16.2) ---------- */
  {
    const storage = memoryStorage();
    const w = build({ storage });
    const focused = [];
    globalThis.ThreadsPane = { focus: (s, t) => focused.push([s, t]) };
    const nudge = (seq, thread, title, count, excerpt) =>
      ({ seq, thread, title, count, excerpt, at: "t" });
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 2, replies: [],
                                   nudges: [nudge(2, "th-q", "gate", 1, "이대로 갈까요?")] } });
    check("a fresh browser's first poll announces no nudge", w.strip().length === 0, w.said());
    check("and remembers the count it saw",
          JSON.parse(storage.getItem("claunch.threadNudged") || "{}")["s1:th-q:2"] === 1,
          [...storage.data.keys()]);
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 2, replies: [],
                                   nudges: [nudge(2, "th-q", "gate", 2, "이대로 갈까요?")] } });
    check("the next nudge of the same ask puts up one card naming its count",
          w.strip().length === 1 && /아직 답을 기다립니다/.test(w.said()) &&
            /2번째 알림/.test(w.said()), w.said());
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 2, replies: [],
                                   nudges: [nudge(2, "th-q", "gate", 2, "이대로 갈까요?")] } });
    check("the same nudge is not announced again", w.strip().length === 1, w.said());
    const card = w.strip()[0];
    card.click();
    check("clicking the card opens the session on that thread",
          w.loc.hash === "#/s/s1" && JSON.stringify(focused) === JSON.stringify([["s1", "th-q"]]),
          { hash: w.loc.hash, focused });
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 2, replies: [], nudges: [] } });
    check("a stopped ask is no longer announced", w.api.noticeHistory.filter((e) => /기다립니다/.test(e.title)).length === 1,
          w.api.noticeHistory);
    // ...and its card comes down: an answered/withdrawn/stopped ask leaves
    // `nudges`, so the card that asked the person to look must not stay
    // (claunch-8aw16.2 review).
    check("and its card is taken down once the ask leaves the nudges",
          w.strip().length === 0, w.said());
    delete globalThis.ThreadsPane;
  }

  /* --- a failed nudge read does not take cards down (review) ------------ */
  {
    // The rail answers `nudges_error: true` when the nudge query fails, and
    // the sync is told so: an ask missing from a failed answer proves
    // nothing, and taking its card down would silence the question until
    // its next nudge (up to six hours).
    const storage = memoryStorage();
    const w = build({ storage });
    const nudge = { seq: 3, thread: "th-e", title: "E", count: 1, excerpt: "기다립니다", at: "t" };
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 3, replies: [], nudges: [nudge] } });
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 3, replies: [],
                                  nudges: [{ ...nudge, count: 2 }] } });
    check("a nudge card is standing before the failed read", w.strip().length === 1, w.said());
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 3, replies: [], nudges: [] } },
                          { nudgeSettled: false });
    check("a poll whose nudge read failed keeps the card",
          w.strip().length === 1, w.said());
    w.api.threadNudgeSync({ s1: { open: 1, agent_seq: 3, replies: [], nudges: [] } },
                          { nudgeSettled: true });
    check("a settled read with the ask gone still takes it down", w.strip().length === 0, w.said());
  }

  /* --- a row from before targets were kept opens nothing ---------------- */
  {
    const storage = memoryStorage();
    storage.setItem("claunch.noticeHistory", JSON.stringify([
      { id: "h1", at: BASE, title: "s1 replied in “old”", sub: "x", kind: "", session: "s1" }]));
    const w = build({ storage });
    w.api.noticePanelToggle(true);
    const old = w.panelRows()[0];
    check("an old row is shown", old && /replied in/.test(old.text()), w.panel());
    check("without the openable mark", old && !old.classList.contains("openable"), old && old.className);
    old.click();
    check("and a click on it goes nowhere", w.loc.hash === "" &&
            !w.nodes["notice-panel"].classList.contains("hidden"), w.loc.hash);
  }

  /* --- run gates (claunch-whm4e.1; urgent asks only before, claunch-x76l8.1) --
     The records are personGateRecords' (termcflow_check.js checks that
     builder against real rail rows): each carries the strip's presses. */
  {
    const w = build();
    const approve = (node, extra) => ({ label: "approve", cls: "approve",
      path: "/api/cflow2/approve",
      body: { cwd: "/w/s5", scope: "s5", node, decision: "approve", reason: "" }, ...(extra || {}) });
    const decline = (node) => ({ label: "decline", path: "/api/cflow2/approve",
      body: { cwd: "/w/s5", scope: "s5", node, decision: "decline", reason: "" } });
    const ask = (r) => ({ id: "ask2-aa", session: "s5", cwd: "/w/s5", scope: "s5",
      workflow: "improv-worker-v2", version: 2, kind: "ask", label: "landing-review",
      prompt: "land it?", presses: [approve("i7"), decline("i7")], ...(r || {}) });

    // the case that had no card at all: an ask without urgent, fallen to a person
    w.api.runGateSync([ask()], []);
    check("an ask without urgent that fell to a person draws its card",
          w.strip().length === 1 && /s5/.test(w.said()) && /landing-review/.test(w.said()) &&
            /land it\?/.test(w.said()) && /waits on your answer/.test(w.said()), w.said());
    check("the bell counts it as waiting", w.badge() === "1" &&
            w.nodes["notice-bell"].classList.contains("waiting"), [w.badge()]);
    const hist = w.api.noticeHistory.filter((e) => e.gate && e.gate.type === "ask");
    check("one history row, read, pending, naming the session",
          hist.length === 1 && hist[0].read === true && hist[0].status === "pending" &&
            hist[0].session === "s5", hist);
    w.api.runGateSync([ask()], []);
    check("the next poll keeps one card and one row",
          w.strip().length === 1 &&
            w.api.noticeHistory.filter((e) => e.gate && e.gate.type === "ask").length === 1,
          w.said());
    check("a plain ask's card is not drawn as urgent",
          !/urgent-ask/.test(w.strip()[0].className), w.strip()[0].className);

    w.press(w.nodes.notices, "approve").click();
    await new Promise((r) => setImmediate(r));
    const posted = w.apiBodies.find(([p]) => p === "/api/cflow2/approve");
    check("approve posts the strip's own body with the instance",
          posted && posted[1].node === "i7" && posted[1].decision === "approve" &&
            posted[1].cwd === "/w/s5" && posted[1].scope === "s5", w.apiBodies);
    check("and the card goes", w.strip().length === 0, w.said());

    w.api.runGateSync([], [{ id: "ask2-aa", status: "answered: approve by web" }]);
    check("the answered ask leaves the waiting count", w.badge() === "" &&
            !w.nodes["notice-bell"].classList.contains("waiting"), w.badge());
    check("and its history row says how it ended",
          w.api.noticeHistory.some((e) => e.gate && e.gate.type === "ask" &&
            e.status === "answered: approve by web"), w.api.noticeHistory);

    // an urgent ask keeps its look
    w.api.runGateSync([ask({ id: "ask2-ee", urgent: true })], []);
    check("an urgent ask's card keeps its urgent look",
          w.strip().length === 1 && /urgent-ask/.test(w.strip()[0].className),
          w.strip().map((c) => c.className));
  }
  {
    // the other gates: a user choice, a move request, a loop limit, a v1 approval
    const w = build();
    const recs = [
      { id: "v2|r1|round/end|choose", session: "s7", cwd: "/w/s7", scope: "s7", version: 2,
        kind: "choose", label: "round-end-choice", prompt: "end or continue?",
        presses: [{ label: "end", path: "/api/cflow2/select",
                    body: { cwd: "/w/s7", scope: "s7", node: "round/end", option: "end", reason: "" } }] },
      { id: "move|mv-1", session: "s8", cwd: "/w/s8", scope: "s8", version: 2,
        kind: "move", label: "rebase", prompt: "s8 asks to move the run to rebase",
        presses: [{ label: "Move to 'rebase'", cls: "approve", path: "/api/cflow2/move/resolve",
                    body: { cwd: "/w/s8", scope: "s8", decision: "approve", reason: "" } },
                  { label: "Refuse", path: "/api/cflow2/move/resolve",
                    body: { cwd: "/w/s8", scope: "s8", decision: "deny", reason: "" },
                    reason: "Refuse the move? optional" }] },
      { id: "v2|r9|round/loop|loop_limit", session: "s9", cwd: "/w/s9", scope: "s9", version: 2,
        kind: "loop_limit", label: "loop", prompt: "loop reached its max (5/5)",
        presses: [{ label: "Allow 5 more", cls: "approve", path: "/api/cflow2/extend",
                    body: { cwd: "/w/s9", scope: "s9", node: "round/loop", by: 5 } }] },
      { id: "v1|/w/s10|s10|r|gate|1|waiting_approval", session: "s10", cwd: "/w/s10",
        scope: "s10", version: 1, kind: "waiting_approval", label: "gate", workflow: "improv-worker",
        prompt: "approve the gate?",
        presses: [{ label: "Approve", cls: "approve", path: "/api/cflow/approve",
                    body: { cwd: "/w/s10", scope: "s10" } }] },
      { id: "v2|r11||halt", session: "s11", cwd: "/w/s11", scope: "s11", version: 2,
        kind: "halt", label: "monitor-x", prompt: "halted by monitor monitor-x", presses: [] },
    ];
    w.api.runGateSync(recs, []);
    check("every kind of gate draws a card", w.strip().length === 5 && w.badge() === "5",
          [w.said(), w.badge()]);
    check("each card says what it waits on",
          /waits on your pick: round-end-choice/.test(w.said()) &&
            /asks you to move its run: rebase/.test(w.said()) &&
            /reached a loop limit: loop/.test(w.said()) &&
            /waits on your approval: gate/.test(w.said()) &&
            /is halted: monitor-x/.test(w.said()) && /cflow v1/.test(w.said()), w.said());
    check("a gate with no press here says to open the session",
          /no press here/.test(w.said()), w.said());
    check("Refuse, whose reason is optional, is offered with an empty one",
          !!w.press(w.nodes.notices, "Refuse"), w.said());
    w.press(w.nodes.notices, "end").click();
    w.press(w.nodes.notices, "Move to 'rebase'").click();
    w.press(w.nodes.notices, "Approve").click();
    await new Promise((r) => setImmediate(r));
    const sent = (p) => w.apiBodies.filter(([q]) => q === p).map(([, b]) => b);
    check("a user choice posts the strip's select",
          sent("/api/cflow2/select").some((b) => b.option === "end" && b.node === "round/end"),
          w.apiBodies);
    check("a move request posts the strip's move/resolve",
          sent("/api/cflow2/move/resolve").some((b) => b.decision === "approve"), w.apiBodies);
    check("a v1 approval posts the v1 approve",
          sent("/api/cflow/approve").some((b) => b.scope === "s10"), w.apiBodies);
    w.api.runGateSync([], []);
    check("gates gone from the polls settle their rows as no longer pending",
          w.badge() === "" && w.api.noticeHistory.filter((e) => e.gate && e.gate.type === "ask")
            .every((e) => e.status === "no longer pending"), w.api.noticeHistory);
  }
  {
    // a card press is the strip's press: its confirm and its reason prompt
    // come first (claunch-whm4e.1 review: Stop / Move / v1 Approve end or
    // move the run; Refuse carries the reason typed)
    const w = build();
    const stop = { label: "Stop", path: "/api/cflow2/extend", ask: "Stop the run?",
                   body: { cwd: "/w/s9", scope: "s9", node: "round/loop", stop: true } };
    const refuse = { label: "Refuse", path: "/api/cflow2/move/resolve",
                     reason: "Refuse the move? optional",
                     body: { cwd: "/w/s8", scope: "s8", decision: "deny", reason: "" } };
    w.api.runGateSync([
      { id: "v2|r9|round/loop|loop_limit", session: "s9", cwd: "/w/s9", scope: "s9",
        version: 2, kind: "loop_limit", label: "loop", prompt: "loop max", presses: [stop] },
      { id: "move|mv-2", session: "s8", cwd: "/w/s8", scope: "s8", version: 2,
        kind: "move", label: "end", prompt: "move to end", presses: [refuse] },
    ], []);
    w.dialogs.confirm = false;
    w.press(w.nodes.notices, "Stop").click();
    await new Promise((r) => setImmediate(r));
    check("a press with an ask confirms first, and a no posts nothing",
          w.dialogs.asked.some(([k, q]) => k === "confirm" && q === "Stop the run?") &&
            !w.apiBodies.some(([p]) => p === "/api/cflow2/extend") && w.strip().length === 2,
          [w.dialogs.asked, w.apiBodies]);
    w.dialogs.confirm = true;
    w.press(w.nodes.notices, "Stop").click();
    await new Promise((r) => setImmediate(r));
    check("and a yes posts it",
          w.apiBodies.some(([p, b]) => p === "/api/cflow2/extend" && b.stop === true), w.apiBodies);
    w.dialogs.prompt = null;
    w.press(w.nodes.notices, "Refuse").click();
    await new Promise((r) => setImmediate(r));
    check("a cancelled reason prompt posts nothing",
          !w.apiBodies.some(([p]) => p === "/api/cflow2/move/resolve"), w.apiBodies);
    w.dialogs.prompt = "not now";
    w.press(w.nodes.notices, "Refuse").click();
    await new Promise((r) => setImmediate(r));
    check("Refuse sends the reason typed into the prompt",
          w.apiBodies.some(([p, b]) => p === "/api/cflow2/move/resolve" &&
            b.decision === "deny" && b.reason === "not now"), w.apiBodies);
  }
  {
    // Deletion removes the notification, with no answer or session open.
    const storage = memoryStorage();
    const w = build({ storage });
    const rec = { id: "ask2-delete", session: "killed-session", cwd: "/w/gone", scope: "gone",
      version: 2, kind: "ask", label: "coding-approval", prompt: "start?",
      presses: ["approve", "decline"].map(label => ({ label, path: "/api/cflow2/approve",
        body: { decision: label } })) };
    w.api.runGateSync([rec], []);
    const close = w.nodes.notices.querySelector(".notice-close");
    check("a gate card has a Delete notification button", !!close &&
      close.ariaLabel === "Delete notification", w.said());
    let stopped = false;
    if (close) close.click({ stopPropagation() { stopped = true; } });
    check("Delete stops the card's open click", stopped, stopped);
    check("Delete removes the card, history row and badge", w.strip().length === 0 &&
      !w.api.noticeHistory.some(e => e.gate && e.gate.rid === rec.id) && w.badge() === "",
      [w.said(), w.api.noticeHistory, w.badge()]);
    check("Delete neither posts an answer nor opens the session",
      w.apiBodies.length === 0 && !w.loc.hash, [w.apiBodies, w.loc.hash]);
    w.api.runGateSync([rec], []);
    w.api.noticePanelToggle(true);
    check("a repeated feed cannot restore a deleted waiting row", w.waitingBadge() === 0 &&
      !w.panelRows().some(r => /killed-session/.test(r.text())), w.panel());
    const reloaded = build({ storage });
    reloaded.api.runGateSync([rec], []);
    check("deletion survives a reload", reloaded.strip().length === 0 && reloaded.badge() === "" &&
      !reloaded.api.noticeHistory.some(e => e.gate && e.gate.rid === rec.id), reloaded.said());
    // Transient absence and reappearance must not erase the deletion.
    reloaded.api.runGateSync([], []);
    reloaded.api.runGateSync([rec, { ...rec, id: "ask2-new" }], []);
    check("only the deleted request is excluded", reloaded.strip().length === 1 &&
      reloaded.badge() === "1", [reloaded.said(), reloaded.badge()]);
    reloaded.api.noticePanelToggle(true);
    const row = reloaded.panelRows().find(r => /killed-session/.test(r.text()));
    const del = row && reloaded.press(row, "Delete");
    check("the panel offers Delete for a waiting notification", !!del, reloaded.panel());
    if (del) del.click();
    check("panel Delete removes the request without a response", reloaded.waitingBadge() === 0 &&
      reloaded.badge() === "" && reloaded.apiBodies.length === 0 && !reloaded.loc.hash,
      [reloaded.panel(), reloaded.apiBodies, reloaded.loc.hash]);
  }
  {
    // A delete is one decision every browser of this daemon shares
    // (claunch-nc3lk). The browser that presses it files the request under
    // `gate:<kind>:<id>`; every other browser on the same daemon takes its
    // card, bell and panel row down from the daemon's own answer, and the
    // panel offers the one press that brings the row back here.
    const daemon = fakeNoticeDaemon();
    const rec = { id: "ask2-shared", session: "s8", cwd: "/w/s8", scope: "s8", version: 2,
      kind: "ask", label: "coding-approval", prompt: "start?",
      presses: [{ label: "approve", path: "/api/cflow2/approve", body: { decision: "approve" } }] };
    const browsers = () => {
      const made = [build({ daemon }), build({ daemon })];
      for (const w of made) {
        w.api.qaNoticeSync({});
        w.api.threadNoticeSync({ s1: { open: 0, agent_seq: 1, replies: [] } });
        w.api.runGateSync([rec], []);
      }
      return made;
    };
    const [a, b] = browsers();
    check("both browsers of the daemon put up the gate card",
      a.strip().length === 1 && b.strip().length === 1, [a.said(), b.said()]);
    const close = a.nodes.notices.querySelector(".notice-close");
    if (close) close.click();
    check("the press is queued under the pair both browsers key the card by",
      a.api.noticeSync.out.has("gate:ask:ask2-shared"), [...a.api.noticeSync.out]);
    await a.api.noticeSyncTick();
    check("the delete reaches the daemon as a one-way flag",
      daemon.records.get("gate:ask:ask2-shared") &&
        daemon.records.get("gate:ask:ask2-shared").deleted === true,
      [...daemon.records].map(([k, v]) => [k, v]));
    check("the sending browser keeps its local copy as a second witness",
      a.api.gateDeletedIds.includes("ask:ask2-shared"), a.api.gateDeletedIds);
    check("and stops chasing a send the daemon confirmed",
      !a.api.noticeSync.out.has("gate:ask:ask2-shared"), [...a.api.noticeSync.out]);
    check("a delete never answers the gate",
      !a.apiCalls.some((p) => /approve|select|move\/resolve|extend/.test(p)) && !a.loc.hash,
      [a.apiCalls, a.loc.hash]);

    check("the other browser still shows the card until its own poll",
      b.strip().length === 1, b.said());
    await b.api.noticeSyncTick();
    check("the daemon's record takes the card down in the other browser",
      b.strip().length === 0 && b.badge() === "", [b.said(), b.badge()]);
    check("without this browser deleting anything itself",
      b.api.gateDeletedIds.length === 0 && b.api.gateRestoredIds.length === 0,
      [b.api.gateDeletedIds, b.api.gateRestoredIds]);
    check("the delete is read off the daemon, not guessed from an absence",
      b.api.gateDeletedRemote.includes("gate:ask:ask2-shared"), b.api.gateDeletedRemote);
    check("the other browser's history row goes too",
      !b.api.noticeHistory.some((e) => e.gate && e.gate.rid === rec.id), b.api.noticeHistory);

    b.api.noticePanelToggle(true);
    // The panel opens on History when nothing counts as waiting (every
    // request here is deleted); the section lives under the Waiting tab.
    b.api.noticePanelTabSet("waiting");
    b.api.noticePanelPaint();
    check("its panel lists the request as deleted, not as waiting",
      /Deleted, still waiting \(1\)/.test(b.panel()) && b.waitingBadge() === 0,
      [b.panel(), b.waitingBadge()]);
    const restore = b.press(b.nodes["notice-panel-body"], "Restore");
    check("the deleted row offers the one press that brings it back", !!restore, b.panel());
    if (restore) restore.click();
    check("Restore brings the request back in this browser alone",
      b.api.gateIsDeleted("ask", "ask2-shared") === false &&
        b.api.gateRestoredIds.includes("ask:ask2-shared") &&
        !b.api.gateDeletedRemote.includes("gate:ask:ask2-shared"),
      [b.api.gateDeletedIds, b.api.gateDeletedRemote, b.api.gateRestoredIds]);
    check("and the row is out of the deleted section now",
      !/Deleted, still waiting/.test(b.panel()), b.panel());
    // The daemon's flag is one way, so it keeps answering with `deleted` for
    // this request (a page whose epoch changed reads every record again). The
    // restore is this browser's standing override against exactly that.
    b.api.runGateSync([rec], []);
    b.api.noticeSyncApply([{ id: "gate:ask:ask2-shared", read: null, read_seq: 0,
      dismissed: false, deleted: true, seq: 99, at: "t" }]);
    check("a restored request stays back when the daemon says it again",
      b.api.gateIsDeleted("ask", "ask2-shared") === false && b.strip().length === 1,
      [b.api.gateDeletedRemote, b.said()]);
    check("the restored pair is remembered for the next load",
      JSON.parse(b.storage.getItem("claunch.noticeRestored")).includes("ask:ask2-shared"),
      b.storage.getItem("claunch.noticeRestored"));
    // Deleting it again is the newer press, so the restore must not outrank it.
    b.api.gateDelete("ask", "ask2-shared");
    check("deleting a restored request again wins over the restore",
      b.api.gateIsDeleted("ask", "ask2-shared") === true &&
        !b.api.gateRestoredIds.includes("ask:ask2-shared"),
      [b.api.gateRestoredIds, b.api.gateDeletedIds]);

    // The local set keeps the card away between polls, and has a life of its
    // own: past the TTL it is dropped. The daemon's record is what still
    // answers after that, so nothing comes back on this page either.
    const w = build();
    w.api.gateDelete("ask", "ask2-old");
    const stamped = w.api.gateDeletedAt.get("ask:ask2-old");
    check("a delete is stamped with when it was made", Number.isFinite(stamped), stamped);
    w.clock.at = stamped + 6 * 24 * 3600 * 1000;
    check("a delete younger than a week is kept", !w.api.noticeDeletedPrune() &&
      w.api.gateIsDeleted("ask", "ask2-old"), w.clock.at - stamped);
    w.clock.at = stamped + 8 * 24 * 3600 * 1000;
    check("a delete older than a week is forgotten",
      w.api.noticeDeletedPrune() && !w.api.gateIsDeleted("ask", "ask2-old"),
      w.clock.at - stamped);

    // What a browser on the previous release has stored is a bare array of
    // ids with no stamp. Reading it stamps them once, and that stamped copy
    // has to be written back — otherwise the next load reads the same array
    // and the age starts over, so the TTL never fires on an upgraded browser.
    const upgraded = memoryStorage();
    upgraded.setItem("claunch.noticeDeleted", JSON.stringify(["ask:ask2-legacy"]));
    const u1 = build({ storage: upgraded });
    const migrated = JSON.parse(upgraded.getItem("claunch.noticeDeleted"));
    check("an old bare-array delete set is rewritten with stamps at load",
      migrated && !Array.isArray(migrated) && typeof migrated["ask:ask2-legacy"] === "number",
      upgraded.getItem("claunch.noticeDeleted"));
    check("and the legacy id counts as deleted on that load",
      u1.api.gateIsDeleted("ask", "ask2-legacy") === true, u1.api.gateDeletedIds);
    const u2 = build({ storage: upgraded });
    u2.clock.at = BASE + 8 * 24 * 3600 * 1000;
    check("a legacy delete is forgotten once it is a week old, across loads",
      u2.api.noticeDeletedPrune() === true && !u2.api.gateIsDeleted("ask", "ask2-legacy"),
      [u2.clock.at - BASE, u2.api.gateDeletedAt]);
    check("and the expired id is gone from storage too",
      !("ask:ask2-legacy" in JSON.parse(upgraded.getItem("claunch.noticeDeleted"))),
      upgraded.getItem("claunch.noticeDeleted"));

    const capped = build();
    for (let i = 0; i < 405; i += 1) capped.api.gateDelete("ask", `ask2-${i}`);
    capped.api.noticeDeletedPrune();
    check("the local set stops at its cap, dropping the oldest first",
      capped.api.gateDeletedAt.size === 400 &&
        !capped.api.gateIsDeleted("ask", "ask2-0") &&
        capped.api.gateIsDeleted("ask", "ask2-404"), capped.api.gateDeletedAt.size);
  }
  {
    // a press whose answer needs text opens an input box on the card
    // (claunch-9wghc): Send stays off until text is typed, Cancel posts nothing
    const w = build();
    const p = (name, extra) => ({ label: name, path: "/api/cflow2/approve",
      body: { cwd: "/w/s8", scope: "s8", node: "i1", decision: name, reason: "" }, ...(extra || {}) });
    const rec = { id: "ask2-in", session: "s8", cwd: "/w/s8", scope: "s8", version: 2,
      kind: "ask", label: "workspace-gate", prompt: "where?",
      presses: [p("here"), p("new-worktree", { reasonRequired: true, reason: "where?\n\npath:",
                                               inputLabel: "repository path" })] };
    w.api.runGateSync([rec], []);
    const btn = w.press(w.nodes.notices, "new-worktree");
    check("a required-input press is offered on the card", !!btn && !/not offered/.test(w.said()),
          w.said());
    const tick = () => new Promise((r) => setTimeout(r, 0));
    if (btn) btn.click();
    await tick();
    let box = w.nodes.notices.querySelector(".run-gate-input");
    const send = box && box.querySelector(".run-gate-input-send");
    const field = box && box.querySelector(".run-gate-input-field");
    check("the press opens an input box with Send disabled",
          !!box && !!field && !!send && send.disabled === true &&
            /repository path/.test(box.text ? box.text() : JSON.stringify(box.children.map((c) => c.textContent))),
          box && box.children.map((c) => c.textContent));
    check("nothing is posted before the text", w.apiBodies.length === 0, w.apiBodies);
    if (box) box.querySelector(".run-gate-input-cancel").click();
    for (let k = 0; k < 5; k++) await tick();
    check("Cancel removes the box and posts nothing",
          !w.nodes.notices.querySelector(".run-gate-input") && w.apiBodies.length === 0,
          w.apiBodies);
    w.press(w.nodes.notices, "new-worktree").click();
    await tick();
    box = w.nodes.notices.querySelector(".run-gate-input");
    const f2 = box.querySelector(".run-gate-input-field");
    const s2 = box.querySelector(".run-gate-input-send");
    f2.value = "  ~/works/claunch ";
    f2.on.input && f2.on.input({});
    check("typing turns Send on", s2.disabled === false, s2.disabled);
    s2.click();
    for (let k = 0; k < 10; k++) await tick();
    const posted = w.apiBodies.find(([q]) => q === "/api/cflow2/approve");
    check("Send posts the answer with the typed text as its reason",
          !!posted && posted[1].decision === "new-worktree" &&
            posted[1].reason === "~/works/claunch", w.apiBodies);
  }
  {
    // an option declaring `input: optional` (claunch-wulwa): the same box,
    // Send is on while it is empty, and an empty Send posts an empty reason --
    // workspace-gate's new-worktree reads it as the current repository
    const w = build();
    const p = (name, extra) => ({ label: name, path: "/api/cflow2/approve",
      body: { cwd: "/w/s9", scope: "s9", node: "i1", decision: name, reason: "" }, ...(extra || {}) });
    const rec = { id: "ask2-opt", session: "s9", cwd: "/w/s9", scope: "s9", version: 2,
      kind: "ask", label: "workspace-gate", prompt: "where?",
      presses: [p("new-worktree", { inputOptional: true, reason: "where?\n\npath:",
                                    inputLabel: "repository path (empty: current)" })] };
    w.api.runGateSync([rec], []);
    const tick = () => new Promise((r) => setTimeout(r, 0));
    w.press(w.nodes.notices, "new-worktree").click();
    await tick();
    const box = w.nodes.notices.querySelector(".run-gate-input");
    const send = box && box.querySelector(".run-gate-input-send");
    check("an optional-input press opens the box with Send enabled",
          !!box && !!send && send.disabled === false, box && send && send.disabled);
    if (send) send.click();
    for (let k = 0; k < 10; k++) await tick();
    const posted = w.apiBodies.find(([q]) => q === "/api/cflow2/approve");
    check("an empty Send posts the answer with an empty reason",
          !!posted && posted[1].decision === "new-worktree" && posted[1].reason === "", w.apiBodies);
  }
  {
    // an ask whose reframe needs text: every option is offered on the card
    const w = build();
    const p = (name, extra) => ({ label: name, path: "/api/cflow2/approve",
      body: { cwd: "/w/s6", scope: "s6", node: "i1", decision: name, reason: "" }, ...(extra || {}) });
    const rec = { id: "ask2-cc", session: "s6", cwd: "/w/s6", scope: "s6", version: 2,
      kind: "ask", label: "plan", prompt: "which plan?",
      presses: [p("a"), p("b"), p("reframe", { reasonRequired: true, reason: "say why" })] };
    w.api.runGateSync([rec], []);
    check("a brief ask's card offers the options and reframe",
          w.strip().length === 1 && !!w.press(w.nodes.notices, "a") &&
            !!w.press(w.nodes.notices, "reframe"), w.said());
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    check("the panel lists it as waiting with an Open press",
          w.waitingBadge() === 1 && !!w.press(w.nodes["notice-panel-body"], "Open"),
          w.panel());
    w.press(w.nodes["notice-panel-body"], "Open").click();
    check("Open goes to the session and leaves the panel open (claunch-0fdx7)",
          w.loc.hash === "#/s/s6" && !w.nodes["notice-panel"].classList.contains("hidden"),
          [w.loc.hash, w.nodes["notice-panel"].className]);
    w.api.runGateSync([rec], []);
    check("opening the panel hid it: off the corner and in the count (claunch-paqfs)",
          w.strip().length === 0 &&
            w.badge() === "1", [w.said(), w.badge()]);
    w.api.runGateSync([], []);
    check("a session gone from the rail settles it", w.badge() === "" &&
            w.api.noticeHistory.some((e) => e.gate && e.gate.rid === "ask2-cc" &&
              e.status === "no longer pending"), w.api.noticeHistory);
  }
  {
    // a nudge for a run whose gate has its own card: one card, one count,
    // and the driver's message on the run's card
    const w = build();
    w.api.runGateSync([{ id: "ask2-ff", session: "s3", cwd: "/w/s3", scope: "s3",
      version: 2, kind: "ask", label: "landing-review", prompt: "land it?",
      presses: [{ label: "request", path: "/api/cflow2/approve",
                  body: { cwd: "/w/s3", scope: "s3", node: "i3", decision: "request" } }] }], []);
    w.gate.nudges = [{ id: "n9", session: "s3", items: ["ask: landing-review"],
      message: "s15 abstained; request is recommended", status: "pending" }];
    await w.api.refreshNudgeGate();
    check("the covered nudge puts up no second card",
          w.strip().length === 1 && !/needs you/.test(w.said()), w.said());
    check("and the bell counts the gate once", w.badge() === "1", w.badge());
    check("and leaves nothing pending of its own",
          w.api.noticeHistory.every((e) => !e.gate || e.gate.type !== "nudge" ||
            e.status !== "pending") && w.api.gatePending.nudge.length === 0,
          w.api.noticeHistory);
    w.api.runGateSync(w.api.gatePending.ask.map((r) => ({ ...r })), []);
    check("the driver's message rides on the run's card",
          /s15 abstained; request is recommended/.test(w.said()), w.said());
    w.gate.nudges = [{ id: "n10", session: "s4", items: ["choose: end"],
      message: "pick end", status: "pending" }];
    await w.api.refreshNudgeGate();
    check("a nudge for a run with no card of its own still draws its card",
          /s4\s+needs you/.test(w.said()), w.said());
  }

  /* --- Open puts the card away on the way in (claunch-yjm0v) ------------ */
  {
    const w = build();
    const pending = () => ({ id: "n1", session: "s7", items: ["its end decision"],
      message: "the run waits on your pick", workflow: "improv-worker-v2",
      status: "pending" });
    w.gate.nudges = [pending()];
    await w.api.refreshNudgeGate();
    check("a pending nudge draws its card",
          w.strip().length === 1 && /s7\s+needs you/.test(w.said()), w.said());
    w.press(w.nodes.notices, "Open").click();
    check("Open opens the session AND puts the card away",
          w.loc.hash === "#/s/s7" && w.strip().length === 0 &&
            w.api.gateIsHidden("nudge", "n1"), [w.loc.hash, w.said()]);
    check("...without answering it: the bell still counts the wait",
          w.badge() === "1", w.badge());
    await w.api.refreshNudgeGate();
    check("and the next poll does not draw it again", w.strip().length === 0, w.said());
    w.api.noticePanelToggle(true);
    check("the panel keeps it, so nothing is lost by going in",
          w.waitingBadge() === 1, w.panel());
  }
  {
    // the card's own body is the same way in
    const w = build();
    w.gate.nudges = [{ id: "n2", session: "s8", items: ["a pick"],
      status: "pending" }];
    await w.api.refreshNudgeGate();
    w.strip()[0].click();
    check("a click on the nudge card opens the session and puts the card away",
          w.loc.hash === "#/s/s8" && w.strip().length === 0 &&
            w.api.gateIsHidden("nudge", "n2"), [w.loc.hash, w.said()]);
  }
  {
    // and the run gate's card, which has no Open button of its own
    const w = build();
    w.api.runGateSync([{ id: "ask2-dd", session: "s5", cwd: "/w/s5", scope: "s5",
      version: 2, kind: "ask", label: "coding-approval", prompt: "start coding?",
      urgent: true, presses: [{ label: "approve", path: "/api/cflow2/approve",
        body: { cwd: "/w/s5", scope: "s5", node: "i9", decision: "approve" } }] }], []);
    w.strip()[0].click();
    check("a click on the run gate's card opens the session and puts the card away",
          w.loc.hash === "#/s/s5" && w.strip().length === 0 &&
            w.api.gateIsHidden("ask", "ask2-dd"), [w.loc.hash, w.said()]);
    check("...still unanswered: the bell counts it and the panel lists it",
          w.badge() === "1", w.badge());
  }

  /* --- no storage is not an error --------------------------------------- */
  {
    const w = build({ storage: null });
    w.api.notify("copy not taken", "too large", {});
    w.gate.restart = restartRec();
    await w.api.refreshRestartGate();
    w.press(w.nodes.notices, "Hide").click();
    await w.api.refreshRestartGate();
    check("without storage the page still keeps the history in memory",
          w.api.noticeHistory.length === 2 && !/restart requested/.test(w.said()),
          [w.api.noticeHistory.length, w.said()]);
  }

  /* --- what one browser did with a card, the others learn (claunch-mfzlv) */
  {
    const ask = (id, title) => ({ id, title, status: "open", revision: 1, answer_revision: null });
    const reply = (seq, thread, title, excerpt) => ({ seq, thread, title, excerpt, at: "t" });
    const daemon = fakeNoticeDaemon();
    const browsers = () => {
      const made = [build({ daemon }), build({ daemon })];
      for (const w of made) {
        // Each browser has polled before, so the next request is announced.
        w.api.qaNoticeSync({});
        w.api.threadNoticeSync({ s1: { open: 0, agent_seq: 1, replies: [] } });
      }
      return made;
    };
    const tickAll = async (...ws) => { for (const w of ws) await w.api.noticeSyncTick(); };
    const rowOf = (w, sub) => w.api.noticeHistory.find((e) => e.sub === sub);
    globalThis.QaPane = { reveal: () => {} };
    globalThis.ThreadsPane = { focus: () => {} };

    const [a, b] = browsers();
    const one = { s1: { unresolved: 1, waiting: [ask("qa-1", "first question")] } };
    a.api.qaNoticeSync(one);
    b.api.qaNoticeSync(one);
    check("both browsers put up the card", a.strip().length === 1 && b.strip().length === 1,
          [a.said(), b.said()]);
    check("the card's row carries the event's sync id",
          rowOf(a, "first question").sync === "qa:qa-1:open" &&
            rowOf(b, "first question").sync === "qa:qa-1:open", rowOf(a, "first question"));
    a.strip()[0].click();
    await tickAll(a, b);
    check("a click in one browser sends dismissed and read",
          daemon.bodies.some((x) => (x.changes || []).some((c) => c.id === "qa:qa-1:open" &&
            c.dismissed === true && c.read === true)), daemon.bodies);
    check("the other browser's card goes down", b.strip().length === 0, b.said());
    check("and its row reads as read", rowOf(b, "first question").read === true, rowOf(b, "first question"));

    const two = { s1: { unresolved: 1, waiting: [ask("qa-2", "second question")] } };
    a.api.qaNoticeSync(two);
    b.api.qaNoticeSync(two);
    const close = a.strip()[0].children.find((c) => c.className === "notice-close");
    close.click();
    await tickAll(a, b);
    check("× in one browser takes the other's card down", b.strip().length === 0, b.said());
    check("without reading it there", rowOf(b, "second question").read === false &&
            rowOf(a, "second question").read === false, [rowOf(a, "second question"), rowOf(b, "second question")]);

    a.api.threadNoticeSync({ s1: { open: 1, agent_seq: 5, replies: [reply(5, "th-a", "deploy", "done")] } });
    b.api.threadNoticeSync({ s1: { open: 1, agent_seq: 5, replies: [reply(5, "th-a", "deploy", "done")] } });
    check("a thread reply's card is up in both", a.strip().length === 1 && b.strip().length === 1,
          [a.said(), b.said()]);
    a.api.threadNoticeClear("s1");
    await tickAll(a, b);
    check("the threads pane shown in one browser takes the other's card down",
          b.strip().length === 0, b.said());

    // A hidden tab left on a threads pane is not someone reading it: the
    // poll still takes its own card down, but tells no other browser.
    a.api.threadNoticeSync({ s1: { open: 1, agent_seq: 6, replies: [reply(6, "th-a", "deploy", "again")] } });
    b.api.threadNoticeSync({ s1: { open: 1, agent_seq: 6, replies: [reply(6, "th-a", "deploy", "again")] } });
    globalThis.document = { hidden: true };
    a.api.threadNoticeClear("s1");
    delete globalThis.document;
    await tickAll(a, b);
    check("a hidden browser's threads pane takes only its own card down",
          a.strip().length === 0 && b.strip().length === 1, [a.said(), b.said()]);
    if (b.strip()[0]) b.strip()[0].click();
    await tickAll(a, b);

    // A change made while this page's own request is in flight is sent with
    // the base that request's answer brought, so it is not refused against
    // this page's own write.
    const four = { s1: { unresolved: 1, waiting: [ask("qa-4", "fourth question")] } };
    a.api.qaNoticeSync(four);
    a.strip()[0].click();
    const flight = a.api.noticeSyncTick();
    a.api.noticeMarkRead([rowOf(a, "fourth question").id], false);
    await flight;
    await a.api.noticeSyncTick();
    check("Mark unread made during the page's own request is kept",
          daemon.records.get("qa:qa-4:open").read === false && rowOf(a, "fourth question").read === false,
          [daemon.records.get("qa:qa-4:open"), rowOf(a, "fourth question")]);

    const three = { s1: { unresolved: 1, waiting: [ask("qa-3", "third question")] } };
    a.api.qaNoticeSync(three);
    a.strip()[0].click();
    await tickAll(a, b);
    b.api.qaNoticeSync(three);
    check("a notice that reaches a browser after another dealt with it puts up no card",
          b.strip().length === 0, b.said());
    check("and is written to the history as read", rowOf(b, "third question") &&
            rowOf(b, "third question").read === true, rowOf(b, "third question"));

    // Mark unread in one browser reaches the other's row.
    a.api.noticeMarkRead([rowOf(a, "first question").id], false);
    await tickAll(a, b);
    check("Mark unread in one browser reaches the other",
          rowOf(b, "first question").read === false, rowOf(b, "first question"));

    // Conflict: c has not heard of the unread above and marks the row read
    // against an older base; the daemon's value stands and c takes it.
    const c = build({ daemon });
    c.api.qaNoticeSync({});
    c.api.noticeHistory.unshift({ id: "hc", at: BASE, title: "s1 asks you", sub: "first question",
                                  sync: "qa:qa-1:open", read: false });
    c.api.noticeSync.remote.set("qa:qa-1:open", { id: "qa:qa-1:open", read: true, read_seq: 1, seq: 1 });
    c.api.noticeSync.epoch = daemon.epoch;
    c.api.noticeSync.seq = daemon.seq;
    c.api.noticeMarkRead(["hc"], true);
    await c.api.noticeSyncTick();
    check("a read change against an older base is refused",
          daemon.records.get("qa:qa-1:open").read === false, daemon.records.get("qa:qa-1:open"));
    check("and the browser that sent it takes the daemon's value",
          c.api.noticeHistory.find((e) => e.id === "hc").read === false,
          c.api.noticeHistory.find((e) => e.id === "hc"));
    check("the refused change is not sent again", c.api.noticeSync.out.size === 0,
          [...c.api.noticeSync.out]);

    // Offline: what was queued goes out with the next request.
    daemon.down = true;
    a.api.noticeMarkRead([rowOf(a, "second question").id], true);
    await a.api.noticeSyncTick();
    check("a failed request keeps the change", a.api.noticeSync.out.has("qa:qa-2:open"),
          [...a.api.noticeSync.out]);
    daemon.down = false;
    await tickAll(a, b);
    check("and sends it once the daemon answers", a.api.noticeSync.out.size === 0 &&
            rowOf(b, "second question").read === true, rowOf(b, "second question"));

    // A new store (another epoch) is read from the start.
    daemon.epoch = "e2";
    const before = b.api.noticeSync.seq;
    await b.api.noticeSyncTick();
    check("a new epoch reads from seq 0", daemon.bodies[daemon.bodies.length - 1].since === before &&
            b.api.noticeSync.epoch === "e2", b.api.noticeSync.epoch);

    // A daemon without the route: the page stays local and stops asking.
    const old = fakeNoticeDaemon();
    old.missing = true;
    const lone = build({ daemon: old });
    await lone.api.noticeSyncTick();
    check("a daemon without the route turns sync off", lone.api.noticeSync.off === true,
          lone.api.noticeSync.off);
    const n = lone.apiCalls.length;
    await lone.api.noticeSyncTick();
    check("and it is not asked again", lone.apiCalls.length === n, lone.apiCalls);
    delete globalThis.QaPane;
    delete globalThis.ThreadsPane;
  }

  /* --- this browser's other tabs learn at once (claunch-j6lg0) ---------- */
  {
    const hub = tabHub();
    const tabs = () => [build({ hub }), build({ hub })];
    const rowOf = (w, title) => w.api.noticeHistory.find((e) => e.title === title);

    // A card with no sync id, up in both tabs: × in one puts both away.
    let [a, b] = tabs();
    check("every tab joins the channel", hub.members.length === 2 &&
            a.api.noticeTabs.chan && b.api.noticeTabs.chan, hub.members.length);
    for (const w of [a, b]) w.api.notify("daemon restarted", "pid 41 → 42", { key: "daemon-boot", sticky: true });
    a.press(a.nodes.notices, "×").click();
    await hub.flush();
    check("× in one tab takes the card down in the other", b.strip().length === 0, b.said());
    check("× is not a read, there either", rowOf(b, "daemon restarted").read === false,
          rowOf(b, "daemon restarted"));
    check("the other tab does not echo it back", hub.sent.length === 1, hub.sent);

    // A click is a read: the card goes and the row reads in the other tab.
    for (const w of [a, b]) w.api.notify("copy failed", "select it by hand", { sticky: true });
    a.strip()[0].click();
    await hub.flush();
    check("a click in one tab takes the card down in the other", b.strip().length === 0, b.said());
    check("and reads its row there", rowOf(b, "copy failed").read === true, rowOf(b, "copy failed"));

    // A row with a sync id is found by it, whatever its words.
    [a, b] = tabs();
    a.api.notify("s1 asks you", "which base?", { key: "qa-q1", sticky: true, sync: "qa:q1:open" });
    b.api.notify("s1 asks you", "which base? (edited)", { key: "qa-q1", sticky: true, sync: "qa:q1:open" });
    a.api.noticeMarkRead([rowOf(a, "s1 asks you").id], true);
    await hub.flush();
    check("Mark read in one tab reads the row in the other by its sync id",
          rowOf(b, "s1 asks you").read === true, rowOf(b, "s1 asks you"));
    check("and takes its card down", b.strip().length === 0, b.said());
    check("the bell there counts it no more", b.badge() === "", b.badge());
    a.api.noticeMarkRead([rowOf(a, "s1 asks you").id], false);
    await hub.flush();
    check("Mark unread goes across too", rowOf(b, "s1 asks you").read === false, rowOf(b, "s1 asks you"));
    check("and the other tab stores what it was told",
          /"read":false/.test(b.storage.getItem("claunch.noticeHistory") || ""));

    // Words alone match only a row written about the same time.
    [a, b] = tabs();
    a.api.notify("daemon back", "the same daemon answered again", {});
    b.clock.at = BASE + 120000;
    b.api.notify("daemon back", "the same daemon answered again", {});
    a.api.noticeMarkRead([rowOf(a, "daemon back").id], true);
    await hub.flush();
    check("a row with the same words from minutes later is another notice",
          rowOf(b, "daemon back").read === false, rowOf(b, "daemon back"));

    // Mark all read in the panel.
    [a, b] = tabs();
    for (const w of [a, b]) {
      w.api.notify("one", "1", { sync: "thread:t1:3" });
      w.api.notify("two", "2", {});
    }
    a.api.noticePanelToggle(true);
    a.api.setPanelTab("history");
    a.press(a.nodes["notice-panel-body"], "Mark all read").click();
    await hub.flush();
    check("Mark all read in one tab reads every row in the other",
          b.api.noticeHistory.every((e) => e.read === true), b.api.noticeHistory);
    check("opening the panel put the other tab's cards away too", b.strip().length === 0, b.said());

    // A deleted gate notification disappears from both tabs and stays gone.
    [a, b] = tabs();
    for (const w of [a, b]) { w.gate.goto = [gotoRec()]; await w.api.refreshGotoGate(); }
    a.nodes.notices.querySelector(".notice-close").click();
    await hub.flush();
    check("Delete propagates to the other tab's card, history and count",
      b.strip().length === 0 && b.badge() === "" &&
      !b.api.noticeHistory.some(e => e.gate && e.gate.rid === "g1"),
      [b.said(), b.badge(), b.api.noticeHistory]);
    await b.api.refreshGotoGate();
    check("a deleted notification stays absent on the other tab's next poll",
      b.strip().length === 0 && b.badge() === "", b.said());
    check("neither tab answered a deleted gate", !a.apiBodies.length && !b.apiBodies.length,
      [a.apiBodies, b.apiBodies]);

    // A gate card hidden in one tab, then shown again.
    [a, b] = tabs();
    for (const w of [a, b]) { w.gate.goto = [gotoRec()]; await w.api.refreshGotoGate(); }
    check("the request is up in both tabs", a.strip().length === 1 && b.strip().length === 1,
          [a.said(), b.said()]);
    a.press(a.nodes.notices, "Hide").click();
    await hub.flush();
    check("Hide in one tab hides the card in the other", b.strip().length === 0, b.said());
    check("as hidden, not answered: still counted there",
          b.api.gateIsHidden("goto", "g1") && b.badge() === "1", b.badge());
    await b.api.refreshGotoGate();
    check("and the other tab's next poll keeps it hidden", b.strip().length === 0, b.said());
    a.api.noticePanelToggle(true);
    a.api.setPanelTab("waiting");
    a.press(a.panelRows().find((r) => /run move requested/.test(r.text())), "Show card").click();
    await hub.flush();
    check("Show card in one tab puts the card back in the other",
          !b.api.gateIsHidden("goto", "g1") && b.strip().length === 1, b.said());

    // A waiting request marked read in one tab is read in the other
    // (claunch-qqy2i).
    [a, b] = tabs();
    for (const w of [a, b]) { w.gate.goto = [gotoRec()]; await w.api.refreshGotoGate(); }
    check("the request waits in both tabs", a.badge() === "1" && b.badge() === "1",
          [a.badge(), b.badge()]);
    a.api.noticePanelToggle(true);
    a.api.setPanelTab("waiting");
    a.press(a.nodes["notice-panel-body"], "Mark read").click();
    await hub.flush();
    check("Mark read in one tab takes the request off the other tab's count",
          b.badge() === "", b.badge());
    b.api.noticePanelToggle(true);
    b.api.setPanelTab("waiting");
    check("and lists it as read there",
          b.waitingBadge() === 0 && /Read, still open \(1\)/.test(b.panel()),
          b.panel());
    check("the other tab does not echo it back",
          hub.sent.filter((m) => m.t === "gate-read").length === 1,
          hub.sent.filter((m) => m.t === "gate-read"));

    // A gate answered in one tab: the other polls the gates now.
    [a, b] = tabs();
    for (const w of [a, b]) { w.gate.goto = [gotoRec()]; await w.api.refreshGotoGate(); }
    const before = b.apiCalls.filter((p) => p === "/api/cflow/goto-requests").length;
    b.gate.goto = [gotoRec({ status: "approved" })];
    a.press(a.nodes.notices, "Approve").click();
    await new Promise((r) => setImmediate(r));
    await hub.flush();
    check("an answer in one tab makes the other poll the gates",
          b.apiCalls.filter((p) => p === "/api/cflow/goto-requests").length === before + 1,
          b.apiCalls);
    check("and its card goes", b.strip().length === 0, b.said());

    // Applying what another tab said never goes back out.
    const n = hub.sent.length;
    b.api.noticeTabs.chan.onmessage({ data: { t: "gate-hide", type: "goto", rid: "g9" } });
    check("a tab applying a message posts nothing", hub.sent.length === n, hub.sent.slice(n));
  }

  /* --- the markup and the stylesheet the code reaches for --------------- */
  check("the rail carries the bell", /id="notice-bell"/.test(html));
  check("so does the phone bar", /id="m-notice-bell"/.test(html));
  check("the panel and its body exist",
        /id="notice-panel"[^>]*class="hidden"/.test(html) && /id="notice-panel-body"/.test(html));
  // A column of the layout on a desktop, laid over the page on a phone
  // (claunch-w8q00): open, it narrows the session area instead of covering
  // the session's buttons.
  const layoutAt = html.indexOf('<div id="layout">');
  const panelAt = html.indexOf('<aside id="notice-panel"');
  check("the panel sits inside the layout", layoutAt >= 0 && panelAt > layoutAt, [layoutAt, panelAt]);
  const desk = css.match(/^#notice-panel\s*\{([^}]*)\}/m);
  check("on a desktop it is a column of the layout, not laid over it",
        !!desk && /flex:\s*none/.test(desk[1]) && !/position:\s*fixed/.test(desk[1]),
        desk && desk[1]);
  check("on a phone it is laid over the page",
        /@media \(max-width: 820px\)\s*\{\s*#notice-panel\s*\{[^}]*position:\s*fixed/.test(css));
  check("the panel carries a resize bar", /<aside id="notice-panel"[\s\S]*?id="notice-split"/.test(html));
  check("the bar sets the panel's width",
        /width:\s*var\(--notice-w/.test(css) && /claunch_noticew:/.test(src)
          && /\$\("notice-split"\)\.addEventListener\("pointermove"/.test(src));
  check("a phone hides the bar", /#notice-split\s*\{\s*display:\s*none/.test(css));
  check("toggling it refits the terminal",
        /function noticePanelToggle[\s\S]*?refitSoon\(0\)[\s\S]*?\n\}/.test(src));
  check("the panel head has its close button", /id="notice-panel-close"/.test(html));
  check("the open panel hides the strip", /#notices\.panel-open\s*\{[^}]*display:\s*none/.test(css));
  check("the card's × is styled", /\.notice-close\s*\{/.test(css));
  check("the bell opens the panel", /noticePanelToggle\(\)/.test(src));

  /* --- one list of notice kinds (claunch-efpoi, claunch-efpoi.1) --------
     The spawn gate was added to four of the five places that spelled the
     gate kinds out, and its waiting requests counted on the bell and showed
     in no list. Every gate kind of NOTICE_SOURCES now has a row in the
     panel, whatever kind is added next. */
  function gateRec(type, id, extra) {
    return {
      id, status: "pending", session: "s1", target: "w1", target_session: "w1",
      from: "work", step: "rebase", reason: "because", label: "approve plan",
      message: "waits", kind: "new", hold: "", plan: { workspace: "ws", summary: "push" },
      requested_at: new Date(BASE).toISOString(),
      deadline: new Date(BASE + 300000).toISOString(), ...(extra || {}),
    };
  }
  {
    const w = build();
    const gates = w.api.NOTICE_SOURCES.filter((s) => s.gate).map((s) => s.id);
    check("spawn is a gate kind", gates.includes("spawn"), gates);
    check("the pending store has every gate kind and no other",
          JSON.stringify(Object.keys(w.api.gatePending).sort()) === JSON.stringify([...gates].sort()),
          Object.keys(w.api.gatePending));
    // Opened first: opening re-polls the gates, which would empty the store.
    // Nothing waits yet, so it opens on History; the rows checked here are
    // the Waiting tab's (claunch-slab3).
    w.api.noticePanelToggle(true);
    w.api.noticePanelTabSet("waiting");
    for (const type of gates) {
      w.api.gatePending[type] = [gateRec(type, `${type}-1`)];
      w.api.gateHistoryOpen(type, `${type}-1`, `${type} asked`, "", {});
    }
    w.api.noticeBellPaint();
    w.api.noticePanelPaint();
    const rows = w.panelRows().filter((r) => r.classList.contains("pending"));
    check("every gate kind's waiting request has a panel row", rows.length === gates.length,
          [rows.length, gates.length]);
    check("the bell counts what the panel lists", w.badge() === String(gates.length), w.badge());
    check("a waiting spawn request is in the panel",
          /spawn|session/i.test(rows.map((r) => r.text()).join(" ")));
  }

  /* --- newest on top: the strip, the waiting list, the history -------- */
  {
    const w = build();
    w.api.notify("first", "", { source: "page", key: "a" });
    w.clock.at += 1000;
    w.api.notify("second", "", { source: "page", key: "b" });
    check("a new card goes on top of the strip", /second/.test(w.strip()[0].text()),
          w.strip().map((c) => c.text()));
    check("the history has the newest row first", w.api.noticeHistory[0].title === "second");
    w.api.noticePanelToggle(true);
    w.api.noticePanelTabSet("waiting");
    w.api.gatePending.kill = [gateRec("kill", "k-old")];
    w.api.gateHistoryOpen("kill", "k-old", "kill old", "", {});
    w.clock.at += 1000;
    w.api.gatePending.spawn = [gateRec("spawn", "s-new")];
    w.api.gateHistoryOpen("spawn", "s-new", "spawn new", "", {});
    w.api.noticePanelPaint();
    const rows = w.panelRows().filter((r) => r.classList.contains("pending"));
    // Newest first (claunch-x3feh, which reverses claunch-l9znm.1): the
    // request that just arrived is the one on top, whatever its kind. The
    // list is ordered by the same stamp the row shows as its age, so the
    // panel reads top to bottom as "newest first" the way the strip and
    // History do.
    check("the waiting list puts the request that just arrived first, whatever its kind",
          rows.length === 2 && !/kill/i.test(rows[0].text()) && /kill/i.test(rows[1].text()),
          rows.map((r) => r.text()));
    // And the order is the feed's own rule, not a second one written here:
    // the function claunch-l9znm.1 kept beside it is gone, so the two
    // surfaces cannot drift apart again.
    check("the waiting list sorts by the feed's one rule",
          /waiting\.sort\(\(a, b\) => noticeNewerFirst\(/.test(src));
    check("and no second ordering rule is left for it",
          src.split("function noticeWaitOrder(").length - 1 === 0);
  }

  /* --- Remind: pick 1h, 6h or 24h; the card comes back once ---------- */
  /* (claunch-6scxn, claunch-gnlui) A waiting request the reader does not
     want to answer now, but does want back later. The card offers three
     exclusive waits; the pick takes the card down and the card comes back
     once, that long after the press — counted from the press, which is what
     the user asked for (「누른시간으로부터 재줘」). It is a state of its own:
     Hide says "I have dealt with this", Remind says "show me again at 6h",
     and a set that held both would make the panel's hidden line lie about
     whichever it did not mean. */
  {
    const w = build();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    check("the goto card is up before Remind", w.strip().length === 1, w.said());
    const picks = ["1h", "6h", "24h"].map((l) => w.press(w.nodes.notices, l));
    check("a gate card offers the three waits beside Hide",
          picks.every((b) => !!b) && !!w.press(w.nodes.notices, "Hide"), w.said());
    check("and no single Remind press that walks them all",
          !w.press(w.nodes.notices, "Remind") ||
            w.press(w.nodes.notices, "Remind").className.includes("gate-remind-label"),
          w.said());
    picks[1].click();
    check("6h takes the card down", w.strip().length === 0, w.said());
    check("the request stays open on the daemon",
          w.api.gatePending.goto.length === 1, w.api.gatePending.goto);
    check("and it is a reminder, not a hide",
          w.api.gateRemindDown("goto", "g1") === true &&
            w.api.gateIsHidden("goto", "g1") === false,
          [w.api.gateRemindDown("goto", "g1"), w.api.gateIsHidden("goto", "g1")]);
    const rec = w.api.gateRemindOf("goto", "g1");
    check("the record waits 6h from the press",
          rec.after === 6 * 3600e3 && rec.due === rec.since + 6 * 3600e3,
          rec);
    // The poll that runs before the reminder comes due must not put it back:
    // the card is down because the reader asked for that, not because the
    // page lost track of it.
    await w.api.refreshGotoGate();
    check("a poll does not put a reminded card back", w.strip().length === 0, w.said());

    // Nothing is due at 1h, and the pass writes nothing: the tick runs once
    // a second over every open page, so the cost of an idle reminder is the
    // contract (claunch-qnq1c). A 6h pick is not a 1h step on the way.
    const callsBefore = w.apiCalls.length;
    const nodesBefore = w.nodes.notices.children.length;
    w.clock.at = rec.since + 3600e3;
    w.api.noticeRemindPaint();
    await new Promise((r) => setImmediate(r));
    check("at 1h a 6h reminder refreshes nothing and touches no DOM",
          w.apiCalls.length === callsBefore &&
            w.nodes.notices.children.length === nodesBefore &&
            w.strip().length === 0,
          [w.apiCalls.length - callsBefore, w.nodes.notices.children.length]);

    w.clock.at = rec.since + 6 * 3600e3;
    w.api.noticeRemindPaint();
    await new Promise((r) => setImmediate(r));
    check("at 6h the card comes back", w.strip().length === 1, w.said());
    check("and the reminder is gone rather than re-armed",
          w.api.gateRemindOf("goto", "g1") === null, w.api.gateRemindOf("goto", "g1"));
    check("the returned card offers the three waits again",
          ["1h", "6h", "24h"].every((l) => !!w.press(w.strip()[0], l)), w.said());

    // Nothing else is scheduled: a day later the card is where it was.
    w.clock.at = rec.since + 48 * 3600e3;
    w.api.noticeRemindPaint();
    await w.api.refreshGotoGate();
    check("a fired reminder does not hide the card later",
          w.strip().length === 1 && w.api.gateCardAside("goto", "g1") === false,
          w.said());
  }

  /* --- each wait is its own choice ------------------------------------- */
  /* (claunch-gnlui) The first cut had one Remind press walk 1h, 6h and 24h
     in turn. Each button now files exactly its own wait, and a second pick
     replaces the first instead of adding a step. */
  {
    for (const [label, hours] of [["1h", 1], ["6h", 6], ["24h", 24]]) {
      const w = build();
      w.gate.goto = [gotoRec()];
      await w.api.refreshGotoGate();
      w.press(w.strip()[0], label).click();
      const rec = w.api.gateRemindOf("goto", "g1");
      check(`${label}: files a ${hours}h wait`,
            !!rec && rec.after === hours * 3600e3 && rec.due === w.clock.at + hours * 3600e3,
            rec);
      w.clock.at += hours * 3600e3 - 1000;
      w.api.noticeRemindPaint();
      await new Promise((r) => setImmediate(r));
      check(`${label}: still down a second before`, w.strip().length === 0, w.said());
      w.clock.at += 1000;
      w.api.noticeRemindPaint();
      await new Promise((r) => setImmediate(r));
      check(`${label}: back at ${hours}h, once`,
            w.strip().length === 1 && w.api.gateRemindOf("goto", "g1") === null,
            w.said());
    }

    // A second pick from the panel row replaces the first.
    const w = build();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    w.press(w.strip()[0], "24h").click();
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    const row = () => w.panelRows().find((r) => r.classList.contains("pending"));
    w.clock.at += 60000;
    w.press(row(), "1h").click();
    const rec = w.api.gateRemindOf("goto", "g1");
    check("a second pick replaces the first",
          rec.after === 3600e3 && rec.due === w.clock.at + 3600e3, rec);
    check("and the row names the new wait",
          /remind 1h/.test(row().text()) && !/remind 24h/.test(row().text()),
          row().text());
  }

  /* --- a reminder saved by the staged first cut ----------------------- */
  /* A browser that pressed the old Remind kept {since, stage, due, down}.
     Still down, it comes back when it was going to; already up, nothing is
     left to wait for. */
  {
    const storage = memoryStorage();
    storage.setItem("claunch.noticeRemind", JSON.stringify({
      "goto:g1": { type: "goto", rid: "g1", since: BASE, stage: 1,
                   due: BASE + 6 * 3600e3, down: true },
      "goto:g2": { type: "goto", rid: "g2", since: BASE, stage: 1,
                   due: BASE + 6 * 3600e3, down: false },
    }));
    const w = build({ storage });
    const rec = w.api.gateRemindOf("goto", "g1");
    check("an old record still down keeps its due time",
          !!rec && rec.due === BASE + 6 * 3600e3 && rec.after === 6 * 3600e3, rec);
    check("an old record already up is dropped",
          w.api.gateRemindOf("goto", "g2") === null, w.api.gateRemindOf("goto", "g2"));
  }

  /* --- every gate kind carries both presses --------------------------- */
  /* (s490-rev, claunch-6scxn) The reminder was asserted on the goto card
     alone. Reverting one kind's aside test to gateIsHidden, or its buttons
     to gateHideButton, left all three harnesses green while that kind lost
     Remind — the claim "all nine kinds go through one path" was in a comment
     and in no assertion. So each kind is built here from the page's own
     source table and asked for both presses, and after Remind its own poll
     runs once more: a kind that only *looks* right draws its card straight
     back. */
  {
    const askRec = () => ({ id: "ask2-kk", session: "s5", cwd: "/w/s5", scope: "s5",
      workflow: "improv-worker-v2", version: 2, kind: "ask",
      label: "landing-review", prompt: "land it?",
      presses: [{ label: "approve", path: "/api/cflow2/approve",
                  body: { cwd: "/w/s5", scope: "s5", node: "i7", decision: "approve" } }] });
    const KINDS = [
      ["restart", "r1", (w) => { w.gate.restart = restartRec(); },
       (w) => w.api.refreshRestartGate()],
      ["goto", "g1", (w) => { w.gate.goto = [gotoRec()]; },
       (w) => w.api.refreshGotoGate()],
      ["reposync", "p1",
       (w) => { w.gate.reposync = [{ id: "p1", session: "s4", status: "pending",
         deadline: new Date(BASE + 120000).toISOString(),
         plan: { workspace: "claude-launcher", summary: "push master" } }]; },
       (w) => w.api.refreshReposyncGate()],
      ["spawn", "sp1",
       (w) => { w.gate.spawn = [{ id: "sp1", session: "s3", status: "pending",
         reason: "another worker" }]; },
       (w) => w.api.refreshSpawnGate()],
      ["resume", "ru1",
       (w) => { w.gate.resume = [{ id: "ru1", session: "s3", target: "s8",
         status: "pending", reason: "carry on" }]; },
       (w) => w.api.refreshResumeGate()],
      ["kill", "k1",
       (w) => { w.gate.kill = [{ id: "k1", session: "s3", target: "s4",
         status: "pending", reason: "its work is reported" }]; },
       (w) => w.api.refreshKillGate()],
      ["adopt", "ad1",
       (w) => { w.gate.adopt = [{ id: "ad1", session: "s3", target: "s4",
         status: "pending", reason: "it works my area" }]; },
       (w) => w.api.refreshAdoptGate()],
      ["execute", "x1",
       (w) => { w.gate.execute = [{ id: "x1", session: "s3", action: "milestone.export",
         command: "claunch milestone gds6 export --spec=m1", status: "pending",
         reason: "the spec is needed" }]; },
       (w) => w.api.refreshExecuteGate()],
      // The id the page files a join under is "<mesh>/<id>" (two meshes may
      // hold the same request id).
      ["meshjoin", "m/req-1",
       (w) => { w.gate.meshjoin = [{ mesh: "m", id: "req-1", machine: "pcB",
         session: "sb", handle: "bob", requested_at: new Date(BASE).toISOString() }]; },
       (w) => w.api.refreshMeshJoinGate()],
      ["nudge", "n9",
       (w) => { w.gate.nudges = [{ id: "n9", session: "s3",
         items: ["ask: landing-review"], message: "recommended", status: "pending" }]; },
       (w) => w.api.refreshNudgeGate()],
      ["ask", "ask2-kk", () => {}, (w) => w.api.runGateSync([askRec()], [])],
      ["hold", "1800000000.0",
       (w) => { w.gate.hold = { active: true, id: "1800000000.0", session: "s3",
         until: new Date(BASE + 3600000).toISOString(), reason: "measuring",
         deferred: 2 }; },
       (w) => w.api.refreshRestartHold()],
    ];
    for (const [type, rid, seed, poll] of KINDS) {
      const w = build();
      seed(w);
      await poll(w);
      check(`${type}: one card`, w.strip().length === 1, w.said());
      const card = w.strip()[0] || { text: () => "" };
      const hide = w.press(card, "Hide");
      const remind = w.press(card, "24h");
      check(`${type}: the card offers Hide and the Remind waits`, !!hide && !!remind, card.text());
      if (!remind) continue;
      remind.click();
      check(`${type}: 24h takes the card down`, w.strip().length === 0, w.said());
      await poll(w);
      check(`${type}: and its next poll leaves it down`, w.strip().length === 0, w.said());
      check(`${type}: as a reminder, not a hide`,
            w.api.gateRemindDown(type, rid) === true &&
              w.api.gateIsHidden(type, rid) === false,
            [w.api.gateRemindDown(type, rid), w.api.gateIsHidden(type, rid)]);
    }
  }

  /* --- the execute gate on a page opened after the request (claunch-8p9oy)
     An agent's request to run a person's action waits with no deadline, so
     it is usually filed while no tab is open. Opening the page must show it
     at once: the first read writes its one history row and counts it on the
     bell. Its card follows the page's first-load rule (claunch-0a5nk.1.1,
     d-closed): a request already waiting is quiet in the corner and the
     panel lists it with Approve / Reject. A later poll and a reload add no
     second row for the same id; a request filed after the first read puts
     up its card. */
  {
    const rec = (id) => ({ id, session: "s3", action: "milestone.export",
      title: "gds6 milestone spec export",
      command: "claunch milestone gds6 export --spec=m1", effects: "reopens ended scopes",
      status: "pending", reason: "the spec is needed" });
    const rows = (w) => w.api.noticeHistory.filter((e) => e.source === "execute" ||
      /gate:execute:|action requested/.test(JSON.stringify(e)));
    const w = build({ unprimed: true });
    w.gate.execute = [rec("x1")];
    await w.api.refreshExecuteGate();
    check("execute first load: one history row", rows(w).length === 1, w.api.noticeHistory);
    check("execute first load: the row names the action",
          /gds6 milestone spec export/.test(JSON.stringify(rows(w))), rows(w));
    check("execute first load: counted as waiting",
          (w.api.gatePending.execute || []).length === 1, w.api.gatePending.execute);
    check("execute first load: no burst card", w.strip().length === 0, w.said());
    await w.api.refreshExecuteGate();
    check("execute: a second poll adds no row", rows(w).length === 1, w.api.noticeHistory);
    w.gate.execute = [rec("x1"), rec("x2")];
    await w.api.refreshExecuteGate();
    check("execute: a new request puts up its card",
          w.strip().length === 1 && /export --spec=m1/.test(w.said()) &&
            /no deadline/.test(w.said()), w.said());
    check("execute: and one more row", rows(w).length === 2, w.api.noticeHistory);
    const again = build({ storage: w.storage, unprimed: true });
    again.gate.execute = [rec("x1"), rec("x2")];
    await again.api.refreshExecuteGate();
    check("execute: a reload does not announce a seen id again",
          rows(again).length === 2, again.api.noticeHistory);
  }

  /* --- the reminder counts from the press, not from the request -------- */
  {
    const w = build();
    // A request that has already stood for five hours: its 1h reminder is
    // still an hour away, because the reader pressed Remind now.
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    w.api.gateHistoryOpened("goto", "g1", (BASE - 5 * 3600e3) / 1000);
    w.api.noticePanelPaint();
    w.press(w.nodes.notices, "1h").click();
    w.clock.at += 30 * 60 * 1000;
    w.api.noticeRemindPaint();
    await new Promise((r) => setImmediate(r));
    check("half an hour after the press the card is still down",
          w.strip().length === 0, w.said());
    w.clock.at += 30 * 60 * 1000;
    w.api.noticeRemindPaint();
    await new Promise((r) => setImmediate(r));
    check("an hour after the press it comes back, however old the request",
          w.strip().length === 1, w.said());
  }

  /* --- Hide and Remind are two answers, not two layers ---------------- */
  {
    const w = build();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    w.press(w.nodes.notices, "1h").click();
    check("Remind alone puts the request in the reminder state",
          !!w.api.gateRemindOf("goto", "g1") &&
            w.api.gateIsHidden("goto", "g1") === false);
    // Hide is the reader saying they are done with the card: a reminder
    // still standing would bring it back over that decision.
    w.api.gateHide("goto", "g1");
    check("Hide clears a reminder instead of stacking with it",
          !w.api.gateRemindOf("goto", "g1") && w.api.gateIsHidden("goto", "g1") === true,
          [w.api.gateRemindOf("goto", "g1"), w.api.gateIsHidden("goto", "g1")]);
    w.api.gateUnhide("goto", "g1");
    check("Show card on a reminded request ends the reminder",
          (w.api.gateRemind("goto", "g1"), w.api.gateUnhide("goto", "g1"),
           !w.api.gateRemindOf("goto", "g1")),
          w.api.gateRemindOf("goto", "g1"));
  }

  /* --- a reminder does not outlive the request it is about ------------ */
  {
    const w = build();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    w.press(w.nodes.notices, "1h").click();
    // The request is answered elsewhere: its card must not come back at 1h.
    w.gate.goto = [];
    await w.api.refreshGotoGate();
    check("a settled request's reminder is forgotten with it",
          !w.api.gateRemindOf("goto", "g1"), w.api.gateRemindOf("goto", "g1"));
    w.clock.at += 2 * 3600 * 1000;
    w.api.noticeRemindPaint();
    await new Promise((r) => setImmediate(r));
    check("and nothing comes back for it", w.strip().length === 0, w.said());
  }

  /* --- the panel row says what the card says about a reminder --------- */
  {
    const w = build();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    w.press(w.nodes.notices, "1h").click();
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    const row = () => w.panelRows().find((r) => r.classList.contains("pending"));
    check("the row of a reminded request says which step is coming",
          !!row() && /remind 1h/.test(row().text()), row() && row().text());
    check("and offers Show card to bring it back now",
          !!w.press(row(), "Show card"), row().text());
    check("without calling it hidden", !/hidden/.test(row().text()), row().text());
    w.press(row(), "Show card").click();
    check("Show card from the row drops the reminder",
          !w.api.gateRemindOf("goto", "g1"), w.api.gateRemindOf("goto", "g1"));
  }

  /* --- a reminder outlives the page and reaches this browser's tabs ---- */
  {
    const storage = memoryStorage();
    const a = build({ storage });
    a.gate.goto = [gotoRec()];
    await a.api.refreshGotoGate();
    a.press(a.nodes.notices, "1h").click();
    const saved = storage.getItem("claunch.noticeRemind") || "";
    check("the reminder is kept in this browser", /goto:g1/.test(saved), saved);
    check("and apart from the hidden set",
          !/goto:g1/.test(storage.getItem("claunch.noticeHidden") || "[]"),
          storage.getItem("claunch.noticeHidden"));
    const reloaded = build({ storage });
    check("a reload reads the reminder back",
          reloaded.api.gateRemindDown("goto", "g1") === true,
          reloaded.api.gateRemindOf("goto", "g1"));

    // Tabs: one tab's Remind press takes the card down in the other, since
    // the card is drawn per tab from the same pending request. Both share
    // the one localStorage a browser gives two tabs — the reminder record
    // travels between them through it.
    const hub = tabHub();
    const t1 = build({ hub, storage });
    const t2 = build({ hub, storage });
    // A second request: the one above already carries a reminder in this
    // shared storage, and a card that is down has no press to make.
    t1.gate.goto = [gotoRec({ id: "g2" })];
    await t1.api.refreshGotoGate();
    t2.gate.goto = [gotoRec({ id: "g2" })];
    await t2.api.refreshGotoGate();
    // The second tab's clock is minutes behind the first's, so a tab that
    // pressed here would file a `since` of its own — which is exactly what
    // the assertion below must see as different.
    t2.clock.at += 120000;
    t1.press(t1.nodes.notices, "1h").click();
    await hub.flush();
    check("a Remind in one tab puts the card down in the other",
          t2.api.gateRemindDown("goto", "g2") === true,
          t2.api.gateRemindOf("goto", "g2"));
    // The due time is the presser's: a tab that pressed from its own clock
    // would bring the card back at a different moment, so the record the
    // presser saved is the one both tabs run.
    const mine = t1.api.gateRemindOf("goto", "g2");
    const theirs = t2.api.gateRemindOf("goto", "g2");
    check("and both tabs count the wait from the same press",
          theirs.since === mine.since && theirs.after === mine.after &&
            theirs.due === mine.due,
          [mine.since, theirs.since, mine.due, theirs.due]);
  }

  /* --- a tab that cannot read the presser's record files the same wait -- */
  /* (claunch-gnlui.1) When the receiving tab finds no saved record for the
     key — its storage is not the presser's, or the read came back empty —
     it files the reminder itself from the message. The wait it files is the
     one the reader picked, carried as `after`; without it the tab would fall
     back to the first choice and bring a 6h card back at 1h. */
  {
    const hub = tabHub();
    const t1 = build({ hub, storage: memoryStorage() });
    const t2 = build({ hub, storage: memoryStorage() });
    t1.gate.goto = [gotoRec()];
    await t1.api.refreshGotoGate();
    t2.gate.goto = [gotoRec()];
    await t2.api.refreshGotoGate();
    t1.press(t1.nodes.notices, "6h").click();
    await hub.flush();
    const sent = hub.sent.find((m) => m.t === "gate-remind");
    check("the press tells the other tabs which wait it picked",
          !!sent && sent.after === 6 * 3600e3, sent);
    const theirs = t2.api.gateRemindOf("goto", "g1");
    check("a tab without the presser's record files the picked wait",
          !!theirs && theirs.after === 6 * 3600e3 &&
            theirs.due === theirs.since + 6 * 3600e3 &&
            t2.api.gateRemindLabel("goto", "g1") === "6h",
          theirs);
    check("and takes the card down there too", t2.strip().length === 0, t2.said());
  }

  /* --- both surfaces put the newer notice above the older --------------- */
  {
    // The corner strip and the panel's History are the same feed drawn
    // twice, and one comparator (noticeNewerFirst) orders both
    // (claunch-notice-card-order-animate-9znvg). The check is that the two
    // agree on one feed, not that each is sorted some way of its own.
    const w = build();
    w.api.notify("oldest", "", { source: "page", key: "k1" });
    w.clock.at += 1000;
    w.api.notify("middle", "", { source: "page", key: "k2" });
    w.clock.at += 1000;
    w.api.notify("newest", "", { source: "page", key: "k3" });
    const stripTitles = w.strip().map((c) => c.querySelector(".notice-title").textContent);
    check("the strip draws the newest notice first",
          stripTitles.join(",") === "newest,middle,oldest", stripTitles);
    w.api.noticePanelToggle(true);
    const panelTitles = w.panelRows().map((r) => r.querySelector(".notice-title").textContent);
    check("the panel's history draws the same feed in the same order",
          panelTitles.join(",") === "newest,middle,oldest", panelTitles);
    // One rule, named once: the doors a card and a row go through both call
    // it, so a change to the order cannot reach one surface and miss the
    // other (the failure tests/test_related_surfaces.py exists for).
    const defs = src.split("function noticeNewerFirst(").length - 1;
    check("the feed's order is defined once", defs === 1, defs);
    // The placement itself moved into noticeCardPlace, which noticeCardAdd
    // hands every card to once the page is up (claunch-zrf3n).
    check("the strip places a card by that one rule",
          /function noticeCardPlace\([\s\S]*?noticeNewerFirst\(/.test(src));
    check("and the panel's history sorts by it",
          /\.sort\(noticeNewerFirst\)/.test(src));
  }

  /* --- a rebuilt card keeps the place its own age puts it in ------------ */
  {
    // A gate card is taken down and put up again when its poll moves a
    // countdown. Inserting at the head made that old card jump above newer
    // ones while its own bottom line still read "1h ago" — the defect this
    // ordering is for.
    const w = build();
    const older = w.api.mk("notice", "older");
    const newer = w.api.mk("notice", "newer");
    w.api.noticeCardAdd(w.nodes.notices, older, BASE);
    w.api.noticeCardAdd(w.nodes.notices, newer, BASE + 60000);
    check("a newer card goes above an older one", w.strip()[0] === newer,
          w.strip().map((c) => c.text()));
    // The older card, rebuilt: a fresh node carrying the same stamp.
    const rebuilt = w.api.mk("notice", "older");
    w.api.noticeCardAdd(w.nodes.notices, rebuilt, BASE);
    check("a rebuilt older card does not jump above a newer one",
          w.strip()[0] === newer, w.strip().map((c) => c.text()));
    check("it lands above the equal-stamped card it replaces",
          w.strip().indexOf(rebuilt) < w.strip().indexOf(older),
          w.strip().map((c) => c.text()));
    // Two notices stamped in the same millisecond keep arrival order with
    // the later one above — what the head-insert drew before this rule.
    const twin = w.api.mk("notice", "twin");
    w.api.noticeCardAdd(w.nodes.notices, twin, BASE + 60000);
    check("a card stamped with another keeps the later one above",
          w.strip().indexOf(twin) < w.strip().indexOf(newer),
          w.strip().map((c) => c.text()));
  }

  /* --- a card that changes place slides there --------------------------- */
  {
    // FLIP against a world with layout (build({layout: true})) and a stub
    // frame clock: the card that was pushed down carries a transform back to
    // where it was, and the frame after clears it into the transition.
    const frames = [];
    const realFrame = globalThis.requestAnimationFrame;
    globalThis.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
    try {
      const w = build({ layout: true });
      const below = w.api.mk("notice", "below");
      w.api.noticeCardAdd(w.nodes.notices, below, BASE);
      check("a card alone on the strip has no transform", !below.style.transform,
            below.style.transform);
      const above = w.api.mk("notice", "above");
      w.api.noticeCardAdd(w.nodes.notices, above, BASE + 1000);
      check("a card pushed down is drawn from where it was",
            below.style.transform === `translateY(-${LAYOUT_ROW_H}px)`,
            below.style.transform);
      check("and slides with no transition until the next frame",
            below.style.transition === "none", below.style.transition);
      check("the card that went on top does not move", !above.style.transform,
            above.style.transform);
      check("the move waits for a frame", frames.length === 1, frames.length);
      frames.splice(0).forEach((fn) => fn());
      check("the next frame hands the rest of the move to the transition",
            below.style.transform === "" && /transform 180ms/.test(below.style.transition),
            [below.style.transform, below.style.transition]);
    } finally {
      if (realFrame === undefined) delete globalThis.requestAnimationFrame;
      else globalThis.requestAnimationFrame = realFrame;
    }
  }

  /* --- a panel row is kept, not rebuilt, so its move can be shown ------- */
  {
    const frames = [];
    const realFrame = globalThis.requestAnimationFrame;
    globalThis.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
    try {
      const w = build({ layout: true });
      w.api.notify("older", "", { source: "page", key: "p1" });
      w.clock.at += 1000;
      w.api.notify("newer", "", { source: "page", key: "p2" });
      w.api.noticePanelToggle(true);
      const rowOf = (t) => w.panelRows()
        .find((r) => r.querySelector(".notice-title").textContent === t);
      const olderRow = rowOf("older");
      const newerRow = rowOf("newer");
      check("both history rows are drawn", !!olderRow && !!newerRow, w.panel());
      w.clock.at += 1000;
      w.api.notify("newest", "", { source: "page", key: "p3" });
      check("a row still listed after the rebuild is the same node",
            rowOf("older") === olderRow && rowOf("newer") === newerRow,
            [rowOf("older") === olderRow, rowOf("newer") === newerRow]);
      check("the new row goes above them",
            w.panelRows()[0].querySelector(".notice-title").textContent === "newest",
            w.panelRows().map((r) => r.text()));
      // One row was inserted above them, so each of the two moved down
      // exactly one place — the transform is each row's own displacement,
      // not its distance from the top.
      check("the rows it pushed down are drawn from where they were",
            olderRow.style.transform === `translateY(-${LAYOUT_ROW_H}px)` &&
              newerRow.style.transform === `translateY(-${LAYOUT_ROW_H}px)`,
            [olderRow.style.transform, newerRow.style.transform]);
      frames.splice(0).forEach((fn) => fn());
      check("and then hand the rest to the transition",
            olderRow.style.transform === "" && /transform 180ms/.test(olderRow.style.transition),
            [olderRow.style.transform, olderRow.style.transition]);
    } finally {
      if (realFrame === undefined) delete globalThis.requestAnimationFrame;
      else globalThis.requestAnimationFrame = realFrame;
    }
  }

  /* --- prefers-reduced-motion: the order changes, nothing slides -------- */
  {
    const frames = [];
    const realFrame = globalThis.requestAnimationFrame;
    const realMatch = globalThis.matchMedia;
    globalThis.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
    globalThis.matchMedia = (q) => ({ matches: /prefers-reduced-motion/.test(q) && /reduce/.test(q) });
    try {
      const w = build({ layout: true });
      const below = w.api.mk("notice", "below");
      w.api.noticeCardAdd(w.nodes.notices, below, BASE);
      const above = w.api.mk("notice", "above");
      w.api.noticeCardAdd(w.nodes.notices, above, BASE + 1000);
      check("the newer card still goes on top", w.strip()[0] === above,
            w.strip().map((c) => c.text()));
      check("and nothing is asked to move", !below.style.transform && !frames.length,
            [below.style.transform, frames.length]);
      w.api.notify("older", "", { source: "page", key: "m1" });
      w.clock.at += 1000;
      w.api.notify("newer", "", { source: "page", key: "m2" });
      w.api.noticePanelToggle(true);
      const rows = w.panelRows();
      check("the panel keeps the newest-first order",
            rows[0].querySelector(".notice-title").textContent === "newer",
            rows.map((r) => r.text()));
      w.clock.at += 1000;
      w.api.notify("newest", "", { source: "page", key: "m3" });
      check("a pushed row carries no transform under reduced motion",
            w.panelRows().every((r) => !r.style.transform),
            w.panelRows().map((r) => r.style.transform));
    } finally {
      if (realFrame === undefined) delete globalThis.requestAnimationFrame;
      else globalThis.requestAnimationFrame = realFrame;
      if (realMatch === undefined) delete globalThis.matchMedia;
      else globalThis.matchMedia = realMatch;
    }
  }

  /* --- a kept row never keeps stale wording ----------------------------- */
  {
    // Keeping a node is what lets its move be animated; what it must not do
    // is keep the wording the node was built with. These two hold the other
    // half of the key: a row whose own state moved (read, ★, settled) has to
    // be drawn again even though its id is unchanged.
    const w = build();
    w.api.notify("row", "", { source: "page", key: "s1" });
    w.api.noticePanelToggle(true);
    const before = w.panelRows()[0];
    check("an unread history row offers Mark read", !!w.press(before, "Mark read"), before.text());
    w.press(before, "Mark read").click();
    const after = w.panelRows()[0];
    check("once read, the row offers Mark unread",
          !!w.press(after, "Mark unread"), after.text());
    check("and is drawn as read", after.classList.contains("read"),
          after.className);
    // The same for a waiting request: marking it read moves it under "Read,
    // still open", so a kept node would be left in the waiting list saying
    // Mark read while the list says it has been read.
    w.api.gatePending.spawn = [gateRec("spawn", "sp-1")];
    w.api.gateHistoryOpen("spawn", "sp-1", "spawn asked", "", {});
    // The request is on the Waiting tab; the panel opened on History.
    w.api.noticePanelTabSet("waiting");
    const gateRow = () => w.panelRows().find((r) => r.classList.contains("pending"));
    check("a waiting request offers Mark read", !!w.press(gateRow(), "Mark read"),
          gateRow().text());
    w.press(gateRow(), "Mark read").click();
    check("once read it offers Mark unread",
          !!w.press(gateRow(), "Mark unread"), gateRow().text());
    check("and is dimmed as read", gateRow().classList.contains("read"),
          gateRow().className);
    check("under its own heading", /Read, still open \(1\)/.test(w.panel()), w.panel());
  }
  {
    // The same half of the key for a waiting request's row: the request's own
    // fields decide what the row says, so a poll that moves one of them must
    // draw the row again. A kept node would go on saying the old thing while
    // the daemon holds the new one.
    const w = build();
    w.gate.restart = restartRec();
    await w.api.refreshRestartGate();
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    const row = () => w.panelRows().find((r) => r.classList.contains("pending"));
    check("the restart row says nothing about extensions yet",
          !!row() && !/extended/.test(row().text()), row() && row().text());
    // +5 min from the panel, then the poll that returns the moved record.
    w.press(w.nodes["notice-panel-body"], "+5 min").click();
    await new Promise((r) => setImmediate(r));
    await w.api.refreshRestartGate();
    check("after the extension the row says how many it has taken",
          /extended 1×/.test(row().text()), row().text());
  }

  /* --- every card names its kind and goes through one door ------------ */
  {
    const calls = [];
    for (let i = src.indexOf("notify("); i >= 0; i = src.indexOf("notify(", i + 1)) {
      if (/function\s+$/.test(src.slice(Math.max(0, i - 9), i)) || /[\w.]$/.test(src[i - 1] || "")) continue;
      let depth = 0;
      let j = i + "notify".length;
      for (; j < src.length; j += 1) {
        if (src[j] === "(") depth += 1;
        else if (src[j] === ")" && --depth === 0) break;
      }
      const call = src.slice(i, j + 1);
      if (/^notify\(\)/.test(call)) continue;   // prose: "notify()"
      calls.push(call);
    }
    // One call replays another: noticeStandingLate puts back a notice held
    // while the page loaded with the options of the original call, which
    // named its kind (claunch-q9hod). It is the only call allowed to forward
    // `call.o`, and there is exactly one.
    const replay = calls.filter((c) => /^notify\(call\.title, call\.sub, Object\.assign\(\{\}, call\.o,/.test(c));
    check("the late put-back is the one call that forwards another's kind", replay.length === 1,
          replay.map((c) => c.slice(0, 80)));
    const named = calls.filter((c) => !replay.includes(c));
    calls.length = 0;
    calls.push(...named);
    const bare = calls.filter((c) => !/source:\s*"\w+"/.test(c));
    check("every notify() call names its kind", calls.length > 10 && !bare.length,
          bare.map((c) => c.slice(0, 80)));
    const kinds = new Set(build().api.NOTICE_SOURCES.map((s) => s.id));
    const unknown = calls.map((c) => (c.match(/source:\s*"(\w+)"/) || [])[1]).filter((k) => !kinds.has(k));
    check("and the kind is one NOTICE_SOURCES lists", !unknown.length, unknown);
    const section = slice("/* notices — the page's own voice",
                          "pollTimer = setInterval(pollTick, DASHBOARD_POLL_MS);");
    const direct = section.split("\n").filter((l) => /host\.appendChild\(node\)/.test(l));
    check("a card reaches the strip only through noticeCardAdd", direct.length === 1,
          direct);
    check("chat's toast is recorded through the page's notices",
          /claunchNotices/.test(fs.readFileSync(path.join(STATIC, "chat.js"), "utf8")) &&
            /window\.claunchNotices\s*=/.test(src));
  }

  /* --- hiding a kind (claunch-efpoi.1) --------------------------------- */
  {
    const storage = memoryStorage();
    const w = build({ storage });
    w.api.noticeSourceSet("thread", false);
    check("the choice is kept in this browser",
          storage.getItem("claunch.noticeSourcesHidden") === JSON.stringify(["thread"]),
          storage.getItem("claunch.noticeSourcesHidden"));
    w.api.notify("s1 replied", "hello", { source: "thread", key: "t1", session: "s1" });
    check("a hidden kind puts up no card", w.strip().length === 0, w.said());
    check("and is still recorded", w.api.noticeHistory.some((e) => e.title === "s1 replied"));
    check("and is not on the bell", w.badge() === "", w.badge());
    w.api.notify("copy failed", "", { source: "page", key: "c1" });
    w.api.noticePanelToggle(true);
    check("the panel leaves the hidden kind out", !/s1 replied/.test(w.panel()) && /copy failed/.test(w.panel()),
          w.panel());
    check("and says how much it leaves out", /1 kind\(s\) hidden · 1 row\(s\) not shown/.test(w.panel()),
          w.panel());
    w.api.gatePending.spawn = [gateRec("spawn", "s-h")];
    w.api.gateHistoryOpen("spawn", "s-h", "spawn hidden", "", {});
    w.api.noticeBellPaint();
    const before = w.badge();
    w.api.noticeSourceSet("spawn", false);
    check("a hidden gate kind is off the bell", before === "2" && w.badge() === "1",
          [before, w.badge()]);
    check("the panel names the requests still waiting in it", /1 request\(s\) of them still waiting/.test(w.panel()),
          w.panel());
    w.api.noticeSettingsToggle(true);
    const settings = w.nodes["notice-settings-body"].text();
    check("the settings list every kind", w.api.NOTICE_SOURCES.every((s) => settings.includes(s.label)),
          settings);
    check("a hidden gate kind says what happens when nobody answers",
          /a child request is created as asked, a top-level request is created as the asker's child/.test(settings), settings);

    const again = build({ storage });
    again.api.notify("s2 replied", "", { source: "thread", key: "t2" });
    check("the choice survives a reload", again.strip().length === 0, again.said());
    again.api.noticeSourceSet("thread", true);
    again.api.noticePanelToggle(true);
    check("showing the kind again brings back what came meanwhile", /s2 replied/.test(again.panel()),
          again.panel());
    check("the panel has its settings press and overlay",
          /id="notice-panel-settings"/.test(html) && /id="notice-settings"/.test(html));
  }
  /* --- what hides a kind, one guard at a time (claunch-efpoi.1) -------
     Each check below is the one that fails when its guard is taken out
     of app.js; the review that asked for them removed each guard and saw
     the checks above still pass. */
  {
    const w = build();
    w.api.noticeSourceSet("goto", false);
    check("a hidden gate kind's request is hidden though nobody put it away",
          w.api.gateIsHidden("goto", "g1") === true && w.api.gateIsHidden("kill", "k1") === false);
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    check("a hidden gate kind's refresh draws no card", w.strip().length === 0, w.said());
    w.api.noticeBellPaint();
    const title = w.nodes["notice-bell"].title;
    check("the bell names the requests waiting in a hidden kind",
          /1 waiting in kinds you hid/.test(title), title);
    check("and counts none of them as read, still open", !/read, still open/.test(title), title);
    check("nor on its number", w.badge() === "", w.badge());
  }
  {
    const w = build();
    const of = (entry) => w.api.noticeSourceOf(entry);
    check("an old row is placed by what it carries",
          of({ gate: { type: "spawn", rid: "s1" } }) === "spawn" &&
            of({ target: { thread: "th-1" } }) === "thread" &&
            of({ target: { qa: "q-1" } }) === "qa" &&
            of({ target: {} }) === "page" && of({}) === "page" &&
            of({ gate: { type: "bogus" } }) === "page",
          [of({ gate: { type: "spawn" } }), of({ target: { thread: "th-1" } }),
           of({ target: { qa: "q-1" } }), of({ gate: { type: "bogus" } })]);
    check("a named kind wins, an unknown one falls back",
          of({ source: "chat", target: { thread: "th-1" } }) === "chat" &&
            of({ source: "bogus", target: { qa: "q-1" } }) === "qa");
  }
  {
    const w = build();
    w.api.notify("odd", "", { source: "bogus", key: "o1" });
    check("a kind NOTICE_SOURCES does not list is recorded as the page's",
          w.api.noticeHistory[0].source === "page", w.api.noticeHistory[0]);
    let threw = null;
    let got;
    try { got = w.api.noticeGateRefresh("qa"); } catch (e) { threw = String(e); }
    check("a notice kind has no gate refresh to run", threw === null && got === null, threw);
    check("nor does an unknown one", w.api.noticeGateRefresh("bogus") === null);
  }
  {
    const storage = memoryStorage();
    const w = build({ storage });
    const onStorage = w.listeners.window.storage;
    check("the page listens for another tab's choice", typeof onStorage === "function");
    w.api.noticeSourceSet("spawn", false);
    onStorage({ key: "claunch.noticeHistory", newValue: "[]" });
    check("another key's change leaves the hidden kinds alone",
          w.api.gateIsHidden("spawn", "x") === true);
    onStorage({ key: "claunch.noticeSourcesHidden", newValue: JSON.stringify(["bogus", "thread"]) });
    check("another tab's choice is taken", w.api.gateIsHidden("spawn", "x") === false);
    w.api.notify("s1 replied", "", { source: "thread", key: "t1" });
    w.api.noticePanelToggle(true);
    w.api.noticePanelPaint();
    check("and a kind it names that this page lacks is dropped",
          /1 kind\(s\) hidden/.test(w.panel()), w.panel());
  }
  {
    const w = build();
    const onKey = w.listeners.document.keydown;
    check("the page listens for Escape", typeof onKey === "function");
    w.api.noticePanelToggle(true);
    w.api.noticeSettingsToggle(true);
    const open = (id) => !w.nodes[id].classList.contains("hidden");
    onKey({ key: "Escape" });
    check("Escape closes the settings first", !open("notice-settings") && open("notice-panel"),
          [open("notice-settings"), open("notice-panel")]);
    onKey({ key: "Escape" });
    check("and the panel next", !open("notice-panel"));
  }
  /* --- mesh join requests from other machines (claunch-efpoi.2) ------ */
  {
    const w = build();
    const joinRec = (extra) => ({
      mesh: "m", id: "req-1", machine: "pcB", session: "sb", handle: "bob",
      role: "worker", requested_at: new Date(BASE).toISOString(), attach: false,
      ...(extra || {}),
    });
    // Two meshes may each hold a request of the same id.
    w.gate.meshjoin = [joinRec(), joinRec({ mesh: "n", machine: "pcC", session: "", attach: true })];
    await w.api.refreshMeshJoinGate();
    check("each mesh's join request draws its own card", w.strip().length === 2, w.said());
    check("the card names who asks and which mesh",
          /bob asks to join mesh m/.test(w.said()) && /pcB\/sb as worker/.test(w.said()), w.said());
    check("an attach request says it is a daemon",
          /daemon pcC asks to attach to mesh n/.test(w.said()), w.said());
    check("the bell counts both", w.badge() === "2", w.badge());
    check("the history keys them by mesh and id",
          ["m/req-1", "n/req-1"].every((rid) =>
            w.api.noticeHistory.some((e) => e.gate && e.gate.type === "meshjoin" && e.gate.rid === rid)),
          w.api.noticeHistory.map((e) => e.gate));
    const card = w.strip().find((c) => /mesh m/.test(c.text()));
    w.press(card, "Approve").click();
    await new Promise((r) => setImmediate(r));
    check("Approve calls the mesh's own request route",
          w.apiCalls.includes("/api/mesh/m/requests/req-1/approve"), w.apiCalls);
    check("and the answered card goes", w.strip().length === 1, w.said());

    w.gate.meshjoin = [joinRec({ mesh: "n" })];
    await w.api.refreshMeshJoinGate();
    w.api.noticePanelToggle(true);
    w.api.setPanelTab("waiting");
    await new Promise((r) => setImmediate(r));
    const row = w.panelRows().find((r) => r.classList.contains("pending") && /mesh n/.test(r.text()));
    check("the panel lists the waiting request", !!row, w.panel());
    w.press(row, "Deny").click();
    await new Promise((r) => setImmediate(r));
    check("Deny in the panel calls the deny route",
          w.apiCalls.includes("/api/mesh/n/requests/req-1/deny"), w.apiCalls);
    w.gate.meshjoin = [];
    await w.api.refreshMeshJoinGate();
    check("a request gone from the poll settles its history row",
          w.api.noticeHistory.filter((e) => e.gate && e.gate.type === "meshjoin")
            .every((e) => e.status !== "pending"),
          w.api.noticeHistory.filter((e) => e.gate).map((e) => [e.gate.rid, e.status]));
  }
  /* --- the dashboard poll refreshes every gate kind (claunch-efpoi.2) --
     Without it a kind's card and bell count come only once the panel is
     opened; the mesh join gate shipped that way at first. */
  {
    const w = build();
    const called = [];
    for (const s of w.api.NOTICE_SOURCES) {
      if (s.gate) s.refresh = () => { called.push(s.id); return null; };
    }
    w.api.noticeGatePoll();
    const want = w.api.NOTICE_SOURCES.filter((s) => s.gate && s.id !== "ask").map((s) => s.id);
    check("the poll refreshes every gate kind but the one another feed keeps",
          JSON.stringify(called) === JSON.stringify(want), [called, want]);
    check("only the run gates are left to their own feed",
          w.api.NOTICE_SOURCES.filter((s) => s.polled === false).map((s) => s.id).join() === "ask");
    const tick = slice("async function pollTick(", "pollTimer = setInterval(pollTick");
    check("pollTick takes its gates from that list", /\.\.\.noticeGatePoll\(\)/.test(tick) &&
          !/refresh(Restart|Goto|Reposync|Resume|Kill|Spawn|Nudge|MeshJoin)Gate\(\)/.test(tick));
  }
  {
    const w = build();
    w.api.noticeSourceSet("meshjoin", false);
    w.gate.meshjoin = [{ mesh: "m", id: "req-1", machine: "pcB", session: "sb",
                         handle: "bob", requested_at: new Date(BASE).toISOString() }];
    await w.api.refreshMeshJoinGate();
    check("a hidden mesh join kind draws no card", w.strip().length === 0, w.said());
  }
  /* --- when it arrived, and how long ago that was (claunch-egqrq) -------
     The corner card and the panel's rows both end with the pair: the clock
     reading of the moment the notice reached this browser and the age of
     it. A sticky card can sit for an hour, so the age is redrawn by the
     page's own one-second tick (noticeAgesPaint) instead of at repaint
     time; the clock reading beside it keeps the same value throughout. */
  {
    const w = build();
    w.api.notify("daemon restarted", "a different daemon answered",
                 { source: "daemon", sticky: true });
    const card = w.strip()[0];
    const foot = card && card.children[card.children.length - 1];
    const stamp = new Date(BASE).toLocaleTimeString();
    check("a card ends with the arrival and its age",
          !!foot && foot.classList.contains("notice-when") &&
          foot.text().trim() === `${stamp} · 0s ago`, foot && foot.text());
    check("the pair sits below what the card is about",
          !!foot && card.children.indexOf(foot) === card.children.length - 1 &&
          card.children.some((c) => c.textContent === "daemon restarted"),
          card && card.children.map((c) => c.className));
    w.clock.at = BASE + 95000;
    w.api.noticeAgesPaint();
    check("the age moves with the clock, without a repaint",
          foot.text().trim() === `${stamp} · 1m ago`, foot.text());
    w.clock.at = BASE + 3 * 3600 * 1000 + 5 * 60 * 1000;
    w.api.noticeAgesPaint();
    check("an hours-old card says hours and minutes",
          foot.text().trim() === `${stamp} · 3h05m ago`, foot.text());
    // A clock set backwards (another tab, a corrected machine time) must not
    // put a negative age on a card.
    w.clock.at = BASE - 60000;
    w.api.noticeAgesPaint();
    check("a card older than the clock says 0s rather than a negative age",
          foot.text().trim() === `${stamp} · 0s ago`, foot.text());
  }
  {
    const w = build();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    const card = w.strip()[0];
    const foot = card && card.children[card.children.length - 1];
    check("a gate card carries the pair too, below its buttons",
          !!foot && foot.classList.contains("notice-when") &&
          /· 0s ago$/.test(foot.text().trim()), foot && foot.text());
    w.api.noticePanelToggle(true);
    w.api.noticePanelTabSet("waiting");
    const waiting = w.panelRows().find((r) => r.classList.contains("pending"));
    const rowFoot = waiting && waiting.querySelector(".notice-when");
    check("a waiting request's panel row ends with the pair",
          !!rowFoot && /· 0s ago$/.test(rowFoot.text().trim()),
          rowFoot && rowFoot.text());
    w.api.notify("plain result", "copied", { source: "page" });
    // History rows are on their own tab (claunch-slab3).
    w.api.noticePanelTabSet("history");
    const hist = w.panelRows().find((r) => !r.classList.contains("pending"));
    const histFoot = hist && hist.querySelector(".notice-when");
    check("a history row carries the pair as well",
          !!histFoot && /· 0s ago$/.test(histFoot.text().trim()),
          histFoot && histFoot.text());
    w.gate.goto = [];
    await w.api.refreshGotoGate();
    w.api.noticePanelPaint();
    const whens = w.panelRows()
      .map((r) => r.querySelector(".notice-when"))
      .filter(Boolean).map((n) => n.text().trim());
    check("a settled row keeps its age and names when it ended",
          whens.some((t) => /· ended /.test(t)), whens);
  }

  /* --- more waiting requests than the cap (claunch-qnq1c) ----------------
     133 asks pending against a 100-row history: the cap took the oldest
     pending rows out, the next feed found them missing and wrote them again,
     and those pushed the next ones out. Every feed re-recorded 33+ rows, each
     a whole-history localStorage write and a fresh `at` (so its card's age
     restarted at 0s) -- 53 writes of 65 kB a second on the live dashboard. */
  {
    const w = build();
    const asks = Array.from({ length: 133 }, (_, i) => ({
      id: `ask2-${i}`, session: `s${i}`, cwd: `/w/s${i}`, scope: `s${i}`,
      workflow: "improv-worker-v2", version: 2, kind: "ask", label: "landing-review",
      prompt: "land it?", presses: [] }));
    w.api.runGateSync(asks, []);
    const pendingRows = () => w.api.noticeHistory.filter((e) => e.gate && e.status === "pending");
    check("every waiting request keeps its row past the cap",
          pendingRows().length === 133, pendingRows().length);
    const stamps = new Map(w.api.noticeHistory.map((e) => [e.id, e.at]));
    let writes = 0;
    const setItem = w.storage.setItem;
    w.storage.setItem = (k, v) => { if (k === "claunch.noticeHistory") writes += 1; setItem(k, v); };
    w.api.runGateSync(asks.map((r) => ({ ...r })), []);
    w.api.runGateSync(asks.map((r) => ({ ...r })), []);
    check("a feed that brings nothing new writes no history",
          writes === 0, writes);
    check("and leaves every row as it was",
          w.api.noticeHistory.length === 133 &&
            w.api.noticeHistory.every((e) => stamps.get(e.id) === e.at),
          w.api.noticeHistory.length);
    /* Ordinary history has its own budget (claunch-0z1ij.4). The cap counts
       the rows it can trim, not the length of the array: while it counted the
       length, 133 waiting requests spent the whole 100-row budget and these
       five replies trimmed down to the one newest row -- the History section,
       which is where a thread reply lands, showed nothing at all. */
    for (let i = 0; i < 5; i += 1) w.api.notify(`reply${i}`, "", { key: `reply${i}` });
    const ordinaryRows = () =>
      w.api.noticeHistory.filter((e) => !(e.gate && e.status === "pending"));
    check("ordinary history keeps its own budget past the cap",
          ordinaryRows().length === 5 && pendingRows().length === 133 &&
            w.api.noticeHistory.length === 138,
          { ordinary: ordinaryRows().length, pending: pendingRows().length,
            total: w.api.noticeHistory.length });
    // Once they settle they are ordinary rows again, and the next row trims
    // the history back to the cap.
    w.api.runGateSync([], []);
    w.api.notify("after", "", { key: "after" });
    check("settled rows give way to the cap again",
          w.api.noticeHistory.length === 100 && w.api.noticeHistory[0].title === "after",
          w.api.noticeHistory.length);
  }

  /* --- a gate's age is when it opened, not when we first saw it --------
     (claunch-l9znm.1)

     The rail now carries `opened_at` (epoch seconds, the daemon's clock) for
     a run that started waiting on a person. The card's age counts from it,
     so a request that has stood an hour says so the first time this browser
     opens, and a row written again reads the same age rather than restarting
     at 0s. A kind the daemon cannot date carries none, and its age stays the
     arrival — what every card did before this. */
  {
    const w = build();
    // The rail answer's `opened_at` is epoch seconds; the row keeps that
    // number as it came, so a poll that brings the same answer writes nothing.
    const openRec = (atMs, id) => ({
      id: `ask-${id}`, session: `s-${id}`, cwd: `/w/${id}`, scope: `s-${id}`,
      workflow: "improv-worker-v2", version: 2, kind: "ask", label: "landing-review",
      prompt: "land it?", presses: [], opened: atMs === undefined ? undefined : atMs / 1000 });

    // One hour old, seen for the first time on this page.
    const hourAgo = BASE - 3600e3;
    const hourAgoSecs = hourAgo / 1000;
    w.api.runGateSync([openRec(hourAgo, "old")], []);
    const card = () => w.strip().find((c) => /landing-review/.test(c.text()));
    let when = card() && card().querySelector(".notice-when");
    check("a request that opened an hour ago says an hour, the first time we see it",
          !!when && /1h00m ago/.test(when.text()), when && when.text());
    const row = w.api.noticeHistory.find((e) => e.gate && e.gate.rid === "ask-old");
    check("the row keeps both stamps: when it arrived, and when it opened",
          !!row && row.at === BASE && row.opened === hourAgoSecs,
          row && { at: row.at, opened: row.opened });

    // A daemon that answers without the stamp leaves the age as the arrival.
    w.api.runGateSync([openRec(undefined, "plain")], []);
    const plain = w.strip().find((c) => /s-plain/.test(c.text()));
    const plainWhen = plain && plain.querySelector(".notice-when");
    check("a request the run cannot date still counts from its arrival",
          !!plainWhen && /· 0s ago/.test(plainWhen.text()), plainWhen && plainWhen.text());

    // The row written before the stamp arrived takes it on a later poll, and
    // the card already on screen is re-aged without being rebuilt.
    w.clock.at += 5000;
    w.api.runGateSync([openRec(hourAgo, "plain")], []);
    const plainRow = w.api.noticeHistory.find((e) => e.gate && e.gate.rid === "ask-plain");
    check("a row written before the stamp takes it on a later poll",
          plainRow && plainRow.opened === hourAgoSecs, plainRow && plainRow.opened);
    const reaged = plain && plain.querySelector(".notice-when");
    check("and the card already on screen is re-aged in place, not rebuilt",
          !!reaged && /1h00m ago/.test(reaged.text()), reaged && reaged.text());
    check("the same card node is still the one on screen",
          w.strip().includes(plain));

    // A row rewritten from the same answer does not restart the age.
    w.clock.at += 3000;
    w.api.runGateSync([openRec(hourAgo, "old")], []);
    const again = card() && card().querySelector(".notice-when");
    check("a feed that writes the row again does not reset its age",
          !!again && /1h00m ago/.test(again.text()), again && again.text());

    // Older browsers' rows (no `opened`) still read their arrival.
    w.api.gateHistorySettle("ask", "ask-old", "answered");
    const settledRow = w.api.noticeHistory.find((e) => e.gate && e.gate.rid === "ask-old");
    check("a settled row keeps the stamp it opened with",
          !!settledRow && settledRow.opened === hourAgoSecs && settledRow.status !== "pending",
          settledRow && { opened: settledRow.opened, status: settledRow.status });
  }

  /* --- the correction reaches the age the card shows -------------------
     (claunch-l9znm.1, review: s597-rev and s648-rev)

     Every check above runs with the two clocks agreeing, which is why this
     one exists: with the skew at 0, `openedOnThisClock` can drop the
     correction entirely — or add it with the wrong sign — and every other
     age check still passes. The correction is only worth having if a page
     whose clock is off by minutes still shows the age the request actually
     has, so the reading is set to a real value here and the age is asserted
     against it.

     The page's clock is 300 s ahead of the daemon's (skew +300). A request
     the daemon stamped an hour ago reads 1h05m on this page's clock, so the
     correction must take the 5 minutes back: 1h00m. Adding it would say
     1h10m, and dropping it would say 1h05m — all three are distinguishable. */
  {
    const w = build();
    w.api.setRailSkew(300);
    const openRec = (atMs, id) => ({
      id: `ask-${id}`, session: `s-${id}`, cwd: `/w/${id}`, scope: `s-${id}`,
      workflow: "improv-worker-v2", version: 2, kind: "ask", label: "landing-review",
      prompt: "land it?", presses: [], opened: atMs / 1000 });
    // The stamp is on the daemon's clock: an hour before *its* now, which is
    // this page's now minus the skew. So on this page's clock it reads as
    // 1h05m old, and the corrected age is 1h00m.
    const daemonNow = w.clock.at / 1000 - 300;
    const stampSecs = daemonNow - 3600;
    w.api.runGateSync([openRec(stampSecs * 1000, "skewed")], []);
    const card = w.strip().find((c) => /landing-review/.test(c.text()));
    const when = card && card.querySelector(".notice-when");
    check("a page whose clock runs ahead still shows the request's real age",
          !!when && /1h00m ago/.test(when.text()), when && when.text());

    // The same stamp through `gateSeenAt`, the other reader of the row.
    check("and the reading behind it is corrected the same way",
          Math.abs(w.api.gateSeenAt("ask", "ask-skewed") - (stampSecs + 300) * 1000) < 2,
          w.api.gateSeenAt("ask", "ask-skewed"));

    // A page running behind corrects the other direction on the same stamp.
    w.api.setRailSkew(-300);
    const behind = w.api.openedOnThisClock(stampSecs);
    check("a page behind the daemon corrects in the other direction",
          Math.abs(behind - (stampSecs - 300) * 1000) < 2, behind);
  }

  /* --- the waiting list re-orders when a stamp arrives late ------------
     (claunch-l9znm.1)

     A row written before the answer carried `opened` sits in the panel by
     its arrival. When a later poll brings the stamp, the row's place in
     "Waiting on you" moves to where it now belongs — the list is ordered by
     the same stamp it shows, so a card that has waited an hour must not stay
     below one that arrived a minute ago just because this browser saw it
     first. That move is the intent, and this pins it so it is not later read
     as a glitch. */
  {
    const w = build();
    w.api.noticePanelToggle(true);
    w.api.noticePanelTabSet("waiting");
    const rec = (id, opened) => ({
      id: `ask-${id}`, session: `s-${id}`, cwd: `/w/${id}`, scope: `s-${id}`,
      workflow: "improv-worker-v2", version: 2, kind: "ask", label: "landing-review",
      prompt: "land it?", presses: [], opened });
    // "new" arrives and is seen first; "old" has actually waited longer but
    // its answer carries no stamp yet.
    w.api.runGateSync([rec("new", undefined)], []);
    w.clock.at += 1000;
    w.api.runGateSync([rec("new", undefined), rec("old", undefined)], []);
    const order = () => w.panelRows().filter((r) => r.classList.contains("pending"))
      .map((r) => (r.text().match(/s-(new|old)/) || [])[1]);
    check("without stamps the list falls back to arrival, newest first",
          order().join(",") === "old,new", order());

    w.clock.at += 1000;
    w.api.runGateSync([rec("new", (BASE - 7200e3) / 1000), rec("old", (BASE - 60e3) / 1000)], []);
    check("a stamp that arrives late moves its row to where it now belongs",
          order().join(",") === "old,new", order());
  }
  /* --- the clock correction does not jitter every age ---------------
     (claunch-l9znm.1)

     A gate's `opened_at` is the daemon's clock and the age is measured on
     this page's, so the difference is subtracted. Each answer's `now` is
     stamped before it travels, so a fresh reading is the true difference
     plus that poll's latency — and latency only ever pushes a reading up.
     Taking the smallest converges on the true difference; taking each one
     fresh would move every card's age by the jitter, poll after poll. */
  {
    const w = build();
    // BASE is this page's clock in ms; railSkewOf speaks epoch seconds.
    const now = () => w.clock.at / 1000;
    // The daemon stamped `now` before the answer travelled, so the reading is
    // the true difference plus that poll's latency: latency only adds.
    const a = w.api.railSkewOf(now() - 5.0, null);    // page 5 s ahead of the daemon
    check("the first reading is taken as it is", Math.abs(a - 5) < 1e-6, a);
    // An answer that sat 300 ms longer in flight reads 300 ms higher; the
    // smaller of the two is kept.
    const b = w.api.railSkewOf(now() - 5.3, a);
    check("a slower answer does not move the correction", b === a, b);
    // A faster answer reads lower, and that is the true difference.
    const c = w.api.railSkewOf(now() - 5.0 + 0.2, a);
    check("a faster answer tightens it", Math.abs(c - 4.8) < 1e-6, c);
    // No `now` at all leaves it where it was.
    check("an answer without a clock leaves it as it was",
          w.api.railSkewOf(undefined, c) === c, w.api.railSkewOf(undefined, c));
    check("and so does one with no clock this page can use",
          w.api.railSkewOf(0, c) === c, w.api.railSkewOf(0, c));
  }
  /* --- a clock that is stepped is followed, not waited out -----------
     (claunch-l9znm.1)

     A minimum only ever falls, so it cannot follow a clock that moves the
     other way — an NTP correction, or the machine waking from sleep — and
     every card's age would stay off by the step for the life of the page.
     A reading that exceeds the minimum by more than RAIL_SKEW_JUMP (30 s)
     is a step and is taken as the new value; latency never reaches that
     far. Reconnecting to the daemon drops the reading outright, since that
     is the other moment both clocks may have moved. */
  {
    const w = build();
    // A reading of `r` seconds: the daemon stamped its `now` this far from
    // this page's clock. (base - r, because the reading is page minus daemon.)
    const now = () => w.clock.at / 1000;
    const answer = (r, known) => w.api.railSkewOf(now() - r, known);
    // The page and the daemon agree to within a second, as they usually do.
    const a = answer(1, null);
    check("the correction starts where the first answer puts it",
          Math.abs(a - 1) < 1e-6, a);
    // Then the daemon's clock is stepped back a minute: every reading now
    // sits 60 s higher than the minimum, which no latency produces.
    const b = answer(61, a);
    check("a step this large is followed rather than held",
          Math.abs(b - 61) < 1e-6, b);
    // Below the threshold it is still latency, and the minimum still wins.
    check("a gap under the threshold is still treated as latency",
          answer(61.3, b) === b, answer(61.3, b));
    check("and a faster answer still tightens it",
          Math.abs(answer(60.9, b) - 60.9) < 1e-6, answer(60.9, b));

    // Reconnecting drops it: the next answer is authoritative, whichever
    // direction it moves, and until it lands there is no correction at all.
    w.api.noteRailReconnect();
    check("reconnecting drops the correction", w.api.railSkew === null,
          w.api.railSkew);
    check("and until the next answer a stamp is read raw",
          Math.abs(w.api.openedOnThisClock(1000) - 1000e3) < 1e-6,
          w.api.openedOnThisClock(1000));
    const d = answer(30, w.api.railSkew);
    check("the first answer after it is taken as it is",
          Math.abs(d - 30) < 1e-6, d);
  }
  /* --- a page that has not read the clock yet does not start at zero -----
     (claunch-l9znm.1, review round 3)

     `0` is not a neutral starting value: it is a reading, and it is the
     smallest one possible. A page whose clock runs ahead of its daemon's
     reads a positive difference, so a 0 minimum can never be replaced and
     every card is aged by the whole difference. The initial value has to be
     "no reading yet" (`null`), which `railSkewOf` takes the first answer's
     value for and `openedOnThisClock` reads as no correction. */
  {
    const w = build();
    const now = () => w.clock.at / 1000;
    check("a page that has not polled yet has no correction",
          w.api.railSkew === null, w.api.railSkew);
    check("and it reads a stamp raw until one arrives",
          Math.abs(w.api.openedOnThisClock(1000) - 1000e3) < 1e-6,
          w.api.openedOnThisClock(1000));
    // The page is 5 s ahead of the daemon: the reading is +5, not 0.
    const a = w.api.railSkewOf(now() - 5.0, w.api.railSkew);
    check("the first answer is taken as it is, in either direction",
          Math.abs(a - 5) < 1e-6, a);
    // An answer with no `now` (an older daemon, an error body) must not put
    // a 0 back where `null` was.
    check("an answer with no clock leaves `no reading yet` as it is",
          w.api.railSkewOf(undefined, null) === null,
          w.api.railSkewOf(undefined, null));
  }
  /* --- the criteria a notice carries (thread th-3b3470, 2026-10-30) ----

     The reader asked for a few consistent criteria instead of one card
     being ordered against another. The words are derived from what a notice
     already is (`fatal`, `blocking`, `urgent`, `expiring`) plus one a step
     declares (`deferrable`, from ask.criteria). The "Waiting on you" fold
     that read them was replaced by the panel's sub tabs (claunch-slab3,
     below); the vocabulary stays. */
  {
    const w = build();
    check("a gate is blocking", w.api.noticeCriteriaOf(
      { gateType: "restart", id: "r1" }).has("blocking"), null);
    check("a fatal notice is fatal", w.api.noticeCriteriaOf(
      { kind: "fatal", source: "fault" }).has("fatal"), null);
    check("an urgent gate is both blocking and urgent",
      ["blocking", "urgent"].every((c) =>
        w.api.noticeCriteriaOf({ gateType: "ask", urgent: true }).has(c)), null);
    check("a deadline within the window makes a gate expiring",
      w.api.noticeCriteriaOf({ gateType: "restart",
        deadline: new Date(BASE + 60000).toISOString() }).has("expiring"), w.clock.at);
    check("a far-off deadline does not",
      !w.api.noticeCriteriaOf({ gateType: "restart",
        deadline: new Date(BASE + 3600000).toISOString() }).has("expiring"), null);
    check("a plain notice carries no criterion",
      w.api.noticeCriteriaOf({ source: "thread", title: "reply" }).size === 0, null);
    check("deferrable is read off the record",
      w.api.noticeCriteriaOf({ gateType: "ask", criteria: ["deferrable"] })
        .has("deferrable"), null);
  }
  /* --- where a notice may appear, from the step's own words ------------
     (claunch-o1ubj, user in thread th-795435, 2026-11-09)

     Two more criteria say where a gate's notice belongs at all:
     `history-only` keeps the row in the notification history but raises no
     corner card, and `silent` puts it nowhere on the dashboard (the
     targeted-test skip door) — not in the strip, not in the history, not in
     the panel, not in the bell's count. The run page and the terminal strip
     still answer both; only this page's notices stop. A gate that declares
     neither behaves as every gate did before.

     Both fixtures name a step that nothing else matches by name: the two
     closing questions of improv-worker-v2 are quiet by name as well
     (checked further down), and a fixture using one of them here would test
     that match instead of the criteria. */
  {
    const w = build();
    const rec = (id, label, criteria) => ({
      id, session: "s1", cwd: "/w/s1", scope: "s1", version: 2, kind: "ask",
      label, prompt: `${label}?`, criteria, presses: [],
    });
    // The history-only gate is a v2 ask; the silent door is a v2 choose.
    const loud = rec("ask2-loud", "landing-review", []);
    const quiet = rec("ask2-quiet", "landing-decision", ["history-only"]);
    const mute = { ...rec("v2-skip", "test-skip-gate", ["silent"]), kind: "choose" };
    w.api.runGateSync([loud, quiet, mute], []);
    const hasRow = (rid) => w.api.noticeHistory.some(
      (e) => e.gate && String(e.gate.rid) === rid);
    check("an ordinary gate raises its card",
          w.api.cards.includes("run-gate-ask2-loud"), w.api.cards);
    check("history-only raises no corner card",
          !w.api.cards.includes("run-gate-ask2-quiet"), w.api.cards);
    check("history-only keeps its row in the notification history",
          hasRow("ask2-quiet"), w.api.noticeHistory);
    check("silent raises no corner card",
          !w.api.cards.includes("run-gate-v2-skip"), w.api.cards);
    check("silent writes no history row",
          !hasRow("v2-skip"), w.api.noticeHistory);
    // The bell counts the ordinary gate and the history-only one — the
    // history-only gate still waits on a person and is still listed — and
    // not the silent one, which this page shows nowhere.
    check("silent is counted by no bell badge", w.badge() === "2", w.badge());
    w.api.noticePanelToggle(true);
    check("the panel lists the history-only request", /landing-decision/.test(w.panel()),
          w.panel());
    check("the panel lists no row for the silent gate",
          !/test-skip-gate/.test(w.panel()), w.panel());
  }
  {
    // A card raised by an earlier poll comes down when the step turns
    // history-only, rather than standing because nothing swept it. A fresh
    // world: opening the panel puts every card away for good (claunch-paqfs).
    // The label is a step that declares nothing by name — the two closing
    // questions are matched by name below, so using one here would test that
    // match instead of the criteria being checked.
    const w = build();
    const quiet = { id: "ask2-quiet", session: "s1", cwd: "/w/s1", scope: "s1",
      version: 2, kind: "ask", label: "landing-review", prompt: "land it?",
      presses: [] };
    w.api.runGateSync([quiet], []);
    check("a gate that declares nothing raises its card",
          w.api.cards.includes("run-gate-ask2-quiet"), w.api.cards);
    w.api.runGateSync([{ ...quiet, criteria: ["history-only"] }], []);
    check("and loses it when the step declares history-only",
          !w.api.cards.includes("run-gate-ask2-quiet"), w.api.cards);
  }
  /* --- the two closing questions raise no notification at all ----------
     (user, 2026-11-12: `release-decision`·`end-decision` must not become a
     notification, and the ones already made go too)

     The workflow file now declares `criteria: [silent]` on both steps, which
     the block above already proves is quiet. But a run's chart is fixed when
     it starts (docs/cflow-v2.md 2.16): a run already standing on one of these
     steps carries the criteria it was compiled with and would keep raising
     cards. So the page also matches the step by name, within this workflow.
     Checked here: that match quietens a record carrying the OLD criteria
     (`deferrable`, `deferrable`+`history-only`), keeps a same-named step in
     another workflow untouched, and that the one-time purge drops the rows
     those old records wrote — and only those. */
  {
    const w = build();
    const rec = (id, label, criteria, workflow) => ({
      id, session: "s1", cwd: "/w/s1", scope: "s1", version: 2, kind: "ask",
      label, workflow: workflow === undefined ? "improv-worker-v2" : workflow,
      prompt: `${label}?`, criteria, presses: [],
    });
    // Exactly what an old chart put in the record: no `silent` anywhere.
    const ending = rec("ask2-end", "settle/end-decision/ask-pose", ["deferrable"]);
    const releasing = rec("ask2-rel", "settle/release-decision/ask-pose",
                          ["deferrable", "history-only"]);
    const other = rec("ask2-review", "landing-review", []);
    const namesake = rec("ask2-other", "settle/end-decision/ask-pose", [], "another-workflow");
    w.api.runGateSync([ending, releasing, other, namesake], []);
    const hasRow = (rid) => w.api.noticeHistory.some(
      (e) => e.gate && String(e.gate.rid) === rid);
    check("an old-chart end-decision record raises no card",
          !w.api.cards.includes("run-gate-ask2-end"), w.api.cards);
    check("an old-chart release-decision record raises no card",
          !w.api.cards.includes("run-gate-ask2-rel"), w.api.cards);
    check("neither writes a history row",
          !hasRow("ask2-end") && !hasRow("ask2-rel"), w.api.noticeHistory);
    check("an ordinary gate still raises its card",
          w.api.cards.includes("run-gate-ask2-review"), w.api.cards);
    check("a same-named step in another workflow is untouched",
          w.api.cards.includes("run-gate-ask2-other"), w.api.cards);
    // A record with no workflow at all (an older daemon, a harness fixture)
    // is not this workflow's either. Read alone, in a fresh world: the block
    // above shares one world, and a missing card there would not say which
    // check let it through.
    const lone = build();
    lone.api.runGateSync([{ id: "ask2-anon", session: "s5", cwd: "/w/s5", scope: "s5",
      version: 2, kind: "ask", label: "settle/end-decision/ask-pose", prompt: "end?",
      criteria: ["deferrable"], presses: [] }], []);
    check("the name match needs the workflow's name beside it",
          lone.api.cards.includes("run-gate-ask2-anon"), lone.api.cards);
    check("the bell counts only those two", w.badge() === "2", w.badge());
  }
  {
    // The one-time purge: rows an old chart already wrote are dropped, the
    // rows of other steps stay, and the marks keyed by the dropped ids go
    // with them. A second build over the same storage drops nothing more.
    const storage = memoryStorage();
    const row = (id, title, rid) => ({
      id, at: BASE, title, sub: "", kind: "warn", read: true,
      gate: { type: "ask", rid }, status: "pending",
    });
    storage.setItem("claunch.noticeHistory", JSON.stringify([
      row("h-end", "s1 waits on your answer: settle/end-decision/ask-pose", "ask2-e"),
      row("h-rel", "s2 waits on your answer: settle/release-decision/ask-pose", "ask2-r"),
      row("h-rev", "s3 waits on your answer: landing-review", "ask2-v"),
      { id: "h-plain", at: BASE, title: "daemon back", sub: "", kind: "" },
    ]));
    storage.setItem("claunch.noticeRead", JSON.stringify(
      ["ask:ask2-e", "ask:ask2-v"]));
    storage.setItem("claunch.noticeHidden", JSON.stringify(
      ["ask:ask2-r", "ask:ask2-v"]));
    storage.setItem("claunch.noticeRemind", JSON.stringify(
      { "ask:ask2-e": { type: "ask", rid: "ask2-e", since: BASE, after: 3600000,
                        due: BASE + 3600000 } }));
    const w = build({ storage });
    const titles = w.api.noticeHistory.map((e) => e.title);
    check("the closing questions' old rows are gone",
          !titles.some((t) => /end-decision/.test(t) || /release-decision/.test(t)), titles);
    check("other rows stay", titles.length === 2 &&
          titles.some((t) => /landing-review/.test(t)) &&
          titles.some((t) => /daemon back/.test(t)), titles);
    check("the dropped rows' read marks go with them",
          storage.getItem("claunch.noticeRead") === JSON.stringify(["ask:ask2-v"]),
          storage.getItem("claunch.noticeRead"));
    check("the dropped rows' hidden marks go with them",
          storage.getItem("claunch.noticeHidden") === JSON.stringify(["ask:ask2-v"]),
          storage.getItem("claunch.noticeHidden"));
    check("the dropped rows' reminders go with them",
          storage.getItem("claunch.noticeRemind") === JSON.stringify({}),
          storage.getItem("claunch.noticeRemind"));
    check("the purge is marked done", !!storage.getItem("claunch.noticeQuietDecisions"),
          storage.getItem("claunch.noticeQuietDecisions"));
    // The pass says what it did: a purge with no record of its own work
    // cannot be told from one that never ran (claunch-vdjds review).
    const report = JSON.parse(storage.getItem("claunch.noticeQuietDecisionsPurge") || "null");
    check("the purge reports how many rows it removed, and how many it kept",
          !!report && report.removed === 2 && report.kept === 2, report);
    check("the report carries when the pass ran", !!report && report.at > 0, report);
    // A row written after the purge is not swept by it: the marker holds.
    storage.setItem("claunch.noticeHistory", JSON.stringify([
      row("h-keep", "s4 waits on your answer: settle/end-decision/ask-pose", "ask2-x"),
    ]));
    const w2 = build({ storage });
    check("a later build does not purge again",
          w2.api.noticeHistory.length === 1, w2.api.noticeHistory);
    const keptReport = JSON.parse(
      storage.getItem("claunch.noticeQuietDecisionsPurge") || "null");
    check("and does not overwrite the report of the pass that did run",
          !!keptReport && keptReport.removed === 2, keptReport);
  }
  /* --- the purge's report describes the pass that finished --------------
     (claunch-vdjds.1)

     The report is the pass's own record, so its numbers have to be the
     cleanup's numbers. The block above only reads the values, and a pass
     that wrote the report before touching the stores leaves those values
     correct: the defect shows up only when a write fails, or when the order
     is read. So this block observes the writes themselves.

     `noticeSave` swallows a failed `setItem` — that is deliberate, a page
     that cannot persist keeps working from memory — so a report written
     regardless of whether the stores took their writes claims rows this
     page still shows. Both halves are checked: the order on the two paths
     (rows to drop, and nothing to drop), and what happens when a write is
     refused. */
  {
    const row = (id, title, rid) => ({
      id, at: BASE, title, sub: "", kind: "warn", read: true,
      gate: { type: "ask", rid }, status: "pending",
    });
    // A storage that records the order of `setItem` calls and can refuse the
    // ones a test names. Refusal is armed after seeding, so the fixtures
    // themselves always land.
    const watched = () => {
      const inner = memoryStorage();
      const writes = [];
      const w = {
        data: inner.data, writes, refuse: null,
        getItem: inner.getItem, removeItem: inner.removeItem,
        setItem: (k, v) => {
          if (w.refuse && w.refuse(k)) { writes.push([k, "refused"]); throw new Error("QuotaExceededError"); }
          writes.push([k, "stored"]);
          inner.setItem(k, v);
        },
      };
      return w;
    };
    const seed = (storage) => {
      storage.setItem("claunch.noticeHistory", JSON.stringify([
        row("h-end", "s1 waits on your answer: settle/end-decision/ask-pose", "ask2-e"),
        row("h-rev", "s3 waits on your answer: landing-review", "ask2-v"),
      ]));
      storage.setItem("claunch.noticeRead", JSON.stringify(["ask:ask2-e"]));
      storage.setItem("claunch.noticeRemind", JSON.stringify(
        { "ask:ask2-e": { type: "ask", rid: "ask2-e", since: BASE, after: 3600000,
                          due: BASE + 3600000 } }));
      // the seeding itself is not part of the pass under test
      storage.writes.length = 0;
      return storage;
    };
    const REPORT = "claunch.noticeQuietDecisionsPurge";
    const order = (writes, keys) =>
      keys.map((k) => writes.findIndex(([k2]) => k2 === k));

    // 1) The cleanup path: the report is written after every store it counts.
    const cleanup = seed(watched());
    build({ storage: cleanup });
    const reportAt = order(cleanup.writes, [REPORT])[0];
    const stores = order(cleanup.writes, ["claunch.noticeHistory", "claunch.noticeRead", "claunch.noticeRemind"]);
    check("the purge writes the report at all", reportAt >= 0, cleanup.writes);
    check("all three stores it cleans are written before the report",
          stores.every((at) => at >= 0 && at < reportAt), { stores, reportAt, writes: cleanup.writes });
    check("and the report says what the cleanup did",
          JSON.parse(cleanup.getItem(REPORT) || "null")?.removed === 1,
          cleanup.getItem(REPORT));

    // 2) The empty path: nothing to drop, so no store is cleaned — the report
    //    still goes down, and it still comes before the marker that stops a
    //    second pass (otherwise a failed report would never be retried).
    const empty = watched();
    empty.setItem("claunch.noticeHistory", JSON.stringify([row("h-rev", "s3 waits on your answer: landing-review", "ask2-v")]));
    empty.writes.length = 0;
    build({ storage: empty });
    const emptyReportAt = order(empty.writes, [REPORT])[0];
    check("with nothing to drop the pass still records that it ran", emptyReportAt >= 0, empty.writes);
    check("and reports zero removed, one kept",
          JSON.parse(empty.getItem(REPORT) || "null")?.removed === 0, empty.getItem(REPORT));
    check("the done marker is written only after the report",
          order(empty.writes, ["claunch.noticeQuietDecisions"])[0] > emptyReportAt, empty.writes);

    // 3) A refused history write: the rows are still there, so the report
    //    must not claim they are gone, and the marker must not be written —
    //    a marker here would leave the rows up with nothing retrying.
    const refused = seed(watched());
    refused.refuse = (k) => k === "claunch.noticeHistory";
    const wr = build({ storage: refused });
    check("a refused history write leaves the rows in the store",
          /end-decision/.test(refused.getItem("claunch.noticeHistory") || ""),
          refused.getItem("claunch.noticeHistory"));
    check("no report is written over a cleanup that did not land",
          refused.getItem(REPORT) === null, refused.getItem(REPORT));
    check("and no done marker either, so the next load tries again",
          refused.getItem("claunch.noticeQuietDecisions") === null,
          refused.getItem("claunch.noticeQuietDecisions"));
    check("the page still drops the row from memory, not just from storage",
          !wr.api.noticeHistory.some((e) => /end-decision/.test(e.title)),
          wr.api.noticeHistory.map((e) => e.title));
    // ...and with the quota free again, the next load completes the pass.
    refused.refuse = null;
    build({ storage: refused });
    check("a later load with room finishes the pass it could not finish",
          JSON.parse(refused.getItem(REPORT) || "null")?.removed === 1 &&
            !!refused.getItem("claunch.noticeQuietDecisions"),
          refused.getItem(REPORT));

    // 4) A refused report write: the cleanup landed, so the marker still goes
    //    down (the rows are gone and nothing needs retrying), and no report
    //    claims a pass. The other order — marker first — leaves a stored
    //    report that no cleanup ever backed.
    const noReport = seed(watched());
    noReport.refuse = (k) => k === REPORT;
    build({ storage: noReport });
    check("a refused report write still marks the cleanup done",
          !!noReport.getItem("claunch.noticeQuietDecisions"),
          noReport.getItem("claunch.noticeQuietDecisions"));
    check("and no report lands",
          noReport.getItem("claunch.noticeQuietDecisionsPurge") === null,
          noReport.getItem("claunch.noticeQuietDecisionsPurge"));
    check("the rows are gone from the store regardless",
          !/end-decision/.test(noReport.getItem("claunch.noticeHistory") || ""),
          noReport.getItem("claunch.noticeHistory"));

    // 5) A refused MARKER write (claunch-x60fz): the cleanup and the report
    //    both landed, but the marker did not, so the next load runs the pass
    //    again and finds nothing to drop. That second pass must not replace
    //    the first pass's `removed: 1` with `removed: 0` — a failed write
    //    would then be stored as a record that nothing was ever removed.
    const noMarker = seed(watched());
    noMarker.refuse = (k) => k === "claunch.noticeQuietDecisions";
    build({ storage: noMarker });
    check("a refused marker write leaves the cleanup and its report in place",
          JSON.parse(noMarker.getItem(REPORT) || "null")?.removed === 1 &&
            noMarker.getItem("claunch.noticeQuietDecisions") === null,
          { report: noMarker.getItem(REPORT),
            marker: noMarker.getItem("claunch.noticeQuietDecisions") });
    // ...the next load retries the marker, and the report keeps the count of
    // the pass that did the work.
    noMarker.refuse = null;
    build({ storage: noMarker });
    const afterRetry = JSON.parse(noMarker.getItem(REPORT) || "null");
    check("a later load finishes the marker without erasing the first report",
          !!noMarker.getItem("claunch.noticeQuietDecisions") &&
            !!afterRetry && afterRetry.removed === 1,
          { report: afterRetry, marker: noMarker.getItem("claunch.noticeQuietDecisions") });
    check("and the report says how many passes its count came from",
          !!afterRetry && afterRetry.passes === 2, afterRetry);
  }
  /* --- the panel's sub tabs (claunch-slab3) ----------------------------

     The reader asked for "Waiting on you" and History as sub tabs in place
     of the fold, Waiting first, with a number badge. Only the open tab's
     list is drawn; the badge is the unread waiting count and is drawn on
     either tab; an open starts on Waiting when something waits and on
     History otherwise. */
  {
    const w = build();
    const landing = { id: "ask2-land", session: "s3", cwd: "/w/s3", scope: "s3",
      version: 2, kind: "ask", label: "landing-review", prompt: "land it?",
      presses: [] };
    const ending = { id: "ask2-end", session: "s4", cwd: "/w/s4", scope: "s4",
      version: 2, kind: "ask", label: "release-decision", prompt: "end or hold?",
      criteria: ["deferrable"], presses: [] };
    w.api.notify("a plain notice", "its sub", { key: "plain-1", source: "thread" });
    w.api.runGateSync([landing, ending], []);
    w.api.noticePanelToggle(true);
    const bar = w.tabBar();
    check("the panel has a tab bar as its first list row",
          !!bar && w.nodes["notice-panel-body"].children[0] === bar, w.panel());
    // In-order is the first tab and the one an open lands on (claunch-u7mcb B,
    // user th-45d639): the panel is where a reader goes to see what happened.
    check("In-order is the first tab, then Waiting on you, then History",
          bar.children.map((c) => c.textContent).join("|") === "In-order|Waiting on you|History",
          bar.children.map((c) => c.textContent));
    check("an open lands on In-order, showing everything in order",
          w.tabOpen() === "In-order" && /a plain notice/.test(w.panel()) &&
            /In-order \(/.test(w.panel()), w.panel());
    check("the Waiting tab's badge counts the unread waiting requests",
          w.waitingBadge() === 2 && w.badge() === "3", [w.waitingBadge(), w.badge()]);
    check("the badge sits on the Waiting tab, not on In-order or History",
          !bar.children[0].querySelector(".notice-tab-badge") &&
            !!bar.children[1].querySelector(".notice-tab-badge") &&
            !bar.children[2].querySelector(".notice-tab-badge"), null);
    w.press(w.tabBar(), "Waiting on you").click();
    check("the Waiting tab lists both requests, deferrable or not, and no history row",
          w.panelRows().length === 2 &&
            w.panelRows().every((r) => r.classList.contains("pending")) &&
            !/a plain notice/.test(w.panel()), w.panel());
    check("no fold press is left", !w.press(w.nodes["notice-panel-body"], "Fold") &&
            !w.press(w.nodes["notice-panel-body"], "Expand"), w.panel());
    w.press(bar, "History").click();
    check("the History press opens History", w.tabOpen() === "History", w.tabOpen());
    check("History lists the history rows and no waiting request",
          /a plain notice/.test(w.panel()) && /History \(/.test(w.panel()) &&
            !w.panelRows().some((r) => r.classList.contains("pending")), w.panel());
    check("the badge is still drawn on the History tab", w.waitingBadge() === 2,
          w.waitingBadge());
    w.press(w.tabBar(), "Waiting on you").click();
    check("the Waiting press opens it again",
          w.tabOpen() === "Waiting on you" && w.panelRows().length === 2, w.panel());
    w.press(w.panelRows()[0], "Mark read").click();
    check("Mark read takes one off the badge and lists it under Read, still open",
          w.waitingBadge() === 1 && /Read, still open \(1\)/.test(w.panel()), w.panel());
    w.press(w.panelRows().find((r) => !r.classList.contains("read")), "Mark read").click();
    check("with every request read the badge is left out",
          w.waitingBadge() === 0 && !w.tabBar().querySelector(".notice-tab-badge"), w.panel());
    w.api.noticePanelToggle(false);
    w.api.noticePanelToggle(true);
    check("a reopen lands on In-order again, not on the tab left behind",
          w.tabOpen() === "In-order", w.tabOpen());
    check("the tab is not kept in storage",
          ![...w.storage.data.keys()].some((k) => /noticePanelTab|noticeWaitingFolded/.test(k)),
          [...w.storage.data.keys()]);
  }
  {
    const w = build();
    w.api.notify("only history", "", { key: "h-1", source: "page" });
    w.api.noticePanelToggle(true);
    check("an open with nothing waiting still lands on In-order",
          w.tabOpen() === "In-order" && /only history/.test(w.panel()), w.panel());
    // The reader's own press wins from there: a tab they chose is not taken
    // back by a request arriving (claunch-slab3's rule, kept).
    w.press(w.tabBar(), "History").click();
    w.api.runGateSync([{ id: "ask2-late", session: "s5", cwd: "/w/s5", scope: "s5",
      version: 2, kind: "ask", label: "landing-review", prompt: "land?", presses: [] }], []);
    w.api.noticePanelPaint();
    check("a request that arrives while History is open does not move the tab",
          w.tabOpen() === "History", w.tabOpen());
    check("but its count shows on the Waiting tab's badge", w.waitingBadge() === 1,
          w.waitingBadge());
    w.press(w.tabBar(), "Waiting on you").click();
    check("and the Waiting tab lists it",
          w.panelRows().length === 1 && /landing-review/.test(w.panel()), w.panel());
    w.press(w.tabBar(), "In-order").click();
    check("In-order lists the notice and the waiting request, newest first",
          w.panelRows().length === 2 && /landing-review/.test(w.panel()) &&
            /only history/.test(w.panel()), w.panel());
  }
  /* --- the cursor: order fixed, position moves (claunch-u7mcb A) -------- */
  /* The reader's answer in th-45d639: back/forward move a CURSOR, not the
     order. So the strip stays in arrival order across every press, and the
     position is a number the header draws. The stub world's strip is a child
     list, so the checks read the key the cursor holds rather than classes. */
  {
    const w = build();
    w.api.notify("one", "a", { key: "c1", sticky: true });
    w.api.notify("two", "b", { key: "c2", sticky: true });
    w.api.notify("three", "c", { key: "c3", sticky: true });
    const said = () => w.said();
    const order = () => said().split(" | ").map((t) => t.trim().slice(0, 5));
    check("the strip keeps its arrival order before any press",
          /three/.test(said()) && said().indexOf("three") < said().indexOf("one"), said());
    check("with no cursor written, the strip's first card is the current one",
          w.api.noticeCursorKeyOf() === null && w.api.noticeCursorIndex(w.api.noticeStripCards()) === 0,
          w.api.noticeCursorKeyOf());
    const before = order();
    w.api.noticeCursorMove(1);
    const afterOne = w.api.noticeCursorKeyOf();
    check("a press moves the cursor and names the card it moved to",
          afterOne !== null && afterOne !== before[0], afterOne);
    w.api.noticeCursorMove(-1);
    check("and the press back returns to where it was",
          w.api.noticeCursorIndex(w.api.noticeStripCards()) === 0,
          w.api.noticeCursorIndex(w.api.noticeStripCards()));
    check("no press reordered the strip",
          order().join(",") === before.join(","), [before, order()]);
    w.api.noticeCursorMove(-1);
    check("back from the first card wraps to the last, so a press always answers",
          w.api.noticeCursorIndex(w.api.noticeStripCards()) === 2,
          w.api.noticeCursorIndex(w.api.noticeStripCards()));
    // « » (claunch-azo1l): jump to either end, without reordering.
    w.api.noticeCursorJump("first");
    check("« puts the cursor on the strip's first card",
          w.api.noticeCursorIndex(w.api.noticeStripCards()) === 0,
          w.api.noticeCursorIndex(w.api.noticeStripCards()));
    w.api.noticeCursorJump("last");
    check("» puts the cursor on the strip's last card",
          w.api.noticeCursorIndex(w.api.noticeStripCards()) === 2,
          w.api.noticeCursorIndex(w.api.noticeStripCards()));
    w.api.noticeCursorJump("last");
    check("» on the last card stays there (no wrap)",
          w.api.noticeCursorIndex(w.api.noticeStripCards()) === 2,
          w.api.noticeCursorIndex(w.api.noticeStripCards()));
    check("and neither jump reordered the strip",
          order().join(",") === before.join(","), [before, order()]);
    // The cursor's card leaving keeps the cursor at its place (claunch-u7mcb.5,
    // user th-45d639: answering the card at 2/18 went back to 1/17). On the
    // second of three, the cursor goes to the card that was third, now second.
    // The checks above leave the cursor on the last card; one press wraps it
    // to the first, two more walk it to the third, one back to the second.
    w.api.noticeCursorMove(1);
    w.api.noticeCursorMove(1);
    w.api.noticeCursorMove(1);
    const third = w.api.noticeCursorKeyOf();
    w.api.noticeCursorMove(-1);
    const second = w.api.noticeCursorKeyOf();
    check("the walk put the cursor on the second card",
          w.api.noticeCursorIndex(w.api.noticeStripCards()) === 1 && second !== third,
          [second, third]);
    w.api.dismissNotice(second);
    check("the cursor's card leaving hands the cursor to the card now at its place",
          w.api.noticeCursorKeyOf() === third
            && w.api.noticeCursorIndex(w.api.noticeStripCards()) === 1,
          [w.api.noticeCursorKeyOf(), third]);
    // The last card leaving hands it to the one before.
    w.api.dismissNotice(third);
    check("the last card leaving hands the cursor to the one before",
          w.api.noticeStripCards().length === 1
            && w.api.noticeCursorKeyOf() !== null
            && w.api.noticeCursorIndex(w.api.noticeStripCards()) === 0,
          w.api.noticeCursorKeyOf());
    // The old send-to-back press is gone from the CODE, and with it the map it
    // wrote: the order has one author now. The comments still name it, which
    // is why this strips them before looking.
    const code = src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
    check("the send-to-back press and its stamp map are gone from the code",
          !/noticeDeferredAt|noticeCardDefer|notice-back-box/.test(code), null);
    // The dead reveal (claunch-u7mcb.1): the first round left a function that
    // scrolled the In-order row under the cursor, and no press could reach it
    // — the header's arrows are hidden while the panel is open, and with the
    // panel closed it returned at its first line. It also indexed the panel's
    // rows by the strip's card index, which the two lists do not share. The
    // DEFINITION is what must stay gone (a comment may still name it, which is
    // how the removal is explained here).
    check("the unreachable cursor reveal is gone from the code",
          !/function noticeCursorReveal/.test(code) && !/noticeCursorReveal\(\)/.test(code), null);
    // The header's position is `3/7 · 2 unread` (user th-45d639: 「위치
    // 표시에 unread를 함께」 — a bare total reads as "all seen" while some
    // are still waiting). The stub world has no header elements, so this
    // checks the drawing code rather than the drawn text: the position string
    // must carry the unread count, and the count must come from
    // gateIsRead rather than from the history rows' own `read` flag.
    check("the position draws the unread count beside the total",
          /`\$\{i\}\/\$\{cards\.length\}` \+ \(unread \? ` · \$\{unread\} unread` : ""\)/
            .test(code), null);
    check("and counts unread from gateIsRead, the same mark the rows use",
          /for \(const card of cards\) \{[\s\S]{0,400}gateIsRead\(gate\.type, String\(rid\)\)/
            .test(code), null);
    // A card's rid may be a getter (the restart card's `() => restartGateRid`),
    // and `String(fn)` is the function's source — reading the mark with it
    // always said "unread" (s7528-b, th-c1306e). The loop must resolve it the
    // way gateHide and gateDelete do.
    check("and resolves a getter rid before reading the mark",
          /typeof gate\.rid === "function" \? gate\.rid\(\) : gate\.rid/.test(code), null);
  }

  /* --- In-order is the strip's order, drawn whole (claunch-u7mcb B) ----- */
  {
    const w = build();
    w.api.notify("one", "a", { key: "i1", source: "page" });
    w.api.notify("two", "b", { key: "i2", source: "page" });
    w.api.runGateSync([{ id: "ask2-io", session: "s9", cwd: "/w/s9", scope: "s9",
      version: 2, kind: "ask", label: "landing-review", prompt: "land?", presses: [] }], []);
    w.api.noticePanelToggle(true);
    check("In-order is what an open lands on",
          w.tabOpen() === "In-order", w.tabOpen());
    check("it holds every shown notice — a waiting request too",
          w.panelRows().length === 3 && /landing-review/.test(w.panel()) &&
            /two/.test(w.panel()) && /one/.test(w.panel()), w.panel().slice(0, 120));
  }

  /* --- the phone's notice line (claunch-u7mcb B) ------------------------ */
  {
    const w = build();
    check("the line's hide choice is a stored preference, off by default",
          w.api.noticePhoneRowHidden() === false, w.api.noticePhoneRowHidden());
    check("and the source keeps the phone's line and hides the strip there",
          /mobile-notice-row/.test(html) &&
            // 820px is MOBILE_MQ's step, where #mobile-top takes over (claunch-u7mcb.4).
            /@media \(max-width: 820px\) \{\s*#notices, #notice-head \{ display: none; \}/.test(css),
          null);
  }

  check("the fold's code is gone",
        !/noticeWaitingFolded|noticeWaitingFoldSet|noticeFoldedShows/.test(src), null);
  check("the tab badge is styled", /\.notice-tab-badge\s*\{/.test(css), null);
  /* --- what the corner shows is in the panel (claunch-0z1ij) -------------

     The reader's report: with several floating cards up, the notification
     window's list did not contain every one of them. The two surfaces are
     drawn from different stores — the corner from its own `notices` map, the
     panel from `gatePending` plus the history — so the invariant worth
     holding is "every card on the corner has a row in the panel", checked
     here for every kind rather than for the one the report happened to
     show. The known exception, kept visible below rather than papered over,
     is the 100-row history cap: a sticky notice whose row was trimmed stays
     on the corner. */
  {
    const w = build();
    const before = w.api.noticeHistory.length;
    w.api.notify("a plain notice", "its sub", { key: "plain-1", source: "thread" });
    w.api.notify("a warning", "its sub", { key: "warn-1", source: "page", kind: "warn" });
    w.api.notify("a stopped leader", "its sub", { key: "fatal-1", source: "fault",
                                                  kind: "fatal", dismissable: false });
    w.gate.restart = restartRec();
    await w.api.refreshRestartGate();
    w.gate.goto = [gotoRec()];
    await w.api.refreshGotoGate();
    const said = w.said();
    check("the corner is showing several cards of different kinds",
          w.strip().length === 5, said);
    w.api.noticePanelToggle(true);
    // The panel is two sub tabs (claunch-slab3): the waiting requests are on
    // one and the history on the other, so "in the panel" is in either.
    const panel = w.panel();
    w.api.noticePanelTabSet("history");
    const historyPanel = w.panel();
    const historyClasses = w.panelRows().map((r) => r.className).join(" ");
    for (const t of ["a plain notice", "a warning", "a stopped leader",
                     "daemon restart requested", "run move requested"]) {
      check(`the panel lists the card "${t}"`,
            panel.includes(t) || historyPanel.includes(t), [panel, historyPanel]);
    }
    check("and the fatal card keeps its grade inside the panel",
          /notice-row[^"]*fatal/.test(historyClasses), historyClasses);
    check("no history row was lost raising them",
          w.api.noticeHistory.length === before + 5, w.api.noticeHistory.length);
  }
  /* --- the per-poll pass allocates less and says the same (claunch-1aayg.1.1)
     gateHistorySync walks its sets in place and matches ids by their
     "<type>:" prefix; the bell counts in one walk and writes nothing when its
     numbers did not move. What is pinned is that the answers did not change:
     an id with a colon in it, a same-numbered id of another kind, a delete,
     and the bell's skip and its repaint once something moves. */
  {
    const w = build();
    w.gate.goto = [gotoRec({ id: "g:1" }), gotoRec({ id: "g2" })];
    await w.api.refreshGotoGate();
    w.api.gateHide("goto", "g:1");
    w.api.gateHide("goto", "g2");
    w.gate.reposync = [];
    await w.api.refreshReposyncGate();
    check("another kind's poll leaves this kind's hidden ids alone",
          w.api.gateIsHidden("goto", "g:1") && w.api.gateIsHidden("goto", "g2"), null);
    w.gate.goto = [gotoRec({ id: "g:1" })];
    await w.api.refreshGotoGate();
    check("a hidden id with a colon in it is kept while its request is listed",
          w.api.gateIsHidden("goto", "g:1"), null);
    check("and the id the answer dropped is forgotten",
          !w.api.gateIsHidden("goto", "g2"), null);
    w.gate.goto = [];
    await w.api.refreshGotoGate();
    check("the colon id goes once its request is gone",
          !w.api.gateIsHidden("goto", "g:1"), null);
  }
  {
    const w = build();
    w.gate.goto = [gotoRec({ id: "b1" }), gotoRec({ id: "b2" })];
    await w.api.refreshGotoGate();
    check("two waiting requests: the bell says 2", w.badge() === "2", w.badge());
    w.api.gateDelete("goto", "b2");
    check("a deleted one leaves the count", w.badge() === "1", w.badge());
    const bell = w.nodes["notice-bell"];
    bell.title = "untouched";
    w.api.noticeBellPaint();
    check("a repaint with the same numbers writes nothing",
          bell.title === "untouched", bell.title);
    w.gate.goto = [gotoRec({ id: "b1" }), gotoRec({ id: "b2" }), gotoRec({ id: "b3" })];
    await w.api.refreshGotoGate();
    check("a request that arrives repaints the bell",
          w.badge() === "2" && /2 request\(s\) waiting on you/.test(bell.title),
          [w.badge(), bell.title]);
  }
  {
    // claunch-1aayg.1.2: a nudge note that moves redraws the run's own card
    // from refreshNudgeGate itself, without a second cflow poll. The check
    // above ("the driver's message rides on the run's card") calls
    // runGateSync by hand before it looks, so it held with this branch gone.
    const w = build();
    w.api.runGateSync([{ id: "ask2-nn", session: "s9", cwd: "/w/s9", scope: "s9",
      version: 2, kind: "ask", label: "landing-review", prompt: "land it?",
      presses: [{ label: "request", path: "/api/cflow2/approve",
                  body: { cwd: "/w/s9", scope: "s9", node: "i9", decision: "request" } }] }], []);
    w.gate.nudges = [{ id: "n31", session: "s9", items: ["ask: landing-review"],
      message: "first note", status: "pending" }];
    await w.api.refreshNudgeGate();
    check("the nudge's note reaches the run's card on the nudge poll alone",
          /first note/.test(w.said()), w.said());
    w.gate.nudges = [{ id: "n31", session: "s9", items: ["ask: landing-review"],
      message: "second note", status: "pending" }];
    await w.api.refreshNudgeGate();
    check("and a changed note replaces it on the next nudge poll",
          /second note/.test(w.said()) && !/first note/.test(w.said()), w.said());
  }

  /* The other direction is not asserted here, and should not be: the history
     cap (NOTICE_HISTORY_MAX) trims the row of a notice whose card is still
     on the corner once 100 newer rows are recorded, and nothing re-records
     it, so that card can outlive its row and be missing from the panel
     (claunch-0z1ij). It is written down here instead of checked so the next
     reader does not take this harness's green as "the surfaces agree in both
     directions" — closing the gap means keeping the row of a notice that is
     still up, which is a change to the cap's own rule. */
  check("the panel's fatal row carries the card's red ground, not only its edge",
        /\.notice-row\.fatal\s*\{[^}]*background:\s*#2a1615/.test(css) &&
          /\.notice-row\.fatal\s*\{[^}]*border-color:\s*#6b2b28/.test(css), null);
})().then(() => {
  if (failures) { console.log(`${failures} check(s) failed`); process.exitCode = 1; }
  else console.log("noticehistory_check: ok");
});
