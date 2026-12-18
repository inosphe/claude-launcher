/* The work board (#/work, claunch-7oy1d): a time-flow graph of open
   top-level beads issues (epics) and their progress events.

   One read, GET /api/workboard (daemon/workboard.py), built on demand from
   the daemon's own records. Each row is an epic (or a session tree when the
   work has no issue). Inside a row the page draws a horizontal flow canvas
   where time runs left to right (the newest is on the right):

   - every event is a node: child issues, sessions, plans, threads, mesh
     messages, decisions waiting on the user and interest pins, plus a root
     node for the epic itself;
   - nodes sit in horizontal flow bands (lanes): the epic's own band (the
     root node and issues no session worked) and one band per session
     lineage (a root session and the sessions it spawned). Child issues do
     not force lanes of their own; an issue joins the band of the session
     that worked it (assignee, then linked sessions, then its parent issue's
     band), so many child issues handled by one session read as one smooth
     time line;
   - repeated 1:1 messages between the same two sessions stack into one
     `msgstack` node (badge ×N, newest time position); clicking it lists
     every message and any competing directions in the detail panel;
   - lines show the categorized work order, not the exact directed graph: a
     horizontal time spine between consecutive nodes of each band and one
     entry line from the root to the first node of every non-root band.
     Clicking a node also draws that node's exact relation edges (issue tree,
     dependency, work link, spawn, attachment) in the orthogonal grid router;
   - a node is clicked to open the detail panel below the canvas; a session's
     detail carries the `type for this session` input;
   - a decision waiting on the user that sits on an interested (pinned) row
     or is itself pinned is marked `hot` and repeated in the attention strip
     above the rows so it is noticed at a glance.

   Pinned rows and rows with an open decision for the user come first. Rows
   are filtered by default to recent activity or long-tail rows (long
   activity span, several active days), with pinned/decision rows always
   shown; every canvas opens at its right edge (the newest end). The page
   reads again every 15 seconds while visible and stops when another page
   opens. */
globalThis.WorkboardPage = (() => {
  function createBoard(opts = {}) {
  const fixedHost = opts.host || null;
  const paneMode = !!opts.pane;
  const paneSession = String(opts.session || "");
  const POLL_MS = 15000;
  const RETRY_MS = 5000;
  /* The board read is a large answer (every open row and its events) and is
     built from all the daemon's records at once; on a loaded daemon it can
     take seconds, and the shared api() deadline (30 s) showed "signal is
     aborted without reason". This read gets its own longer deadline and is
     sent alone (noBatch) so it does not queue behind other screen reads. */
  const REQUEST_TIMEOUT_MS = 120000;

  /* Canvas geometry (px). */
  const COL_W = 216;
  const NODE_W = 192;
  const NODE_H = 68;
  const LANE_H = 88;
  const GUTTER = 136;
  const PAD_X = 16;
  const AXIS_H = 26;

  const DECISION_KINDS = ["nudge", "gate", "ask", "qa", "spawn", "kill", "adopt", "restart"];

  /* When two relations join the same nodes, one line is drawn: the type with
     the smaller rank names it. */
  const EDGE_TYPE_RANK = {
    parent: 0, spawn: 1, dep: 2, works: 3, thread: 4, pin: 5, attach: 6,
  };

  /* Routing thresholds (Manhattan distance in px, and columns spanned): a
     longer edge turns on a vertical track near the middle of its span, a
     shorter one near its source. */
  const LONG_SPAN_COLS = 3;
  const LONG_MANHATTAN = 360;

  /* Tie-break when two nodes share a timestamp: structure first. */
  const KIND_RANK = {
    issue: 0, session: 1, plan: 2, thread: 3, pin: 4, message: 5,
    nudge: 6, gate: 7, ask: 8, qa: 9, spawn: 10, kill: 11, adopt: 12, restart: 13,
  };

  /* Row filters. Recent means the row's last activity is within the chosen
     window. Long tail means the row's activity spans a long time and was
     seen on several days (high time dispersion, a recurring issue). */
  const FILTER_MODES = {
    focus: "최신 + 롱테일", recent: "최신만", longtail: "롱테일만", all: "전체",
  };
  const RECENT_DAYS_OPTIONS = [1, 3, 7, 14, 30];
  const LONGTAIL_MIN_SPAN_DAYS = 7;
  const LONGTAIL_MIN_ACTIVE_DAYS = 2;

  /* Virtual group key sources: an unordered session tuple per row. */
  const GROUP_MODES = {
    auto: "그룹 자동", creator: "그룹: 생성 세션", thread: "그룹: 쓰레드 구성원",
    working: "그룹: 작업 세션", union: "그룹: 합집합",
  };
  const GROUP_SOURCE_LABEL = {
    creator: "생성", thread: "쓰레드", working: "작업", union: "합집합",
  };
  /* Mirrors workboard.FAVORITE_ROW_WEIGHT / FAVORITE_EVENT_WEIGHT for the
     optimistic star toggle before the next board read settles the order. */
  const FAVORITE_ROW_WEIGHT = 3;
  const FAVORITE_EVENT_WEIGHT = 1;

  let data = null;
  let error = "";
  let loading = false;
  let sequence = 0;
  let pollTimer = null;
  let project = "";
  let filterMode = "focus";
  let recentDays = 7;
  let groupMode = "auto";
  const collapsedGroups = new Set();
  const expandedClosed = new Set();
  const drafts = new Map();      // session -> unsent text of its input box
  const flowScroll = new Map();  // row id -> horizontal scroll of its flow canvas
  let selected = null;           // {rowId, key} of the node open in the detail panel
  let pendingScroll = false;
  let focus = null;

  const view = () => {
    if (fixedHost) return fixedHost;
    return typeof document !== "undefined" && document.getElementById
      ? document.getElementById("work-view") : null;
  };

  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };

  /* Seconds as the shortest reading: "45초", "12분", "3시간", "2일". */
  function span(seconds) {
    const s = Math.max(0, Math.round(seconds));
    if (s < 60) return `${s}초`;
    if (s < 3600) return `${Math.floor(s / 60)}분`;
    if (s < 86400) return `${Math.floor(s / 3600)}시간`;
    return `${Math.floor(s / 86400)}일`;
  }

  /* How long ago an epoch-seconds stamp was; "" for none. */
  function ago(epoch, nowS) {
    if (!Number.isFinite(epoch)) return "";
    return `${span(nowS - epoch)} 전`;
  }

  /* When a window closes, read from now; "" for none. */
  function deadline(epoch, nowS) {
    if (!Number.isFinite(epoch)) return "";
    const left = epoch - nowS;
    return left <= 0 ? "마감 지남" : `${span(left)} 후 마감`;
  }

  /* A clock reading for the time axis: "12-17 15:04". */
  function clock(epoch) {
    if (!Number.isFinite(epoch)) return "";
    const d = new Date(epoch * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  /* A session event's state word and dot class. */
  function stateOf(n) {
    if (!n.live) {
      const cat = n.category || n.state || "ended";
      return { cls: "ended", text: { hold: "보류", paused: "일시정지", delayed: "지연",
        failed: "실패" }[cat] || cat };
    }
    if (n.state === "busy" || n.status === "busy") return { cls: "busy", text: "작업 중" };
    if (n.state === "starting" || n.status === "starting") return { cls: "starting", text: "시작 중" };
    return { cls: "idle", text: "대기" };
  }

  function isDecision(kind) {
    return DECISION_KINDS.includes(kind);
  }

  /* Row filter predicates (see FILTER_MODES). Pure so tests can call them
     without a browser. */
  function isRecentRow(row, nowS, days) {
    return !!(row && row.last_activity_at != null
      && (nowS - row.last_activity_at) <= days * 86400);
  }

  function isLongTailRow(row) {
    if (!row) return false;
    const spanSec = Number(row.activity_span) || 0;
    const days = Number(row.active_days) || 0;
    return spanSec >= LONGTAIL_MIN_SPAN_DAYS * 86400
      && days >= LONGTAIL_MIN_ACTIVE_DAYS;
  }

  /* A closed issue row draws as its header only by default; the user can
     expand it to see its flow graph and detail panel. */
  function isClosedRow(row) {
    return !!(row && row.issue && row.issue.status === "closed");
  }

  function rowMatchesFilter(row, mode, days, nowS) {
    if (mode === "all") return true;
    /* A pinned row or a row with a decision waiting on the user stays
       visible under every filter: these are what the attention strip
       points at. */
    if (row && (row.pinned || row.needs_user > 0)) return true;
    const recent = isRecentRow(row, nowS, days);
    if (mode === "recent") return recent;
    const longTail = isLongTailRow(row);
    if (mode === "longtail") return longTail;
    return recent || longTail;
  }

  /* Arrange visible rows into virtual group sections. A group header is
     shown only when at least two visible rows share its key; a row whose
     group has fewer visible members stays standalone. A group section sits
     where its first visible member appears, so pinned rows stay near the
     top of the board. */
  function arrangeGroups(rows, groups) {
    const groupById = new Map();
    for (const g of groups || []) {
      if (g && g.id) groupById.set(g.id, g);
    }
    const visibleByGroup = new Map();
    for (const row of rows || []) {
      const gid = row && row.group && row.group.id;
      if (!gid) continue;
      if (!visibleByGroup.has(gid)) visibleByGroup.set(gid, []);
      visibleByGroup.get(gid).push(row);
    }
    const active = new Map();
    for (const [gid, members] of visibleByGroup) {
      if (members.length >= 2) active.set(gid, members);
    }
    const emitted = new Set();
    const out = [];
    for (const row of rows || []) {
      const gid = row && row.group && row.group.id;
      if (gid && active.has(gid)) {
        if (emitted.has(gid)) continue;
        emitted.add(gid);
        const info = groupById.get(gid) || row.group;
        out.push({ kind: "group", group: info, rows: active.get(gid) });
      } else {
        out.push({ kind: "row", row });
      }
    }
    return out;
  }

  /* Whether an event is "interested": it is pinned itself, or it sits on a
     pinned row. The daemon sets `interested`; an older answer falls back to
     the event's own `pinned` flag. */
  function isInterested(e) {
    return e.interested != null ? !!e.interested : !!e.pinned;
  }

  /* Repeated one-to-one session messages are stacked into one flow node.
     A direct message between the same two sessions (in either direction)
     joins the pair's stack when there are two or more; the stack keeps the
     newest message's time position and carries every member for the detail
     panel, so competing directions are read there instead of as separate
     nodes. Broadcasts (more than one recipient) stay individual nodes. */
  function messagePairOf(e) {
    if (!e || e.kind !== "message" || !e.id) return null;
    const from = String(e.from_ || e.session || "");
    const to = Array.isArray(e.to) ? e.to.map(String).filter(Boolean)
      : (e.to ? [String(e.to)] : []);
    if (!from || to.length !== 1 || !to[0] || to[0] === from) return null;
    return [from, to[0]].sort();
  }

  function stackMessageEvents(events) {
    const groups = new Map();
    for (const e of events) {
      const pair = messagePairOf(e);
      if (!pair) continue;
      const key = pair.join("\u0000");
      if (!groups.has(key)) groups.set(key, { pair, list: [] });
      groups.get(key).list.push(e);
    }
    const byMember = new Map();
    const stackList = [];
    for (const { pair, list } of groups.values()) {
      if (list.length < 2) continue;
      const ordered = list.slice().sort((a, b) => {
        const ta = Number.isFinite(a.at) ? a.at : Infinity;
        const tb = Number.isFinite(b.at) ? b.at : Infinity;
        if (ta !== tb) return ta - tb;
        return String(a.id).localeCompare(String(b.id));
      });
      const newest = ordered[ordered.length - 1];
      const directions = [];
      const dirSeen = new Set();
      const sessions = [];
      for (const m of ordered) {
        const dir = `${m.from_ || m.session || "?"} → `
          + `${(Array.isArray(m.to) ? m.to : (m.to ? [m.to] : [])).join(", ") || "?"}`;
        if (!dirSeen.has(dir)) { dirSeen.add(dir); directions.push(dir); }
        const ms = Array.isArray(m.sessions) && m.sessions.length
          ? m.sessions : (m.session ? [m.session] : []);
        for (const name of ms) if (name && !sessions.includes(name)) sessions.push(name);
      }
      const title = directions.length === 1 ? directions[0] : `${pair[0]} ↔ ${pair[1]}`;
      const stack = {
        ...newest,
        id: `msgstack:${pair[0]}|${pair[1]}`,
        title,
        detail: newest.detail || "",
        at: newest.at,
        favorite: !!(newest.favorite || ordered.some((m) => m.favorite)),
        stack: true,
        stack_count: ordered.length,
        stack_first_at: ordered[0].at != null ? ordered[0].at : null,
        stack_last_at: newest.at != null ? newest.at : null,
        directions,
        members: ordered,
        member_ids: ordered.map((m) => m.id),
        sessions,
      };
      stackList.push(stack);
      for (const m of ordered) byMember.set(m, stack);
    }
    if (!stackList.length) return events;
    const out = [];
    const emitted = new Set();
    for (const e of events) {
      const stack = byMember.get(e);
      if (!stack) { out.push(e); continue; }
      if (emitted.has(stack.id)) continue;
      emitted.add(stack.id);
      out.push(stack);
    }
    return out;
  }

  /* A node's class list, shared by the canvas node and the detail card. */
  function nodeClass(e, selectedNow) {
    const cls = ["wb-node", `k-${e.kind || "unknown"}`];
    if (e.needs_user && !e.parked) cls.push("needs");
    if (e.parked) cls.push("parked");
    if (e.urgent) cls.push("urgent");
    if (e.for_parent) cls.push("for-parent");
    if (e.pinned) cls.push("pinned");
    if (isInterested(e)) cls.push("interested");
    if (isInterested(e) && e.needs_user && !e.parked && !e.for_parent) cls.push("hot");
    if (e.stack) cls.push("stacked");
    if (e.favorite) cls.push("favorite");
    if (e.waiting) cls.push("waiting");
    if (e.sync) cls.push("sync");
    if (e.bottleneck) cls.push("bottleneck");
    if (e.kind === "session") cls.push(`st-${stateOf(e).cls}`);
    if (selectedNow) cls.push("selected");
    return cls.join(" ");
  }

  /* Issues an agent session filed that belong to no row ride that session's
     event as created_issues. Expand them into issue events so they show in
     the creator session's band and time, inside the row that session is in. */
  function expandCreatedIssues(events) {
    const out = events.slice();
    const have = new Set();
    for (const e of events) {
      if (e && e.kind === "issue" && e.issue_id) have.add(e.issue_id);
    }
    const seen = new Set();
    for (const e of events) {
      if (!e || e.kind !== "session" || !Array.isArray(e.created_issues)) continue;
      const creator = e.session || "";
      for (const it of e.created_issues) {
        if (!it || !it.id || have.has(it.id) || seen.has(it.id)) continue;
        seen.add(it.id);
        const at = it.created_at != null ? it.created_at
          : (it.updated_at != null ? it.updated_at : (e.at != null ? e.at : null));
        out.push({
          id: `issue:${it.id}`, kind: "issue", kind_label: "일감",
          issue: null, issue_id: it.id, title: it.title || it.id,
          detail: `${it.id} · 만든 세션 ${creator}`
            + (it.assignee ? ` · 담당 ${it.assignee}` : ""),
          at,
          href: `#/beads/${encodeURIComponent(it.id)}`,
          status: it.status, priority: it.priority, issue_type: it.issue_type,
          assignee: it.assignee || "", parent_issue: it.parent || null,
          created_by: it.created_by || creator, created_by_session: creator,
          waits_on: [], waiters: [], waiter_count: 0,
          waiting: false, sync: false, bottleneck: false,
          sessions: [],
        });
      }
    }
    return out;
  }

  /* Evidence shapes for relation lines: the concrete event (or issue origin)
     that put a line on the canvas. */
  const RELATION_LABELS = {
    parent: "부모 일감", dep: "일감 의존", works: "일감 작업", spawn: "세션 생성",
    thread: "스레드 연결", pin: "pin 연결", attach: "연결 이벤트", wait: "일감 대기",
    flow: "밴드 시간 순서", entry: "밴드 진입 연결",
  };

  function relationLabel(type) {
    return RELATION_LABELS[type] || type || "관계";
  }

  function eventEvidence(e, nodeKey) {
    if (!e) return null;
    return {
      eventId: e.id || null,
      nodeKey: nodeKey || e.id || null,
      kind: e.kind || "",
      kind_label: e.kind_label || e.kind || "이벤트",
      title: e.title || e.id || "",
      detail: e.detail || "",
      at: e.at != null ? e.at : null,
      href: e.href || null,
      status: e.status || null,
    };
  }

  function nodeEvidence(n) {
    if (!n) return null;
    if (n.event) return eventEvidence(n.event, n.key);
    const epicId = n.kind === "epic" && String(n.key).startsWith("epic:")
      ? String(n.key).slice("epic:".length) : null;
    return {
      eventId: null, nodeKey: n.key, kind: n.kind || "node",
      kind_label: n.kind === "epic" ? "에픽" : "일감",
      title: n.title || n.key,
      detail: epicId || "",
      at: n.at != null ? n.at : null,
      href: epicId ? `#/beads/${encodeURIComponent(epicId)}` : null,
      status: null,
    };
  }

  function evidenceKey(item) {
    if (!item) return "";
    if (item.eventId) return `ev:${item.eventId}`;
    if (item.nodeKey) return `node:${item.nodeKey}`;
    return `${item.kind_label || item.kind || ""}:${item.title || ""}:${item.detail || ""}`;
  }

  /* Pure layout of one row's time-flow graph.

     Returns:
       root       node key of the epic's root node ("epic:<id>"), or null
       columns    number of columns (chronological slots)
       bands      [{key, kind, label, title, nodes: [node key]}]
       nodes      [{key, eventId, kind, band, col, at, event}]
       edges      [{from, to, type}] with type one of
                  parent | dep | works | spawn | thread | pin | attach

     Columns run oldest to newest (the root node takes column 0 on an issue
     row). Every node has its own column, so nodes never overlap. A node's
     band is its flow: a session lineage (all sessions sharing a spawn
     root) or the epic's own band. An issue joins the band of the session
     that worked it: its assignee when that is a session in the row, else
     its first linked session, else its parent issue's band, else the epic
     band. Attachments (plan, decisions, pin, thread, message) follow their
     session; a thread with no session follows its issue. Cyclic parent
     links do not loop. */
  function layoutRow(row) {
    const favIds = row && row._favorite_event_ids instanceof Set
      ? row._favorite_event_ids : null;
    const baseEvents = stackMessageEvents(expandCreatedIssues((row && row.events) || []));
    const events = favIds
      ? baseEvents.map((e) => (
        favIds.has(String(e.id)) && !e.favorite ? { ...e, favorite: true } : e))
      : baseEvents;
    const rowId = (row && row.id) || "";
    const rootId = (row && row.issue_id) || null;
    const rootKey = rootId ? `epic:${rootId}` : null;
    const issueIds = new Set();
    const issueEvents = new Map();
    if (rootId) issueIds.add(rootId);
    for (const e of events) {
      if (e.kind === "issue" && e.issue_id) {
        issueIds.add(e.issue_id);
        if (!issueEvents.has(e.issue_id)) issueEvents.set(e.issue_id, e);
      }
    }
    const parentOf = new Map();
    for (const ed of (row && row.issue_edges) || []) {
      if (ed && ed.type === "parent-child" && ed.from && ed.to) parentOf.set(ed.from, ed.to);
    }
    for (const e of events) {
      if (e.kind === "issue" && e.issue_id && e.parent_issue && !parentOf.has(e.issue_id)) {
        parentOf.set(e.issue_id, e.parent_issue);
      }
    }

    const sessionEvents = new Map();
    for (const e of events) {
      if (e.kind === "session" && e.session && !sessionEvents.has(e.session)) {
        sessionEvents.set(e.session, e);
      }
    }
    let sessionRoot = null;
    if (!rootId) {
      const guess = rowId.startsWith("session:") ? rowId.slice("session:".length) : null;
      if (guess && sessionEvents.has(guess)) sessionRoot = guess;
      else {
        for (const [name, e] of sessionEvents) {
          if (!e.parent || !sessionEvents.has(e.parent)) { sessionRoot = name; break; }
        }
      }
    }
    const rootBandKey = rootId ? `band:${rootId}` : `band:session:${sessionRoot || ""}`;

    /* The root of a session's spawn lineage inside this row: the topmost
       spawn ancestor present in the row, or the session itself. A cyclic
       parent chain resolves to the smallest name in the cycle, so every
       member lands in the same band. */
    const lineageCache = new Map();
    function lineageRoot(name) {
      if (lineageCache.has(name)) return lineageCache.get(name);
      const seen = new Set();
      const chain = [];
      let cur = name;
      let out = name;
      let ended = false;
      for (;;) {
        if (!sessionEvents.has(cur) || seen.has(cur)) break;
        seen.add(cur);
        chain.push(cur);
        const p = sessionEvents.get(cur).parent;
        if (!p || p === cur || !sessionEvents.has(p)) { out = cur; ended = true; break; }
        cur = p;
      }
      if (!ended) out = chain.length ? chain.slice().sort()[0] : name;
      for (const member of chain) lineageCache.set(member, out);
      lineageCache.set(name, out);
      return out;
    }

    /* A flow band is a session lineage: a root session and the sessions it
       spawned. Child issues do not create lanes of their own; an issue joins
       the band of the session that works it (its assignee, else one of its
       linked sessions, else its parent issue's band), and an issue nobody
       works stays in the epic's own band along the time axis. */
    const bandCache = new Map();
    function sessionBand(name) {
      if (!name || !sessionEvents.has(name)) return rootBandKey;
      if (bandCache.has(name)) return bandCache.get(name);
      const out = `band:session:${lineageRoot(name)}`;
      bandCache.set(name, out);
      return out;
    }

    const issueBandCache = new Map();
    const issueBandResolving = new Set();
    function directSessionOf(iid) {
      const ie = issueEvents.get(iid);
      if (ie) {
        if (ie.assignee && sessionEvents.has(ie.assignee)) return ie.assignee;
        for (const s of (Array.isArray(ie.sessions) ? ie.sessions : [])) {
          if (sessionEvents.has(s)) return s;
        }
      }
      for (const [name, se] of sessionEvents) {
        if (Array.isArray(se.issues) && se.issues.includes(iid)) return name;
      }
      return null;
    }
    function issueBandOf(iid) {
      if (!rootId || iid === rootId) return rootBandKey;
      if (issueBandCache.has(iid)) return issueBandCache.get(iid);
      if (issueBandResolving.has(iid)) return rootBandKey;
      issueBandResolving.add(iid);
      let out = null;
      const s = directSessionOf(iid);
      if (s) out = sessionBand(s);
      else {
        const p = parentOf.get(iid);
        if (p && p !== iid && issueIds.has(p)) out = issueBandOf(p);
      }
      if (!out) out = rootBandKey;
      issueBandResolving.delete(iid);
      issueBandCache.set(iid, out);
      return out;
    }

    function eventBand(e) {
      if (e.kind === "issue" && e.issue_id) {
        if (e.created_by_session && sessionEvents.has(e.created_by_session)) {
          return sessionBand(e.created_by_session);
        }
        return issueBandOf(e.issue_id);
      }
      if (e.kind === "session") return sessionBand(e.session);
      if (e.kind === "thread") {
        if (e.session && sessionEvents.has(e.session)) return sessionBand(e.session);
        const issues = Array.isArray(e.issues)
          ? e.issues.filter((iid) => issueIds.has(iid) && iid !== rootId) : [];
        if (issues.length) return issueBandOf(issues[0]);
        return rootBandKey;
      }
      if (e.kind === "message" && Array.isArray(e.sessions)) {
        for (const name of e.sessions) {
          if (sessionEvents.has(name)) return sessionBand(name);
        }
      }
      if (e.kind === "pin" && !(e.session && sessionEvents.has(e.session)) && e.pin_issue) {
        return issueBandOf(e.pin_issue);
      }
      if (e.session && sessionEvents.has(e.session)) return sessionBand(e.session);
      return rootBandKey;
    }

    const timed = events.map((e) => ({
      e, at: Number.isFinite(e.at) ? e.at : null, band: eventBand(e),
    }));
    timed.sort((a, b) => {
      const ta = a.at == null ? Infinity : a.at;
      const tb = b.at == null ? Infinity : b.at;
      if (ta !== tb) return ta - tb;
      const ka = KIND_RANK[a.e.kind] != null ? KIND_RANK[a.e.kind] : 50;
      const kb = KIND_RANK[b.e.kind] != null ? KIND_RANK[b.e.kind] : 50;
      if (ka !== kb) return ka - kb;
      return String(a.e.id).localeCompare(String(b.e.id));
    });

    const nodes = [];
    const nodeByKey = new Map();
    let col = 0;
    if (rootKey) {
      const rootWaits = (Array.isArray(row.waits) ? row.waits : [])
        .filter((w) => w && w.from === rootId && w.to);
      const rootBn = (Array.isArray(row.bottlenecks) ? row.bottlenecks : [])
        .find((b) => b && b.id === rootId);
      const rootNode = {
        key: rootKey, eventId: null, kind: "epic", band: rootBandKey, col: 0,
        at: (row.issue && Number.isFinite(row.issue.updated_at)) ? row.issue.updated_at : null,
        title: (row && (row.title || rootId)) || rootId, event: null,
        waiting: rootWaits.length > 0, sync: rootWaits.length >= 2,
        waitsCount: rootWaits.length,
        bottleneck: !!rootBn, waiterCount: rootBn ? rootBn.waiter_count : 0,
      };
      nodes.push(rootNode);
      nodeByKey.set(rootKey, rootNode);
      col = 1;
    }
    for (const t of timed) {
      const n = {
        key: t.e.id, eventId: t.e.id, kind: t.e.kind, band: t.band, col: col++,
        at: t.at, title: t.e.title || t.e.id, event: t.e,
      };
      nodes.push(n);
      nodeByKey.set(n.key, n);
    }

    const bandMap = new Map();
    const ensureBand = (key) => {
      if (!bandMap.has(key)) {
        bandMap.set(key, { key, kind: "flow", label: key, title: "", minCol: Infinity, nodes: [] });
      }
      return bandMap.get(key);
    };
    const rootBand = ensureBand(rootBandKey);
    if (rootId) {
      rootBand.kind = "root";
      rootBand.label = rootId;
      rootBand.title = (row && row.title) || rootId;
    } else {
      rootBand.kind = "root";
      rootBand.label = sessionRoot || (row && row.band_label) || "";
      const se = sessionRoot ? sessionEvents.get(sessionRoot) : null;
      rootBand.title = (row && row.title) || (se && se.detail) || rootBand.label;
    }
    for (const n of nodes) {
      const b = ensureBand(n.band);
      b.nodes.push(n.key);
      if (n.col < b.minCol) b.minCol = n.col;
      if (b.kind === "flow") {
        b.kind = "session";
        const name = n.band.startsWith("band:session:") ? n.band.slice("band:session:".length) : n.band;
        b.label = name;
        const se = sessionEvents.get(name);
        b.title = (se && se.detail) || name;
      }
    }
    const bands = Array.from(bandMap.values()).sort((a, b) => {
      if (a.key === rootBandKey && b.key !== rootBandKey) return -1;
      if (b.key === rootBandKey && a.key !== rootBandKey) return 1;
      if (a.minCol !== b.minCol) return a.minCol - b.minCol;
      return a.key.localeCompare(b.key);
    });

    const edges = [];
    const edgePairs = new Map();
    const evRef = (e) => eventEvidence(e, e && e.id && nodeByKey.has(e.id) ? e.id : null);
    const addEvidence = (edge, evidence) => {
      const list = Array.isArray(evidence) ? evidence : (evidence ? [evidence] : []);
      for (const item of list) {
        if (!item) continue;
        const sig = evidenceKey(item);
        if (!edge.evidence.some((x) => evidenceKey(x) === sig)) edge.evidence.push(item);
      }
    };
    const addEdge = (from, to, type, evidence) => {
      if (!from || !to || from === to) return;
      if (!nodeByKey.has(from) || !nodeByKey.has(to)) return;
      const sig = `${from}\u0000${to}`;
      const prev = edgePairs.get(sig);
      if (prev) {
        if (EDGE_TYPE_RANK[type] < EDGE_TYPE_RANK[prev.type]) prev.type = type;
        addEvidence(prev, evidence);
        return;
      }
      const edge = { from, to, type, evidence: [] };
      addEvidence(edge, evidence);
      edgePairs.set(sig, edge);
      edges.push(edge);
    };
    const issueKeyOf = (iid) => {
      if (rootId && iid === rootId) return rootKey;
      const k = `issue:${iid}`;
      return nodeByKey.has(k) ? k : null;
    };

    const rawEdges = Array.isArray(row && row.issue_edges) ? row.issue_edges : [];
    for (const ed of rawEdges) {
      if (!ed || !ed.from || !ed.to) continue;
      const a = issueKeyOf(ed.from);
      const b = issueKeyOf(ed.to);
      if (!a || !b) continue;
      const evs = [];
      const childEv = issueEvents.get(ed.from);
      if (childEv) evs.push(evRef(childEv));
      if (ed.type !== "parent-child") {
        const parentEv = issueEvents.get(ed.to);
        if (parentEv) evs.push(evRef(parentEv));
      }
      if (!evs.length) {
        evs.push({
          eventId: null, nodeKey: null, kind: "issue_edge", kind_label: "일감 관계",
          title: `${ed.from} → ${ed.to}`, detail: `${ed.type || "relation"}`,
          at: null, href: `#/beads/${encodeURIComponent(ed.from)}`, status: null,
        });
      }
      if (ed.type === "parent-child") addEdge(b, a, "parent", evs);
      else addEdge(a, b, "dep", evs);
    }
    for (const e of events) {
      if (e.kind !== "issue" || !e.issue_id) continue;
      const kidKey = `issue:${e.issue_id}`;
      if (!nodeByKey.has(kidKey)) continue;
      if (e.created_by_session) {
        const creator = `session:${e.created_by_session}`;
        const creatorEv = sessionEvents.get(e.created_by_session);
        const evs = [evRef(e), creatorEv ? evRef(creatorEv) : null].filter(Boolean);
        if (nodeByKey.has(creator)) addEdge(creator, kidKey, "attach", evs);
        else if (rootKey) addEdge(rootKey, kidKey, "attach", evs);
        continue;
      }
      const parented = edges.some((x) => x.to === kidKey && x.type === "parent");
      if (parented) continue;
      const parentKey = e.parent_issue && e.parent_issue !== e.issue_id
        ? issueKeyOf(e.parent_issue) : null;
      if (parentKey) addEdge(parentKey, kidKey, "parent", evRef(e));
      else if (rootKey) addEdge(rootKey, kidKey, "parent", evRef(e));
    }
    for (const e of events) {
      if (e.kind !== "session" || !e.session) continue;
      const sk = `session:${e.session}`;
      const linked = Array.isArray(e.issues) ? e.issues.slice() : [];
      for (const iid of linked) {
        const ik = issueKeyOf(iid);
        if (ik) {
          const issueEv = issueEvents.get(iid);
          addEdge(ik, sk, "works", [evRef(e), issueEv ? evRef(issueEv) : null].filter(Boolean));
        }
      }
      if (e.parent && nodeByKey.has(`session:${e.parent}`)) {
        const parentEv = sessionEvents.get(e.parent);
        addEdge(`session:${e.parent}`, sk, "spawn",
          [evRef(e), parentEv ? evRef(parentEv) : null].filter(Boolean));
      }
    }
    for (const e of events) {
      if (!e.id || e.kind === "issue" || e.kind === "session") continue;
      const ek = e.id;
      const ev = evRef(e);
      const sk = e.session && nodeByKey.has(`session:${e.session}`) ? `session:${e.session}` : null;
      if (e.kind === "thread") {
        let linked = false;
        for (const iid of (Array.isArray(e.issues) ? e.issues : [])) {
          const ik = issueKeyOf(iid);
          if (ik) { addEdge(ik, ek, "thread", ev); linked = true; }
        }
        if (sk) addEdge(sk, ek, "attach", ev);
        else if (!linked && rootKey) addEdge(rootKey, ek, "attach", ev);
        continue;
      }
      if (e.kind === "pin") {
        const ik = e.pin_issue ? issueKeyOf(e.pin_issue) : null;
        if (ik) addEdge(ik, ek, "pin", ev);
        if (sk) addEdge(sk, ek, "attach", ev);
        else if (!ik && rootKey) addEdge(rootKey, ek, "attach", ev);
        continue;
      }
      if (e.kind === "message") {
        const senders = (Array.isArray(e.sessions) && e.sessions.length)
          ? e.sessions : (e.session ? [e.session] : []);
        let linked = false;
        for (const name of senders) {
          if (nodeByKey.has(`session:${name}`)) {
            addEdge(`session:${name}`, ek, "attach", ev);
            linked = true;
          }
        }
        if (!linked && rootKey) addEdge(rootKey, ek, "attach", ev);
        continue;
      }
      if (sk) addEdge(sk, ek, "attach", ev);
      else if (rootKey) addEdge(rootKey, ek, "attach", ev);
    }

    /* Wait edges: issue nodes in this row that wait on another node of the
       same row (beads `blocks`: from waits on to). Cross-row blockers have
       no node here; their wait is carried by the issue node's badge and the
       detail panel. */
    const waits = [];
    const waitSeen = new Set();
    for (const w of (Array.isArray(row && row.waits) ? row.waits : [])) {
      if (!w || !w.from || !w.to) continue;
      const a = issueKeyOf(w.from);
      const b = issueKeyOf(w.to);
      if (!a || !b || a === b) continue;
      const sig = `${a}\u0000${b}`;
      if (waitSeen.has(sig)) continue;
      waitSeen.add(sig);
      const evs = [];
      const fromEv = issueEvents.get(w.from);
      const toEv = issueEvents.get(w.to);
      if (fromEv) evs.push(evRef(fromEv));
      if (toEv) evs.push(evRef(toEv));
      if (!evs.length) {
        evs.push({
          eventId: null, nodeKey: a, kind: "wait", kind_label: "일감 대기",
          title: `${w.from_title || w.from} → ${w.to_title || w.to}`,
          detail: `beads blocks: ${w.from} → ${w.to}`,
          at: null, href: `#/beads/${encodeURIComponent(w.from)}`, status: null,
        });
      }
      waits.push({ from: a, to: b, type: "wait", evidence: evs });
    }

    return {
      root: rootKey, rootBand: rootBandKey, columns: col, bands, nodes,
      edges: simplifyDepEdges(edges), waits,
    };
  }

  /* Merge dependency edges so related issues read as one line: a dependency
     that is reachable through other dependencies (transitive reduction) is
     dropped, and a linear chain of dependency edges becomes one edge with
     the intermediate nodes in `via`. The exact directed graph is not the
     goal; fewer, flatter lines are. */
  function simplifyDepEdges(edges) {
    const deps = edges.filter((e) => e.type === "dep");
    if (deps.length < 2) return edges;
    const adj = new Map();
    for (const e of deps) {
      if (!adj.has(e.from)) adj.set(e.from, new Set());
      adj.get(e.from).add(e.to);
    }
    const dropped = new Set();
    const kept = [];
    for (const e of deps) {
      let reachable = false;
      const seen = new Set();
      const queue = [];
      for (const nxt of adj.get(e.from) || []) {
        if (nxt === e.to || seen.has(nxt)) continue;
        seen.add(nxt);
        queue.push(nxt);
      }
      while (queue.length && !reachable) {
        const cur = queue.shift();
        if (cur === e.to) { reachable = true; break; }
        for (const nxt of adj.get(cur) || []) {
          if (nxt === e.from || seen.has(nxt)) continue;
          seen.add(nxt);
          queue.push(nxt);
        }
      }
      if (reachable) dropped.add(e);
      else kept.push(e);
    }
    const outMap = new Map();
    const inMap = new Map();
    for (const e of kept) {
      if (!outMap.has(e.from)) outMap.set(e.from, []);
      outMap.get(e.from).push(e);
      if (!inMap.has(e.to)) inMap.set(e.to, []);
      inMap.get(e.to).push(e);
    }
    const visited = new Set();
    const replacement = new Map();
    const walk = (startEdge) => {
      const chainNodes = [startEdge.from, startEdge.to];
      const chainEdges = [startEdge];
      const seenNodes = new Set(chainNodes);
      visited.add(startEdge);
      let cur = startEdge.to;
      for (;;) {
        const outs = (outMap.get(cur) || []).filter((e) => !visited.has(e));
        const ins = inMap.get(cur) || [];
        if (outs.length !== 1 || ins.length !== 1) break;
        const next = outs[0];
        if (seenNodes.has(next.to)) break;
        visited.add(next);
        chainEdges.push(next);
        chainNodes.push(next.to);
        seenNodes.add(next.to);
        cur = next.to;
      }
      if (chainEdges.length >= 2) {
        const evidence = [];
        const seenEv = new Set();
        for (const ce of chainEdges) {
          for (const item of ce.evidence || []) {
            const k = evidenceKey(item);
            if (seenEv.has(k)) continue;
            seenEv.add(k);
            evidence.push(item);
          }
        }
        replacement.set(startEdge, {
          from: chainNodes[0], to: chainNodes[chainNodes.length - 1], type: "dep",
          via: chainNodes.slice(1, -1), chain: true, evidence,
        });
        for (let i = 1; i < chainEdges.length; i++) dropped.add(chainEdges[i]);
      }
    };
    for (const e of kept) {
      if (visited.has(e)) continue;
      if ((inMap.get(e.from) || []).length !== 1) walk(e);
    }
    for (const e of kept) {
      if (!visited.has(e)) walk(e);
    }
    const out = [];
    for (const e of edges) {
      if (dropped.has(e)) continue;
      out.push(replacement.get(e) || e);
    }
    return out;
  }

  /* Orthogonal routing of the flow edges: every line is a rounded grid path
     (horizontal and vertical segments only). Edges are drawn on Manhattan
     terms: an edge whose Manhattan span is long picks a vertical track in a
     corridor near the middle of its span, short edges turn near their
     source; each vertical track gets its own x slot in its corridor. In
     each band the horizontal runs get a rail (a y slot inside the band)
     by interval coloring, so two runs that overlap in x take different
     rails instead of drawing over each other. A chain edge (`via`) is drawn
     as consecutive hops through its nodes, one path. Returns one entry per
     edge: {from, to, type, via, d, hops: [[{x, y}, ...], ...]} */
  function routeEdges(layout) {
    const laneIndex = new Map();
    layout.bands.forEach((b, i) => laneIndex.set(b.key, i));
    const bandCy = new Map();
    layout.bands.forEach((b, i) => bandCy.set(b.key, AXIS_H + i * LANE_H + LANE_H / 2));
    const geometry = new Map();
    for (const n of layout.nodes) {
      const x = GUTTER + n.col * COL_W;
      geometry.set(n.key, { x, cy: bandCy.get(n.band) || 0, col: n.col, band: n.band });
    }
    const totalWidth = GUTTER + layout.columns * COL_W + PAD_X;
    const corridorStart = (k) => GUTTER + k * COL_W + NODE_W;
    const corridorEnd = (k) => (k >= layout.columns - 1
      ? totalWidth : GUTTER + (k + 1) * COL_W);
    const corridorSlots = (k) => {
      const w = corridorEnd(k) - corridorStart(k);
      return Math.max(1, Math.floor((w - 8) / 4) + 1);
    };
    const trackCount = new Map();
    function allocateTrack(lo, hi, preferred) {
      let chosen = -1;
      for (let step = 0; step <= hi - lo; step++) {
        for (const k of (step === 0 ? [preferred] : [preferred + step, preferred - step])) {
          if (k < lo || k > hi) continue;
          const used = trackCount.get(k) || 0;
          if (used < corridorSlots(k)) { chosen = k; break; }
        }
        if (chosen >= 0) break;
      }
      if (chosen < 0) chosen = preferred;
      const slot = trackCount.get(chosen) || 0;
      trackCount.set(chosen, slot + 1);
      const start = corridorStart(chosen);
      const end = corridorEnd(chosen);
      const slots = corridorSlots(chosen);
      const clampedSlot = Math.min(slot, slots - 1);
      return Math.min(end - 2, Math.max(start + 2, start + 4 + clampedSlot * 4));
    }

    // phase 1: the shape of each hop and the horizontal intervals it needs
    const intervals = [];
    const addInterval = (band, x1, x2) => {
      const iv = { band, x1, x2, y: 0 };
      intervals.push(iv);
      return iv;
    };
    const plan = [];
    for (const e of layout.edges) {
      const keys = e.via && e.via.length ? [e.from, ...e.via, e.to] : [e.from, e.to];
      const hops = [];
      for (let i = 0; i + 1 < keys.length; i++) {
        const a = geometry.get(keys[i]);
        const b = geometry.get(keys[i + 1]);
        if (!a || !b) continue;
        const forward = b.x > a.x;
        const sx = forward ? a.x + NODE_W : a.x;
        const tx = forward ? b.x : b.x + NODE_W;
        if (a.band === b.band) {
          const iv = addInterval(a.band, Math.min(sx, tx), Math.max(sx, tx));
          hops.push({ sameBand: true, sx, tx, iv });
          continue;
        }
        const lo = Math.min(a.col, b.col);
        const hi = Math.max(a.col, b.col) - 1;
        const colSpan = Math.abs(b.col - a.col);
        const manhattan = Math.abs(tx - sx) + Math.abs(b.cy - a.cy);
        const long = colSpan >= LONG_SPAN_COLS || manhattan >= LONG_MANHATTAN;
        const preferred = long ? lo + Math.floor((hi - lo) / 2) : (forward ? lo : hi);
        const trackX = allocateTrack(lo, Math.max(lo, hi), preferred);
        const srcIv = addInterval(a.band, Math.min(sx, trackX), Math.max(sx, trackX));
        const tgtIv = addInterval(b.band, Math.min(trackX, tx), Math.max(trackX, tx));
        hops.push({ sameBand: false, sx, tx, trackX, srcIv, tgtIv });
      }
      if (hops.length) plan.push({ e, hops });
    }

    // phase 2: one rail per rule: overlapping x intervals in a band get
    // different y offsets (inside the node's side height, 3 px apart)
    const RAIL_OFFSETS = [0];
    for (let d = 3; d <= 33; d += 3) RAIL_OFFSETS.push(d, -d);
    const railShift = Number.isFinite(layout.railShift) ? layout.railShift : 0;
    const railOffsets = railShift
      ? RAIL_OFFSETS.map((o, i) => (i === 0 ? railShift : (o > 0 ? o + Math.abs(railShift) : o - Math.abs(railShift))))
      : RAIL_OFFSETS;
    const byBand = new Map();
    for (const iv of intervals) {
      if (!byBand.has(iv.band)) byBand.set(iv.band, []);
      byBand.get(iv.band).push(iv);
    }
    for (const [band, list] of byBand) {
      list.sort((p, q) => (p.x1 - q.x1) || (p.x2 - q.x2));
      const used = [];
      for (const iv of list) {
        let picked = null;
        for (const rail of used) {
          if (rail.lastEnd <= iv.x1 - 3) { picked = rail; break; }
        }
        if (!picked && used.length < railOffsets.length) {
          picked = { offset: railOffsets[used.length], lastEnd: -Infinity };
          used.push(picked);
        }
        if (!picked) {
          picked = used.reduce((best, rail) => (rail.lastEnd < best.lastEnd ? rail : best), used[0]);
        }
        picked.lastEnd = Math.max(picked.lastEnd, iv.x2);
        iv.y = (bandCy.get(band) || 0) + picked.offset;
      }
    }

    // phase 3: the points of each hop
    const out = [];
    for (const { e, hops } of plan) {
      const ptsList = [];
      for (const h of hops) {
        if (h.sameBand) {
          ptsList.push([{ x: h.sx, y: h.iv.y }, { x: h.tx, y: h.iv.y }]);
        } else {
          const sy = h.srcIv.y;
          const ty = h.tgtIv.y;
          ptsList.push(sy === ty
            ? [{ x: h.sx, y: sy }, { x: h.tx, y: sy }]
            : [{ x: h.sx, y: sy }, { x: h.trackX, y: sy },
               { x: h.trackX, y: ty }, { x: h.tx, y: ty }]);
        }
      }
      const d = ptsList.map((pts) => roundedPath(pts, 7)).join(" ");
      out.push({
        from: e.from, to: e.to, type: e.type, via: e.via || null,
        d, hops: ptsList,
      });
    }
    return out;
  }

  /* The default lines of a row's flow canvas: not the exact directed graph
     but the categorized work order the eye reads.
       - one time spine per band: a straight line between each node and the
         next node of the band in time order (left to right), so a relation
         to a node carries over to the nodes after it;
       - one entry connector per non-root band, from the epic root (or the
         root session) to the band's first node.
     Exact relation edges are kept in layoutRow().edges and drawn only for
     the node clicked in the detail panel. */
  function flowGraph(layout) {
    const laneIndex = new Map();
    layout.bands.forEach((b, i) => laneIndex.set(b.key, i));
    const bandCy = new Map();
    layout.bands.forEach((b, i) => bandCy.set(b.key, AXIS_H + i * LANE_H + LANE_H / 2));
    const nodeByKey = new Map(layout.nodes.map((n) => [n.key, n]));
    const rootBandKey = layout.rootBand || (layout.bands[0] && layout.bands[0].key) || "";
    let rootAnchor = layout.root;
    if (!rootAnchor) {
      const name = rootBandKey.startsWith("band:session:")
        ? rootBandKey.slice("band:session:".length) : null;
      if (name && nodeByKey.has(`session:${name}`)) rootAnchor = `session:${name}`;
    }
    const out = [];
    const entries = [];
    for (const b of layout.bands) {
      const ns = layout.nodes
        .filter((n) => n.band === b.key)
        .sort((p, q) => p.col - q.col);
      if (!ns.length) continue;
      if (!rootAnchor && b.key === rootBandKey) rootAnchor = ns[0].key;
      const y = bandCy.get(b.key) || 0;
      for (let i = 1; i < ns.length; i++) {
        const a = ns[i - 1];
        const c = ns[i];
        const x1 = GUTTER + a.col * COL_W + NODE_W;
        const x2 = GUTTER + c.col * COL_W;
        if (x2 <= x1) continue;
        out.push({
          from: a.key, to: c.key, type: "flow", via: null,
          d: `M ${x1} ${y} L ${x2} ${y}`,
          hops: [[{ x: x1, y }, { x: x2, y }]],
        });
      }
      if (b.key !== rootBandKey && rootAnchor && rootAnchor !== ns[0].key) {
        entries.push({ from: rootAnchor, to: ns[0].key, type: "entry" });
      }
    }
    if (entries.length) {
      for (const r of routeEdges({ ...layout, edges: entries })) {
        out.push({ ...r, type: "entry" });
      }
    }
    if (layout.waits && layout.waits.length) {
      for (const r of routeEdges({ ...layout, edges: layout.waits, railShift: 6 })) {
        out.push({ ...r, type: "wait" });
      }
    }
    return out;
  }

  /* The relations that touch one selected node, with the concrete events
     that put each line on the canvas. Exact relation edges and wait edges
     carry their evidence from layoutRow; synthesized band flow lines carry
     the two endpoint events they sequence. */
  function relatedRelations(layout, key) {
    if (!layout || !key) return [];
    const nodeByKey = new Map((layout.nodes || []).map((n) => [n.key, n]));
    if (!nodeByKey.has(key)) return [];
    const out = [];
    const seen = new Map();
    const add = (ed, evidence) => {
      if (!ed || !ed.from || !ed.to || ed.from === ed.to) return;
      if (ed.from !== key && ed.to !== key) return;
      if (!nodeByKey.has(ed.from) || !nodeByKey.has(ed.to)) return;
      const sig = `${ed.from}\u0000${ed.to}\u0000${ed.type}`;
      let rel = seen.get(sig);
      if (!rel) {
        const outgoing = ed.from === key;
        const peerKey = outgoing ? ed.to : ed.from;
        const peerNode = nodeByKey.get(peerKey);
        rel = {
          type: ed.type,
          direction: outgoing ? "out" : "in",
          from: ed.from, to: ed.to,
          peerKey,
          peerTitle: (peerNode && (peerNode.title || peerNode.key)) || peerKey,
          peerKind: (peerNode && peerNode.kind) || "",
          evidence: [],
        };
        seen.set(sig, rel);
        out.push(rel);
      }
      const list = Array.isArray(evidence) ? evidence : (evidence ? [evidence] : []);
      for (const item of list) {
        if (!item) continue;
        const ek = evidenceKey(item);
        if (!rel.evidence.some((x) => evidenceKey(x) === ek)) rel.evidence.push(item);
      }
      const peerEv = nodeEvidence(nodeByKey.get(rel.peerKey));
      if (peerEv && !rel.evidence.some((x) => evidenceKey(x) === evidenceKey(peerEv))) {
        if (!rel.evidence.length) rel.evidence.push(peerEv);
      }
    };
    for (const ed of layout.edges || []) add(ed, ed.evidence);
    for (const ed of layout.waits || []) add(ed, ed.evidence);
    let drawn = [];
    try { drawn = flowGraph(layout) || []; } catch { drawn = []; }
    for (const ed of drawn) {
      if (!ed || (ed.type !== "flow" && ed.type !== "entry")) continue;
      if (ed.from !== key && ed.to !== key) continue;
      const evs = [
        nodeEvidence(nodeByKey.get(ed.from)),
        nodeEvidence(nodeByKey.get(ed.to)),
      ].filter(Boolean);
      add(ed, evs);
    }
    const rank = {
      parent: 0, dep: 1, works: 2, spawn: 3, wait: 4, thread: 5, pin: 6,
      attach: 7, flow: 8, entry: 9,
    };
    out.sort((a, b) => {
      const ra = rank[a.type] != null ? rank[a.type] : 20;
      const rb = rank[b.type] != null ? rank[b.type] : 20;
      if (ra !== rb) return ra - rb;
      return String(a.peerKey).localeCompare(String(b.peerKey));
    });
    return out;
  }

  /* An SVG path through orthogonal points with rounded corners of radius r. */
  function roundedPath(points, r) {
    const pts = [];
    for (const p of points) {
      const last = pts[pts.length - 1];
      if (!last || Math.abs(last.x - p.x) > 0.01 || Math.abs(last.y - p.y) > 0.01) pts.push(p);
    }
    if (pts.length < 2) return "";
    if (pts.length === 2) return `M ${pts[0].x} ${pts[0].y} L ${pts[1].x} ${pts[1].y}`;
    let d = `M ${pts[0].x} ${pts[0].y}`;
    for (let i = 1; i < pts.length - 1; i++) {
      const p0 = pts[i - 1];
      const p1 = pts[i];
      const p2 = pts[i + 1];
      const d1 = Math.abs(p1.x - p0.x) + Math.abs(p1.y - p0.y);
      const d2 = Math.abs(p2.x - p1.x) + Math.abs(p2.y - p1.y);
      const rr = Math.min(r, d1 / 2, d2 / 2);
      const u1x = Math.sign(p1.x - p0.x);
      const u1y = Math.sign(p1.y - p0.y);
      const u2x = Math.sign(p2.x - p1.x);
      const u2y = Math.sign(p2.y - p1.y);
      const ax = p1.x - u1x * rr;
      const ay = p1.y - u1y * rr;
      const bx = p1.x + u2x * rr;
      const by = p1.y + u2y * rr;
      d += ` L ${ax} ${ay} Q ${p1.x} ${p1.y} ${bx} ${by}`;
    }
    const last = pts[pts.length - 1];
    d += ` L ${last.x} ${last.y}`;
    return d;
  }

  function saveFocus() {
    focus = null;
    if (typeof document === "undefined") return;
    const el = document.activeElement;
    if (el && el.classList && el.classList.contains("wb-input") && el.dataset.session) {
      focus = { session: el.dataset.session, start: el.selectionStart, end: el.selectionEnd };
    }
  }

  function restoreFocus() {
    if (!focus || typeof document === "undefined") return;
    const host = view();
    if (!host) { focus = null; return; }
    const session = String(focus.session).replace(/["\\]/g, "\\$&");
    const el = host.querySelector(`.wb-input[data-session="${session}"]`);
    if (el) {
      el.focus();
      try { el.setSelectionRange(focus.start, focus.end); } catch { /* not focused */ }
    }
    focus = null;
  }

  /* Send one line to a session the way the session line does: a single line
     is keys plus Enter, a line with a newline is one paste. */
  async function submitInput(session, field, box) {
    const text = (field.value || "").trim();
    if (!text) return;
    const note = box.querySelector(".wb-input-note");
    const inputId = `input-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    const body = text.includes("\n")
      ? { paste: text, enter: true, force: true, input_id: inputId }
      : { keys: [text, "Enter"], force: true, input_id: inputId };
    field.disabled = true;
    try {
      const resp = await api(`/api/sessions/${encodeURIComponent(session)}/keys`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const doc = await resp.json().catch(() => ({}));
      if (resp.ok) {
        drafts.delete(session);
        field.value = "";
        if (note) {
          note.className = "wb-input-note";
          note.textContent = doc.queued
            ? `queued (${doc.position || 1} waiting) — typed when this session is resumed`
            : "sent";
        }
      } else if (note) {
        note.className = "wb-input-note warn";
        note.textContent = doc.error || "the session refused these keys";
      }
    } catch {
      if (note) {
        note.className = "wb-input-note warn";
        note.textContent = "nothing was sent — the daemon is unreachable";
      }
    } finally {
      field.disabled = false;
    }
  }

  function inputBox(session) {
    const box = node("div", "wb-input-box");
    const field = node("textarea", "wb-input");
    field.rows = 1;
    field.dataset.session = session;
    field.placeholder = "type for this session — Enter to send, Ctrl+J for a newline";
    field.value = drafts.get(session) || "";
    field.addEventListener("input", () => drafts.set(session, field.value));
    field.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey) {
        ev.preventDefault();
        submitInput(session, field, box);
      }
    });
    const send = node("button", "wb-send", "전송");
    send.type = "button";
    send.addEventListener("click", () => submitInput(session, field, box));
    box.appendChild(field);
    box.appendChild(send);
    box.appendChild(node("div", "wb-input-note"));
    return box;
  }

  function waitRefLine(ref) {
    const line = node("div", "wb-wait-ref");
    const a = node("a", "wb-wait-id", ref.id || "?");
    a.href = `#/beads/${encodeURIComponent(ref.id || "")}`;
    line.appendChild(a);
    if (ref.status) line.appendChild(node("span", `wb-issue-status s-${ref.status}`, ref.status));
    if (ref.title && ref.title !== ref.id) {
      line.appendChild(node("span", "wb-wait-title", ref.title));
    }
    if (ref.assignee) line.appendChild(node("span", "wb-assignee", ref.assignee));
    return line;
  }

  function waitBlock(label, refs, total) {
    const box = node("div", "wb-waits");
    box.appendChild(node("div", "wb-waits-head", label));
    for (const ref of refs) box.appendChild(waitRefLine(ref));
    if (total != null && total > refs.length) {
      box.appendChild(node("div", "wb-waits-more", `외 ${total - refs.length}건`));
    }
    return box;
  }

  /* ---- favorites --------------------------------------------------------
     A favorite is kept per row id and per event id. The board read returns
     the full favorites map so event ids that exist only after the page
     builds them (a message stack, a created-issue line) still hydrate. */
  function hydrateFavorites(board) {
    const rows = (board && Array.isArray(board.rows)) ? board.rows : [];
    const favs = (board && board.favorites) || {};
    const eventSets = new Map();
    for (const f of (Array.isArray(favs.events) ? favs.events : [])) {
      if (!f || !f.row_id || !f.event_id) continue;
      const rid = String(f.row_id);
      if (!eventSets.has(rid)) eventSets.set(rid, new Set());
      eventSets.get(rid).add(String(f.event_id));
    }
    const favoriteRows = new Set();
    for (const f of (Array.isArray(favs.rows) ? favs.rows : [])) {
      if (f && f.id) favoriteRows.add(String(f.id));
    }
    for (const row of rows) {
      const rid = String(row.id);
      let ids = eventSets.get(rid);
      if (!ids) { ids = new Set(); eventSets.set(rid, ids); }
      row._favorite_event_ids = ids;
      if (favoriteRows.has(rid)) row.favorite = true;
      for (const e of (row.events || [])) {
        if (!e || !e.id) continue;
        const eid = String(e.id);
        if (e.favorite) ids.add(eid);
        else if (ids.has(eid)) e.favorite = true;
      }
      const weight = (row.favorite ? FAVORITE_ROW_WEIGHT : 0)
        + FAVORITE_EVENT_WEIGHT * ids.size;
      if (!Number.isFinite(row.favorite_weight) || row.favorite_weight < weight) {
        row.favorite_weight = weight;
      }
    }
  }

  function rowFavoriteWeight(row) {
    if (!row) return 0;
    const ids = row._favorite_event_ids instanceof Set
      ? row._favorite_event_ids : null;
    const weight = (row.favorite ? FAVORITE_ROW_WEIGHT : 0)
      + FAVORITE_EVENT_WEIGHT * (ids ? ids.size : 0);
    return Number.isFinite(row.favorite_weight) && row.favorite_weight > weight
      ? row.favorite_weight : weight;
  }

  function applyLocalFavorite(kind, rowId, eventId, on) {
    const rows = (data && Array.isArray(data.rows)) ? data.rows : [];
    const row = rows.find((r) => String(r.id) === String(rowId));
    if (!row) return;
    if (!(row._favorite_event_ids instanceof Set)) row._favorite_event_ids = new Set();
    if (kind === "row") {
      row.favorite = !!on;
    } else if (eventId) {
      const eid = String(eventId);
      if (on) row._favorite_event_ids.add(eid);
      else row._favorite_event_ids.delete(eid);
      for (const e of (row.events || [])) {
        if (e && String(e.id) === eid) e.favorite = !!on;
      }
    }
    row.favorite_weight = (row.favorite ? FAVORITE_ROW_WEIGHT : 0)
      + FAVORITE_EVENT_WEIGHT * row._favorite_event_ids.size;
  }

  async function toggleFavorite(kind, rowId, eventId, next, title) {
    applyLocalFavorite(kind, rowId, eventId, next);
    render();
    const body = { kind, row_id: rowId };
    if (kind === "event") {
      body.event_id = eventId;
      if (title) body.title = String(title).slice(0, 300);
    }
    try {
      const resp = await api("/api/work/favorites", {
        method: next ? "POST" : "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const doc = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(doc.error || `HTTP ${resp.status}`);
    } catch (exc) {
      applyLocalFavorite(kind, rowId, eventId, !next);
      error = `favorite 저장 실패: ${String(exc.message || exc)}`;
      render();
      return;
    }
    load();
  }

  function favoriteButton(kind, rowId, eventId, on, title, tag) {
    const name = tag || "button";
    const btn = node(name, "wb-fav-btn" + (on ? " on" : ""));
    btn.textContent = on ? "★" : "☆";
    btn.title = on ? "favorite 해제" : "favorite 표시";
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.setAttribute("role", "button");
    if (name !== "button") btn.tabIndex = 0;
    const fire = (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      toggleFavorite(kind, rowId, eventId, !on, title || "");
    };
    btn.addEventListener("click", fire);
    if (name !== "button") {
      btn.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") fire(ev);
      });
    }
    return btn;
  }

  function favoriteWeightBadge(weight, extraClass) {
    if (!(weight > 0)) return null;
    const badge = node("span", "wb-fav-weight" + (extraClass ? ` ${extraClass}` : ""),
      `★ ${Number.isInteger(weight) ? weight : weight.toFixed(1)}`);
    badge.title = "favorite 누적 가중치 (행 favorite 3 · 이벤트 favorite 1)";
    return badge;
  }

  function eventCard(e, nowS, selectedNow, rowId) {
    const cls = ["wb-ev", `k-${e.kind}`];
    if (e.pinned) cls.push("pinned");
    if (e.needs_user && !e.parked) cls.push("needs");
    if (e.parked) cls.push("parked");
    if (e.urgent) cls.push("urgent");
    if (e.for_parent) cls.push("for-parent");
    if (e.favorite) cls.push("favorite");
    if (isInterested(e)) cls.push("interested");
    if (isInterested(e) && e.needs_user && !e.parked && !e.for_parent) cls.push("hot");
    if (selectedNow) cls.push("selected");
    const card = node("div", cls.join(" "));
    card.dataset.event = e.id;

    const head = node("div", "wb-ev-head");
    head.appendChild(node("span", "wb-ev-kind", e.kind_label || e.kind));
    const title = node(e.href ? "a" : "span", "wb-ev-title", e.title || e.id);
    if (e.href) title.href = e.href;
    head.appendChild(title);
    if (rowId) {
      head.appendChild(favoriteButton(
        "event", rowId, e.id, !!e.favorite, e.title || e.id));
    }
    if (e.at != null) {
      const when = node("span", "wb-when", ago(e.at, nowS));
      when.title = new Date(e.at * 1000).toLocaleString();
      head.appendChild(when);
    }
    card.appendChild(head);

    if (e.stack) {
      const dirs = Array.isArray(e.directions) ? e.directions : [];
      card.appendChild(node("div", "wb-ev-detail",
        `세션 간 메시지 ${e.stack_count}건 · 방향 ${dirs.length}개`
        + (dirs.length > 1 ? ` (${dirs.join(" / ")})` : "")));
      const list = node("div", "wb-msg-stack");
      for (const m of (Array.isArray(e.members) ? e.members : []).slice().reverse()) {
        const item = node("div", "wb-msg-stack-item");
        const mh = node("div", "wb-msg-stack-head");
        const to = Array.isArray(m.to) ? m.to : (m.to ? [m.to] : []);
        mh.appendChild(node("span", "wb-msg-dir",
          `${m.from_ || m.session || "?"} → ${to.join(", ") || "?"}`));
        if (m.msg_type) mh.appendChild(node("span", "wb-msg-type", m.msg_type));
        if (m.mesh) mh.appendChild(node("span", "wb-mesh", m.mesh));
        if (m.at != null) {
          const when = node("span", "wb-when", ago(m.at, nowS));
          when.title = new Date(m.at * 1000).toLocaleString();
          mh.appendChild(when);
        }
        item.appendChild(mh);
        if (m.detail) item.appendChild(node("div", "wb-msg-body", m.detail));
        list.appendChild(item);
      }
      card.appendChild(list);
    } else if (e.kind === "session") {
      const line = node("div", "wb-session-state");
      const st = stateOf(e);
      const dot = node("span", `wb-dot st-${st.cls}`);
      dot.title = st.text;
      line.appendChild(dot);
      line.appendChild(node("span", "wb-state", st.text));
      if (e.role) line.appendChild(node("span", "wb-role", e.role));
      if (e.detail) line.appendChild(node("span", "wb-node-task", e.detail));
      card.appendChild(line);
      if (Array.isArray(e.created_issues) && e.created_issues.length) {
        const box = node("div", "wb-created-issues");
        box.appendChild(node("div", "wb-created-head",
          `만든 미할당 일감 ${e.created_issues.length}`));
        for (const it of e.created_issues) {
          const item = node("div", "wb-created-item");
          if (it.status) item.appendChild(node("span", `wb-issue-status s-${it.status}`, it.status));
          const id = node("a", "wb-issue-id", it.id);
          id.href = `#/beads/${encodeURIComponent(it.id)}`;
          item.appendChild(id);
          if (it.priority != null) item.appendChild(node("span", "wb-priority", `P${it.priority}`));
          if (it.issue_type) item.appendChild(node("span", "wb-type", it.issue_type));
          const name = node("a", "wb-created-name", it.title || it.id);
          name.href = `#/beads/${encodeURIComponent(it.id)}`;
          item.appendChild(name);
          if (it.assignee) item.appendChild(node("span", "wb-assignee", it.assignee));
          if (it.created_at != null) {
            const when = node("span", "wb-when", `생성 ${ago(it.created_at, nowS)}`);
            when.title = new Date(it.created_at * 1000).toLocaleString();
            item.appendChild(when);
          }
          box.appendChild(item);
        }
        card.appendChild(box);
      }
      if (e.input) card.appendChild(inputBox(e.session));
    } else if (e.detail) {
      card.appendChild(node("div", "wb-ev-detail", e.detail));
    }

    if (e.kind === "issue") {
      const meta = node("div", "wb-ev-meta");
      if (e.status) meta.appendChild(node("span", `wb-issue-status s-${e.status}`, e.status));
      if (e.assignee) meta.appendChild(node("span", "wb-assignee", e.assignee));
      if (e.priority != null) meta.appendChild(node("span", "wb-priority", `P${e.priority}`));
      if (e.sync) meta.appendChild(node("span", "wb-badge sync", `동기화 · 막는 일감 ${e.waits_on.length}`));
      else if (e.waiting) meta.appendChild(node("span", "wb-badge wait", "대기"));
      if (e.bottleneck) meta.appendChild(node("span", "wb-badge bottleneck", `병목 · 대기 ${e.waiter_count}`));
      if (meta.childNodes.length) card.appendChild(meta);
      if (Array.isArray(e.waits_on) && e.waits_on.length) {
        card.appendChild(waitBlock(
          e.sync ? `막는 일감 ${e.waits_on.length}` : "막는 일감", e.waits_on));
      }
      if (Array.isArray(e.waiters) && e.waiters.length) {
        card.appendChild(waitBlock(
          `이 일감을 기다리는 일감 ${e.waiter_count}`, e.waiters, e.waiter_count));
      }
    } else if (e.kind === "message" && !e.stack) {
      const meta = node("div", "wb-ev-meta");
      if (e.mesh) meta.appendChild(node("span", "wb-mesh", e.mesh));
      if (e.msg_type) meta.appendChild(node("span", "wb-msg-type", e.msg_type));
      if (meta.childNodes.length) card.appendChild(meta);
    } else if (e.kind === "thread" && e.open_asks) {
      card.appendChild(node("span", "wb-badge needs", `질문 ${e.open_asks}`));
    } else if (e.kind === "plan" && e.waiting) {
      card.appendChild(node("span", "wb-badge needs", `결정 ${e.waiting}`));
    }
    if (e.pinned && e.note) card.appendChild(node("div", "wb-ev-note", e.note));

    if (e.options && e.options.length) {
      card.appendChild(node("div", "wb-options", "선택지: " + e.options.join(" / ")));
    }
    const close = deadline(e.closes_at, nowS);
    if (close) card.appendChild(node("div", "wb-deadline", close));
    return card;
  }

  function epicCell(row, nowS) {
    const epic = node("div", "wb-epic");
    const head = node("div", "wb-epic-head");
    if (row.issue && row.issue.id) {
      const a = node("a", "wb-issue-id", row.issue.id);
      a.href = `#/beads/${encodeURIComponent(row.issue.id)}`;
      head.appendChild(a);
    } else if (row.kind === "session") {
      const root = row.id.startsWith("session:") ? row.id.slice("session:".length) : row.id;
      const a = node("a", "wb-session wb-root", root);
      a.href = `#/s/${encodeURIComponent(root)}`;
      head.appendChild(a);
    }
    if (row.pinned) {
      const mark = node("span", "wb-pin-mark", "pin");
      mark.title = "세션이 이 일감에 관심을 걸었습니다";
      head.appendChild(mark);
    }
    head.appendChild(favoriteButton(
      "row", row.id, "", !!row.favorite, row.title || row.id));
    const favWeight = favoriteWeightBadge(rowFavoriteWeight(row));
    if (favWeight) head.appendChild(favWeight);
    if (row.needs_user) head.appendChild(node("span", "wb-badge needs", `결정 ${row.needs_user}`));
    if (row.parked) head.appendChild(node("span", "wb-badge parked", `정리 ${row.parked}`));
    if (row.counts && row.counts.bottlenecks) {
      const b = node("span", "wb-badge bottleneck", `병목 ${row.counts.bottlenecks}`);
      b.title = "둘 이상의 일감이 이 일감을 기다립니다";
      head.appendChild(b);
    }
    epic.appendChild(head);
    epic.appendChild(node("div", "wb-epic-title", row.title || row.id));

    const meta = node("div", "wb-epic-meta");
    if (row.issue && row.issue.status) {
      meta.appendChild(node("span", `wb-issue-status s-${row.issue.status}`, row.issue.status));
    }
    if (row.issue && row.issue.issue_type) meta.appendChild(node("span", "wb-type", row.issue.issue_type));
    if (row.issue && row.issue.priority != null) {
      meta.appendChild(node("span", "wb-priority", `P${row.issue.priority}`));
    }
    if (row.project && row.project !== "default") meta.appendChild(node("span", "wb-project", row.project));
    const counts = [];
    if (row.live) counts.push(`실행 ${row.live}`);
    if (row.busy) counts.push(`작업 중 ${row.busy}`);
    if (row.ended) counts.push(`종료 ${row.ended}`);
    if (row.counts && row.counts.waiting) counts.push(`대기 ${row.counts.waiting}`);
    if (counts.length) meta.appendChild(node("span", "wb-counts", counts.join(" · ")));
    if (row.last_activity_at) {
      meta.appendChild(node("span", "wb-when", `활동 ${ago(row.last_activity_at, nowS)}`));
    }
    epic.appendChild(meta);

    const p = row.progress || {};
    if (row.issue_id) {
      const prog = node("div", "wb-progress");
      const bar = node("div", "wb-bar");
      const fill = node("div", "wb-bar-fill");
      fill.style.width = `${Math.max(0, Math.min(100, p.percent || 0))}%`;
      bar.appendChild(fill);
      prog.appendChild(bar);
      let text = `하위 일감 ${p.done || 0}/${p.total || 0}`;
      if (p.current) text += ` · 진행 ${p.current}`;
      prog.appendChild(node("span", "wb-progress-text", text));
      epic.appendChild(prog);
    }
    const bn = Array.isArray(row.bottlenecks) ? row.bottlenecks : [];
    if (bn.length) {
      const box = node("div", "wb-epic-bottlenecks");
      box.appendChild(node("span", "wb-epic-bottlenecks-label", "병목"));
      for (const it of bn.slice(0, 3)) {
        const a = node("a", "wb-wait-id", it.id);
        a.href = `#/beads/${encodeURIComponent(it.id)}`;
        a.title = `${it.title || it.id} · 대기 ${it.waiter_count}`;
        box.appendChild(a);
      }
      if (bn.length > 3) box.appendChild(node("span", "wb-waits-more", `외 ${bn.length - 3}건`));
      epic.appendChild(box);
    }
    return epic;
  }

  function selectNode(rowId, key) {
    if (selected && selected.rowId === rowId && selected.key === key) return;
    selected = { rowId, key };
    pendingScroll = false;
    render();
  }

  function nodeContent(n, nowS, rowId) {
    const e = n.event;
    const cls = n.kind === "epic"
      ? `wb-node k-epic wb-root-node${selected && selected.key === n.key ? " selected" : ""}`
        + (n.waiting ? " waiting" : "") + (n.sync ? " sync" : "")
        + (n.bottleneck ? " bottleneck" : "")
      : nodeClass(e, selected && selected.key === n.key);
    const btn = node("button", cls);
    btn.type = "button";
    btn.dataset.node = n.key;
    if (n.eventId) btn.dataset.event = n.eventId;
    btn.dataset.band = n.band;
    btn.style.left = `${GUTTER + n.col * COL_W}px`;

    const head = node("div", "wb-node-head");
    let label = n.kind === "epic" ? "에픽" : (e.kind_label || e.kind);
    head.appendChild(node("span", "wb-node-kind", label));
    if (e && e.stack) {
      const b = node("span", "wb-node-stack", `×${e.stack_count}`);
      b.title = `반복 메시지 ${e.stack_count}건 · 방향 ${e.directions.length} — 클릭해 상세 보기`;
      head.appendChild(b);
    }
    if (e && e.kind === "session" && Array.isArray(e.created_issues)
        && e.created_issues.length) {
      const c = node("span", "wb-node-created", `만든 일감 ${e.created_issues.length}`);
      c.title = `이 세션이 만든 미할당 일감 ${e.created_issues.length}건`;
      head.appendChild(c);
    }
    if (n.kind !== "epic" && isInterested(e)
        && e.needs_user && !e.parked && !e.for_parent) {
      head.appendChild(node("span", "wb-node-nudge", "관심 · 결정"));
    } else if (e && e.urgent) {
      head.appendChild(node("span", "wb-node-nudge urgent", "긴급"));
    } else if (e && e.needs_user && !e.parked && !e.for_parent) {
      head.appendChild(node("span", "wb-node-nudge", "결정"));
    } else if (e && e.pinned) {
      head.appendChild(node("span", "wb-node-pin", "pin"));
    }
    if (n.kind !== "epic" && e && e.id) {
      const fav = favoriteButton(
        "event", rowId, e.id, !!e.favorite, e.title || e.id, "span");
      fav.classList.add("wb-node-fav-btn");
      head.appendChild(fav);
    }
    if (n.kind === "epic") {
      if (n.bottleneck) {
        const w = node("span", "wb-node-wait bottleneck", `병목 ${n.waiterCount}`);
        w.title = `이 일감을 기다리는 일감 ${n.waiterCount}`;
        head.appendChild(w);
      }
      if (n.sync) {
        const w = node("span", "wb-node-wait sync", `동기화 ${n.waitsCount}`);
        w.title = `막는 일감 ${n.waitsCount}`;
        head.appendChild(w);
      } else if (n.waiting) {
        const w = node("span", "wb-node-wait", "대기");
        w.title = `막는 일감 ${n.waitsCount}`;
        head.appendChild(w);
      }
    }
    if (e && e.kind === "issue") {
      if (e.bottleneck) {
        const w = node("span", "wb-node-wait bottleneck", `병목 ${e.waiter_count}`);
        w.title = `이 일감을 기다리는 일감 ${e.waiter_count}`;
        head.appendChild(w);
      }
      if (e.sync) {
        const w = node("span", "wb-node-wait sync", `동기화 ${e.waits_on.length}`);
        w.title = `막는 일감 ${e.waits_on.length}`;
        head.appendChild(w);
      } else if (e.waiting) {
        const w = node("span", "wb-node-wait", "대기");
        w.title = `막는 일감 ${e.waits_on.length}`;
        head.appendChild(w);
      }
    }
    btn.appendChild(head);
    btn.appendChild(node("div", "wb-node-title", n.title || n.key));

    const sub = node("div", "wb-node-sub");
    if (n.kind === "epic") {
      if (n.at != null) sub.appendChild(node("span", "wb-when", ago(n.at, nowS)));
      else sub.appendChild(node("span", "wb-when", "시작"));
    } else if (e.kind === "session") {
      const st = stateOf(e);
      sub.appendChild(node("span", `wb-dot st-${st.cls}`));
      sub.appendChild(node("span", "wb-state", st.text));
      if (e.at != null) sub.appendChild(node("span", "wb-when", ago(e.at, nowS)));
    } else if (e.kind === "message" && e.stack) {
      sub.appendChild(node("span", "wb-state",
        e.directions.length > 1 ? `방향 ${e.directions.length}` : `${e.stack_count}건`));
      if (e.at != null) sub.appendChild(node("span", "wb-when", ago(e.at, nowS)));
    } else if (e.kind === "issue") {
      if (e.status) sub.appendChild(node("span", `wb-issue-status s-${e.status}`, e.status));
      if (e.assignee) sub.appendChild(node("span", "wb-assignee", e.assignee));
      if (e.at != null) sub.appendChild(node("span", "wb-when", ago(e.at, nowS)));
    } else if (n.at != null) {
      sub.appendChild(node("span", "wb-when", ago(n.at, nowS)));
    }
    btn.appendChild(sub);
    return btn;
  }

  function flowCanvas(row, layout, nowS) {
    const flow = node("div", "wb-flow");
    flow.dataset.row = row.id;
    const inner = node("div", "wb-flow-inner");
    const width = GUTTER + layout.columns * COL_W + PAD_X;
    const height = AXIS_H + layout.bands.length * LANE_H + 6;
    inner.style.width = `${width}px`;
    inner.style.height = `${height}px`;

    const laneIndex = new Map();
    layout.bands.forEach((b, i) => laneIndex.set(b.key, i));

    // time axis
    const axis = node("div", "wb-axis");
    axis.style.height = `${AXIS_H}px`;
    for (const n of layout.nodes) {
      const tick = node("span", "wb-tick", n.kind === "epic" ? "시작" : clock(n.at));
      tick.style.left = `${GUTTER + n.col * COL_W}px`;
      axis.appendChild(tick);
    }
    inner.appendChild(axis);

    // lanes (band labels + tint)
    layout.bands.forEach((b, i) => {
      const lane = node("div", `wb-band band-${b.kind}`);
      lane.dataset.band = b.key;
      lane.style.top = `${AXIS_H + i * LANE_H}px`;
      lane.style.height = `${LANE_H}px`;
      const label = node("div", "wb-band-label");
      const link = b.kind === "issue"
        ? (() => { const a = node("a", "wb-band-id", b.label); a.href = `#/beads/${encodeURIComponent(b.label)}`; return a; })()
        : b.kind === "session"
          ? (() => { const a = node("a", "wb-band-id", b.label); a.href = `#/s/${encodeURIComponent(b.label)}`; return a; })()
          : node("span", "wb-band-id", b.label);
      label.appendChild(link);
      if (b.title && b.title !== b.label) label.title = b.title;
      label.appendChild(node("span", "wb-band-title", b.title || ""));
      lane.appendChild(label);
      inner.appendChild(lane);
    });

    // edges under the nodes
    const SVG = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("class", "wb-edges");
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    const markerId = `wb-arrow-${String(row.id).replace(/[^A-Za-z0-9_-]/g, "_")}`;
    const defs = document.createElementNS(SVG, "defs");
    const marker = document.createElementNS(SVG, "marker");
    marker.setAttribute("id", markerId);
    marker.setAttribute("markerWidth", "7");
    marker.setAttribute("markerHeight", "7");
    marker.setAttribute("refX", "6");
    marker.setAttribute("refY", "3.5");
    marker.setAttribute("orient", "auto");
    const arrow = document.createElementNS(SVG, "path");
    arrow.setAttribute("d", "M0,0 L7,3.5 L0,7 z");
    arrow.setAttribute("class", "wb-arrow");
    marker.appendChild(arrow);
    defs.appendChild(marker);
    svg.appendChild(defs);

    for (const ed of flowGraph(layout)) {
      const path = document.createElementNS(SVG, "path");
      path.setAttribute("class", `wb-edge e-${ed.type}`);
      path.setAttribute("d", ed.d);
      path.setAttribute("marker-end", `url(#${markerId})`);
      const tip = document.createElementNS(SVG, "title");
      tip.textContent = `${ed.from} → ${ed.to} (${ed.type})`;
      path.appendChild(tip);
      svg.appendChild(path);
    }
    // the selected node's exact relations, drawn only for it
    const selKey = selected && selected.rowId === row.id ? selected.key : null;
    if (selKey) {
      for (const ed of routeEdges(layout)) {
        if (ed.from !== selKey && ed.to !== selKey) continue;
        const path = document.createElementNS(SVG, "path");
        path.setAttribute("class", `wb-edge sel e-${ed.type}${ed.via ? " chain" : ""}`);
        path.setAttribute("d", ed.d);
        path.setAttribute("marker-end", `url(#${markerId})`);
        const tip = document.createElementNS(SVG, "title");
        const pathNodes = ed.via ? [ed.from, ...ed.via, ed.to] : [ed.from, ed.to];
        tip.textContent = `${pathNodes.join(" → ")} (${ed.type})`;
        path.appendChild(tip);
        svg.appendChild(path);
      }
    }
    inner.appendChild(svg);

    // nodes
    for (const n of layout.nodes) {
      const btn = nodeContent(n, nowS, row.id);
      const lane = laneIndex.get(n.band) || 0;
      btn.style.top = `${AXIS_H + lane * LANE_H + (LANE_H - NODE_H) / 2}px`;
      btn.addEventListener("click", () => selectNode(row.id, n.key));
      inner.appendChild(btn);
    }
    flow.appendChild(inner);

    /* Drag the canvas to pan the time axis (mouse/pen; touch scrolls
       natively). A drag past a few pixels does not count as a click on the
       node under the pointer. */
    let drag = null;
    flow.addEventListener("pointerdown", (ev) => {
      if (ev.pointerType === "touch" || ev.button !== 0) return;
      drag = { x: ev.clientX, left: flow.scrollLeft, moved: false, id: ev.pointerId };
    });
    flow.addEventListener("pointermove", (ev) => {
      if (!drag || ev.pointerId !== drag.id) return;
      const dx = ev.clientX - drag.x;
      if (!drag.moved && Math.abs(dx) > 4) {
        drag.moved = true;
        flow.classList.add("dragging");
        /* Capture only once a drag starts: capturing on pointerdown retargets
           the following click to the canvas, so a plain click never reaches
           the node button underneath. */
        try { flow.setPointerCapture(ev.pointerId); } catch { /* not capturable */ }
      }
      if (drag.moved) {
        flow.scrollLeft = drag.left - dx;
        ev.preventDefault();
      }
    });
    const endDrag = (ev) => {
      if (!drag || (ev && ev.pointerId !== drag.id)) return;
      const moved = drag.moved;
      drag = null;
      flow.classList.remove("dragging");
      if (moved) {
        flow.dataset.dragged = "1";
        setTimeout(() => { if (flow.dataset.dragged) delete flow.dataset.dragged; }, 0);
      }
    };
    flow.addEventListener("pointerup", endDrag);
    flow.addEventListener("pointercancel", endDrag);
    flow.addEventListener("click", (ev) => {
      if (flow.dataset.dragged === "1") {
        ev.preventDefault();
        ev.stopPropagation();
        delete flow.dataset.dragged;
      }
    }, true);

    return flow;
  }

  function relatedSection(row, layout, selKey, nowS) {
    const relations = relatedRelations(layout, selKey);
    if (!relations.length) return null;
    const box = node("div", "wb-related");
    const head = node("div", "wb-related-head");
    head.appendChild(node("span", "wb-related-title",
      `연관 이벤트 · 관계 ${relations.length}`));
    head.appendChild(node("span", "wb-related-hint",
      "선택한 노드에 닿은 선의 종류와 그 선을 만든 구체적인 이벤트입니다."));
    box.appendChild(head);
    const nodeKeys = new Set((layout.nodes || []).map((n) => n.key));
    for (const rel of relations) {
      const item = node("div", `wb-related-item rel-${rel.type}`);
      const line = node("div", "wb-related-line");
      line.appendChild(node("span", `wb-rel-type t-${rel.type}`, relationLabel(rel.type)));
      line.appendChild(node("span", "wb-rel-dir", rel.direction === "out" ? "→" : "←"));
      const peer = node("button", "wb-rel-peer", rel.peerTitle || rel.peerKey);
      peer.type = "button";
      peer.title = "이 노드로 이동";
      if (nodeKeys.has(rel.peerKey)) {
        peer.addEventListener("click", () => selectNode(row.id, rel.peerKey));
      } else {
        peer.disabled = true;
      }
      line.appendChild(peer);
      item.appendChild(line);
      if (rel.evidence.length) {
        const list = node("div", "wb-rel-evs");
        for (const ev of rel.evidence) {
          const evEl = node("div", "wb-rel-ev");
          evEl.appendChild(node("span", `wb-rel-ev-kind k-${ev.kind || "event"}`,
            ev.kind_label || ev.kind || "이벤트"));
          const titleText = ev.title || ev.eventId || ev.nodeKey || "";
          if (ev.nodeKey && nodeKeys.has(ev.nodeKey)) {
            const btn = node("button", "wb-rel-ev-title link", titleText);
            btn.type = "button";
            btn.title = "이 이벤트 노드로 이동";
            btn.addEventListener("click", () => selectNode(row.id, ev.nodeKey));
            evEl.appendChild(btn);
          } else if (ev.href) {
            const a = node("a", "wb-rel-ev-title", titleText);
            a.href = ev.href;
            evEl.appendChild(a);
          } else {
            evEl.appendChild(node("span", "wb-rel-ev-title", titleText));
          }
          if (ev.detail) evEl.appendChild(node("span", "wb-rel-ev-detail", ev.detail));
          if (ev.at != null) {
            const when = node("span", "wb-when", ago(ev.at, nowS));
            when.title = new Date(ev.at * 1000).toLocaleString();
            evEl.appendChild(when);
          }
          list.appendChild(evEl);
        }
        item.appendChild(list);
      }
      box.appendChild(item);
    }
    return box;
  }

  function detailPanel(row, layout, nowS) {
    const panel = node("div", "wb-detail");
    const selKey = selected && selected.rowId === row.id ? selected.key : null;
    if (!selKey) {
      panel.appendChild(node("div", "wb-detail-hint",
        "노드를 누르면 상세와 세션 입력이 여기에 표시됩니다."));
      return panel;
    }
    if (layout.root && selKey === layout.root) {
      const box = node("div", "wb-ev k-epic selected" + (row.favorite ? " favorite" : ""));
      const head = node("div", "wb-ev-head");
      head.appendChild(node("span", "wb-ev-kind", "에픽"));
      const title = node(row.issue && row.issue.id ? "a" : "span", "wb-ev-title",
        (row.issue && row.issue.title) || row.title || row.id);
      if (row.issue && row.issue.id) title.href = `#/beads/${encodeURIComponent(row.issue.id)}`;
      head.appendChild(title);
      head.appendChild(favoriteButton(
        "row", row.id, "", !!row.favorite, row.title || row.id));
      const favWeight = favoriteWeightBadge(rowFavoriteWeight(row));
      if (favWeight) head.appendChild(favWeight);
      box.appendChild(head);
      if (row.issue) {
        const meta = node("div", "wb-ev-meta");
        if (row.issue.status) meta.appendChild(node("span", `wb-issue-status s-${row.issue.status}`, row.issue.status));
        if (row.issue.issue_type) meta.appendChild(node("span", "wb-type", row.issue.issue_type));
        if (row.issue.priority != null) meta.appendChild(node("span", "wb-priority", `P${row.issue.priority}`));
        box.appendChild(meta);
      }
      const p = row.progress || {};
      box.appendChild(node("div", "wb-ev-detail",
        `하위 일감 ${p.done || 0}/${p.total || 0}` + (p.current ? ` · 진행 ${p.current}` : "")));
      const bn = Array.isArray(row.bottlenecks) ? row.bottlenecks : [];
      if (bn.length) {
        box.appendChild(waitBlock(`병목 · 기다리는 일감이 있는 일감 ${bn.length}`, bn));
      }
      const external = (Array.isArray(row.waits) ? row.waits : [])
        .filter((w) => w && !w.to_in_row);
      if (external.length) {
        const ext = node("div", "wb-waits");
        ext.appendChild(node("div", "wb-waits-head", `행 밖 일감 대기 ${external.length}`));
        for (const w of external) {
          const line = node("div", "wb-wait-ref");
          const a = node("a", "wb-wait-id", w.from);
          a.href = `#/beads/${encodeURIComponent(w.from)}`;
          line.appendChild(a);
          line.appendChild(node("span", "wb-wait-arrow", "→"));
          const b = node("a", "wb-wait-id", w.to);
          b.href = `#/beads/${encodeURIComponent(w.to)}`;
          line.appendChild(b);
          if (w.to_status) line.appendChild(node("span", `wb-issue-status s-${w.to_status}`, w.to_status));
          if (w.to_title && w.to_title !== w.to) {
            line.appendChild(node("span", "wb-wait-title", w.to_title));
          }
          ext.appendChild(line);
        }
        box.appendChild(ext);
      }
      panel.appendChild(box);
      const rootRelated = relatedSection(row, layout, selKey, nowS);
      if (rootRelated) panel.appendChild(rootRelated);
      return panel;
    }
    const selNode = (layout.nodes || []).find((n) => n.key === selKey);
    const e = (selNode && selNode.event)
      || (row.events || []).find((x) => x.id === selKey);
    if (!e) {
      panel.appendChild(node("div", "wb-detail-hint",
        "노드를 누르면 상세와 세션 입력이 여기에 표시됩니다."));
      return panel;
    }
    panel.appendChild(eventCard(e, nowS, true, row.id));
    const related = relatedSection(row, layout, selKey, nowS);
    if (related) panel.appendChild(related);
    return panel;
  }

  function rowView(row, nowS) {
    const closed = isClosedRow(row);
    const expanded = !closed || expandedClosed.has(row.id);
    const hasFavEvents = row._favorite_event_ids instanceof Set
      && row._favorite_event_ids.size > 0;
    const el = node("div", "wb-row"
      + (row.pinned ? " pinned" : "")
      + (row.needs_user ? " has-needs" : "")
      + (row.favorite ? " favorite" : "")
      + (hasFavEvents ? " has-favorites" : "")
      + (rowFavoriteWeight(row) > 0 ? " favored" : "")
      + (closed ? " wb-row-closed" : "")
      + (closed && !expanded ? " collapsed" : ""));
    el.dataset.issue = row.id;
    el.dataset.kind = row.kind;
    const epic = epicCell(row, nowS);
    if (closed) {
      const toggle = node("button", "wb-row-toggle" + (expanded ? " open" : ""),
        expanded ? "▾ 닫기" : "▸ 펼치기");
      toggle.type = "button";
      toggle.title = expanded ? "closed 항목 접기" : "closed 항목 펼치기";
      toggle.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (expandedClosed.has(row.id)) expandedClosed.delete(row.id);
        else expandedClosed.add(row.id);
        render();
      });
      const head = epic.querySelector ? epic.querySelector(".wb-epic-head") : null;
      (head || epic).appendChild(toggle);
    }
    el.appendChild(epic);
    if (!expanded) return el;
    const layout = layoutRow(row);
    el.appendChild(flowCanvas(row, layout, nowS));
    el.appendChild(detailPanel(row, layout, nowS));
    return el;
  }

  function groupHead(group, rows, nowS) {
    const gid = group && group.id || "";
    const collapsed = collapsedGroups.has(gid);
    const head = node("div", "wb-group-head" + (collapsed ? " collapsed" : ""));
    head.dataset.group = gid;
    const toggle = node("button", "wb-group-toggle", collapsed ? "▸" : "▾");
    toggle.type = "button";
    toggle.title = collapsed ? "그룹 펴기" : "그룹 접기";
    toggle.addEventListener("click", () => {
      if (collapsedGroups.has(gid)) collapsedGroups.delete(gid);
      else collapsedGroups.add(gid);
      render();
    });
    head.appendChild(toggle);
    head.appendChild(node("span", "wb-group-tag", "그룹"));

    const sessions = Array.isArray(group && group.sessions)
      ? group.sessions
      : (Array.isArray(group && group.key) ? group.key : []);
    const chips = node("div", "wb-group-sessions");
    for (const name of sessions.slice(0, 4)) {
      const a = node("a", "wb-group-session", name);
      a.href = `#/s/${encodeURIComponent(name)}`;
      a.title = `세션 ${name}`;
      chips.appendChild(a);
    }
    if (sessions.length > 4) chips.appendChild(node("span", "wb-waits-more", `+${sessions.length - 4}`));
    head.appendChild(chips);

    const source = (group && group.source)
      || (rows[0] && rows[0].group && rows[0].group.source) || "";
    head.appendChild(node("span", `wb-group-source src-${source}`,
      GROUP_SOURCE_LABEL[source] || source));

    const needs = rows.reduce((n, r) => n + (r.needs_user || 0), 0);
    const parked = rows.reduce((n, r) => n + (r.parked || 0), 0);
    const live = rows.reduce((n, r) => n + (r.live || 0), 0);
    const busy = rows.reduce((n, r) => n + (r.busy || 0), 0);
    const pinned = rows.filter((r) => r.pinned).length;
    const favoriteWeight = rows.reduce((n, r) => n + rowFavoriteWeight(r), 0);
    const waiting = rows.reduce((n, r) => n + ((r.counts && r.counts.waiting) || 0), 0);
    const bottlenecks = rows.reduce(
      (n, r) => n + ((r.counts && r.counts.bottlenecks) || 0), 0);
    const parts = [`일감 ${rows.length}`];
    if (pinned) parts.push(`고정 ${pinned}`);
    if (favoriteWeight) parts.push(`favorite ${favoriteWeight}`);
    if (needs) parts.push(`결정 ${needs}`);
    if (parked) parts.push(`정리 ${parked}`);
    if (live) parts.push(`실행 ${live}`);
    if (busy) parts.push(`작업 중 ${busy}`);
    if (waiting) parts.push(`대기 ${waiting}`);
    if (bottlenecks) parts.push(`병목 ${bottlenecks}`);
    head.appendChild(node("span", "wb-group-counts", parts.join(" · ")));
    if (favoriteWeight) head.classList.add("favored");

    if (group && Number.isFinite(group.purity)) {
      const pct = Math.round(group.purity * 100);
      const p = node("span", "wb-group-purity", `대표성 ${pct}%`);
      p.title = "그룹 키가 구성원 세션 집합을 덮는 평균 비율";
      head.appendChild(p);
    }
    const latest = rows.reduce((m, r) => (
      r.last_activity_at != null && (m == null || r.last_activity_at > m)
        ? r.last_activity_at : m), null);
    if (latest != null) {
      const when = node("span", "wb-when", `최근 활동 ${ago(latest, nowS)}`);
      when.title = new Date(latest * 1000).toLocaleString();
      head.appendChild(when);
    }
    return head;
  }

  /* One virtual group card, shared by the board page and a session's work
     pane so both surfaces draw the same header, rows, flows and details. */
  function groupSection(group, rows, nowS) {
    const gid = group && group.id || "";
    const collapsed = collapsedGroups.has(gid);
    const groupFavored = rows.reduce(
      (n, r) => n + rowFavoriteWeight(r), 0) > 0;
    const sec = node("section", "wb-group"
      + (collapsed ? " collapsed" : "")
      + (groupFavored ? " favored" : ""));
    sec.dataset.group = gid;
    sec.appendChild(groupHead(group, rows, nowS));
    if (!collapsed) {
      const body = node("div", "wb-group-rows");
      for (const row of rows) {
        const el = rowView(row, nowS);
        el.classList.add("in-group");
        el.dataset.group = gid;
        body.appendChild(el);
      }
      sec.appendChild(body);
    }
    return sec;
  }

  function attentionBox(items, nowS) {
    const box = node("div", "wb-attention");
    const head = node("div", "wb-attention-head");
    head.appendChild(node("span", "wb-attention-title", `관심 대기 ${items.length}`));
    head.appendChild(node("span", "wb-attention-hint",
      "관심을 건 일감에 사용자 결정이 기다립니다. 항목을 누르면 그 노드로 이동합니다."));
    box.appendChild(head);
    const list = node("div", "wb-attention-list");
    for (const a of items) {
      const btn = node("button", `wb-attention-item k-${a.kind} hot${a.urgent ? " urgent" : ""}`);
      btn.type = "button";
      btn.dataset.event = a.event_id;
      btn.dataset.row = a.row_id;
      btn.appendChild(node("span", "wb-attention-kind", a.kind_label || a.kind));
      btn.appendChild(node("span", "wb-attention-name", a.title || a.event_id));
      btn.appendChild(node("span", "wb-attention-row",
        (a.row_issue || a.row_title || a.row_id)));
      if (a.session) btn.appendChild(node("span", "wb-assignee", a.session));
      if (a.at != null) btn.appendChild(node("span", "wb-when", ago(a.at, nowS)));
      btn.addEventListener("click", () => {
        selected = { rowId: a.row_id, key: a.event_id };
        pendingScroll = true;
        render();
      });
      list.appendChild(btn);
    }
    box.appendChild(list);
    return box;
  }

  function scrollToSelected() {
    const host = view();
    if (!host || !selected) return;
    const el = host.querySelector(".wb-node.selected");
    if (el && el.scrollIntoView) {
      try { el.scrollIntoView({ block: "center", inline: "center" }); } catch { /* older engines */ }
    }
  }

  function renderPane(host) {
    const scroll = host.scrollTop;
    const nowS = Date.now() / 1000;
    saveFocus();
    host.querySelectorAll(".wb-flow").forEach((f) => {
      if (f.dataset.row) flowScroll.set(f.dataset.row, f.scrollLeft);
    });
    host.replaceChildren();
    const wrap = node("div", "wb-pane");
    const head = node("div", "wb-pane-head");
    head.appendChild(node("span", "wb-pane-title",
      `세션 ${paneSession} 관련 그룹`));
    let paneCounts = null;
    if (data) {
      paneCounts = node("span", "wb-pane-counts", "");
      head.appendChild(paneCounts);
    }
    const again = node("button", "wb-refresh", loading ? "읽는 중…" : "새로 읽기");
    again.type = "button";
    again.disabled = loading;
    again.addEventListener("click", () => load());
    head.appendChild(again);
    if (data && data.generated_at) {
      head.appendChild(node("span", "wb-when",
        `${new Date(data.generated_at * 1000).toLocaleTimeString()} 기준`));
    }
    wrap.appendChild(head);
    if (error) wrap.appendChild(node("div", "wb-error", `읽기 실패: ${error}`));
    if (!data) {
      if (!error) wrap.appendChild(node("div", "wb-empty", "읽는 중…"));
      host.appendChild(wrap);
      host.scrollTop = scroll;
      return;
    }
    const rows = data.rows || [];
    const byGroup = new Map();
    for (const row of rows) {
      const gid = row && row.group && row.group.id;
      if (!gid) continue;
      if (!byGroup.has(gid)) byGroup.set(gid, []);
      byGroup.get(gid).push(row);
    }
    const groups = (data.groups || []).filter((g) => {
      if (data.session === paneSession) return true;
      const sessions = Array.isArray(g.sessions) ? g.sessions
        : (Array.isArray(g.key) ? g.key : []);
      return !paneSession || sessions.includes(paneSession);
    });
    if (!groups.length) {
      wrap.appendChild(node("div", "wb-empty",
        "이 세션과 관련된 가상 그룹이 없습니다."));
    } else {
      const list = node("div", "wb-rows grouped wb-pane-groups");
      let shownGroups = 0;
      let shownRows = 0;
      for (const g of groups) {
        const members = byGroup.get(g.id) || [];
        if (!members.length) continue;
        shownGroups += 1;
        shownRows += members.length;
        list.appendChild(groupSection(g, members, nowS));
      }
      if (paneCounts) {
        paneCounts.textContent = `그룹 ${shownGroups} · 일감 ${shownRows}`;
      }
      if (list.childNodes.length) wrap.appendChild(list);
    }
    if (paneCounts && !groups.length) {
      paneCounts.textContent = "그룹 0 · 일감 0";
    }
    host.appendChild(wrap);
    host.querySelectorAll(".wb-flow").forEach((f) => {
      const id = f.dataset.row;
      if (!id) return;
      f.scrollLeft = flowScroll.has(id) ? (flowScroll.get(id) || 0) : f.scrollWidth;
    });
    host.scrollTop = scroll;
    restoreFocus();
    if (pendingScroll) {
      pendingScroll = false;
      scrollToSelected();
    }
  }

  function render() {
    const host = view();
    if (!host) return;
    if (paneMode) { renderPane(host); return; }
    const scroll = host.scrollTop;
    const nowS = Date.now() / 1000;
    saveFocus();
    host.querySelectorAll(".wb-flow").forEach((f) => {
      if (f.dataset.row) flowScroll.set(f.dataset.row, f.scrollLeft);
    });
    host.replaceChildren();
    const allRows = (data && data.rows) || [];
    const visibleRows = allRows.filter(
      (r) => rowMatchesFilter(r, filterMode, recentDays, nowS));
    const top = node("div", "wb-top");
    top.appendChild(node("h2", "wb-title", "Work"));
    const c = data && data.counts;
    if (c) {
      const rowCount = visibleRows.length === allRows.length
        ? `${allRows.length}`
        : `${visibleRows.length}/${allRows.length}`;
      let summary = `행 ${rowCount} · 응답 대기 ${c.needs_user} · 고정 ${c.pinned_rows} · ` +
        `실행 세션 ${c.live_sessions} · 작업 중 ${c.busy_sessions}`;
      if (c.interested_waiting) summary += ` · 관심 대기 ${c.interested_waiting}`;
      if (c.waiting_issues) summary += ` · 대기 ${c.waiting_issues}`;
      if (c.bottlenecks) summary += ` · 병목 ${c.bottlenecks}`;
      if (c.groups) summary += ` · 그룹 ${c.groups}`;
      if (c.favorite_rows || c.favorite_events) {
        summary += ` · favorite 행 ${c.favorite_rows || 0} · 이벤트 ${c.favorite_events || 0}`;
      }
      top.appendChild(node("span", "wb-summary", summary));
    }
    const pick = node("select", "wb-project-pick");
    pick.appendChild(new Option("모든 프로젝트", ""));
    for (const p of (data && data.projects) || []) pick.appendChild(new Option(p, p));
    pick.value = project;
    pick.addEventListener("change", () => { project = pick.value; load(); });
    top.appendChild(pick);
    const filterPick = node("select", "wb-project-pick wb-filter-pick");
    filterPick.title = "행 표시 기준. 롱테일은 활동 기간 "
      + `${LONGTAIL_MIN_SPAN_DAYS}일 이상이면서 활동한 날이 ${LONGTAIL_MIN_ACTIVE_DAYS}일 이상인 행입니다.`;
    for (const [value, label] of Object.entries(FILTER_MODES)) {
      filterPick.appendChild(new Option(label, value));
    }
    filterPick.value = filterMode;
    filterPick.addEventListener("change", () => { filterMode = filterPick.value; render(); });
    top.appendChild(filterPick);
    const groupPick = node("select", "wb-project-pick wb-group-pick");
    const selectedMode = data && data.grouping && data.grouping.selected;
    groupPick.title = "세션 집합 키로 에픽 행을 묶는 방식"
      + (selectedMode ? ` (자동 선택: ${GROUP_SOURCE_LABEL[selectedMode] || selectedMode})` : "");
    for (const [value, label] of Object.entries(GROUP_MODES)) {
      groupPick.appendChild(new Option(label, value));
    }
    groupPick.value = groupMode;
    groupPick.addEventListener("change", () => {
      groupMode = groupPick.value;
      collapsedGroups.clear();
      load();
    });
    top.appendChild(groupPick);
    if (filterMode === "focus" || filterMode === "recent") {
      const daysPick = node("select", "wb-project-pick wb-days-pick");
      daysPick.title = "최신으로 볼 최근 활동 기간";
      for (const d of RECENT_DAYS_OPTIONS) {
        daysPick.appendChild(new Option(`최신 ${d}일`, String(d)));
      }
      daysPick.value = String(recentDays);
      daysPick.addEventListener("change", () => {
        recentDays = Number(daysPick.value) || 7;
        render();
      });
      top.appendChild(daysPick);
    }
    if (data) {
      const hint = filterMode === "focus"
        ? `최신 ${recentDays}일 + 롱테일(${LONGTAIL_MIN_SPAN_DAYS}일 이상 · ${LONGTAIL_MIN_ACTIVE_DAYS}일+ 활동) · 고정/결정 대기 항상 표시`
        : filterMode === "recent"
          ? `최신 ${recentDays}일 이내 활동 · 고정/결정 대기 항상 표시`
          : filterMode === "longtail"
            ? `롱테일: 활동 기간 ${LONGTAIL_MIN_SPAN_DAYS}일 이상 · ${LONGTAIL_MIN_ACTIVE_DAYS}일 이상 활동 · 고정/결정 대기 항상 표시`
            : "전체 행";
      top.appendChild(node("span", "wb-filter-hint", hint));
    }
    const again = node("button", "wb-refresh", loading ? "읽는 중…" : "새로 읽기");
    again.type = "button";
    again.disabled = loading;
    again.addEventListener("click", () => load());
    top.appendChild(again);
    if (data) {
      top.appendChild(node("span", "wb-when",
        `${new Date(data.generated_at * 1000).toLocaleTimeString()} 기준`));
    }
    host.appendChild(top);
    if (error) host.appendChild(node("div", "wb-error", `읽기 실패: ${error}`));
    if (!data) {
      if (!error) host.appendChild(node("div", "wb-empty", "읽는 중…"));
      return;
    }
    const broken = Object.entries(data.sources || {})
      .filter(([, v]) => v !== "ok" && v !== "absent");
    if (broken.length) {
      host.appendChild(node("div", "wb-error",
        "일부 출처를 읽지 못함: " + broken.map(([k, v]) => `${k} (${v})`).join(", ")));
    }
    const attention = data.attention || [];
    if (attention.length) host.appendChild(attentionBox(attention, nowS));
    if (!allRows.length) {
      host.appendChild(node("div", "wb-empty", "표시할 작업이 없습니다."));
      host.scrollTop = scroll;
      return;
    }
    if (allRows.length && !visibleRows.length) {
      host.appendChild(node("div", "wb-empty",
        `현재 표시 기준에 맞는 행이 없습니다. 「전체」를 고르면 ${allRows.length}개 행을 모두 봅니다.`));
    }
    const arranged = arrangeGroups(visibleRows, (data && data.groups) || []);
    const hasGroups = arranged.some((s) => s.kind === "group");
    const list = node("div", "wb-rows" + (hasGroups ? " grouped" : ""));
    if (!hasGroups) {
      for (const part of arranged) list.appendChild(rowView(part.row, nowS));
    } else {
      let solo = [];
      const flushSolo = () => {
        if (!solo.length) return;
        const box = node("section", "wb-standalone");
        const sh = node("div", "wb-standalone-head");
        sh.appendChild(node("span", "wb-standalone-tag", "단독 행"));
        sh.appendChild(node("span", "wb-standalone-hint",
          `그룹 없음 · ${solo.length}개`));
        box.appendChild(sh);
        const body = node("div", "wb-standalone-rows");
        for (const row of solo) {
          const el = rowView(row, nowS);
          el.classList.add("standalone");
          body.appendChild(el);
        }
        box.appendChild(body);
        list.appendChild(box);
        solo = [];
      };
      for (const part of arranged) {
        if (part.kind === "group") {
          flushSolo();
          list.appendChild(groupSection(part.group, part.rows, nowS));
        } else {
          solo.push(part.row);
        }
      }
      flushSolo();
    }
    if (list.childNodes.length) host.appendChild(list);
    /* Restore a canvas the user already scrolled; a canvas seen for the
       first time opens at its right edge, the newest end of the time axis. */
    host.querySelectorAll(".wb-flow").forEach((f) => {
      const id = f.dataset.row;
      if (!id) return;
      f.scrollLeft = flowScroll.has(id) ? (flowScroll.get(id) || 0) : f.scrollWidth;
    });
    host.scrollTop = scroll;
    restoreFocus();
    if (pendingScroll) {
      pendingScroll = false;
      scrollToSelected();
    }
  }

  /* One board read with its own deadline. `signal` is passed so api() keeps
     the deadline here instead of its shared 30 s abort, and skips the urgent
     control-socket path (which has its own 15 s limit and falls back to the
     shared deadline). */
  async function fetchBoard(path) {
    if (typeof AbortController !== "function") return api(path, { noBatch: true });
    const ctrl = new AbortController();
    const timer = setTimeout(() => {
      ctrl.abort(new Error(`작업 보드 읽기 시간 초과 (${REQUEST_TIMEOUT_MS / 1000}초)`));
    }, REQUEST_TIMEOUT_MS);
    try {
      return await api(path, { noBatch: true, signal: ctrl.signal });
    } finally {
      clearTimeout(timer);
    }
  }

  async function load() {
    const host = view();
    if (!host) return;
    if (!fixedHost && host.classList.contains("hidden")) return;
    const seq = ++sequence;
    loading = true; render();
    let retry = false;
    try {
      const qp = [];
      if (project) qp.push(`project=${encodeURIComponent(project)}`);
      if (paneSession) qp.push(`session=${encodeURIComponent(paneSession)}`);
      qp.push(`group=${encodeURIComponent(groupMode)}`);
      const q = `?${qp.join("&")}`;
      const response = await fetchBoard(`/api/workboard${q}`);
      const body = await response.json();
      if (seq !== sequence) return;
      if (!response.ok) throw Error(body.error || `HTTP ${response.status}`);
      data = body;
      hydrateFavorites(data);
      error = "";
    } catch (exc) {
      if (seq !== sequence) return;
      retry = true;
      error = String(exc.message || exc);
    } finally {
      if (seq === sequence) {
        loading = false; render();
        if (pollTimer) clearTimeout(pollTimer);
        pollTimer = setTimeout(load, retry ? RETRY_MS : POLL_MS);
      }
    }
  }

  function open() {
    render();
    load();
  }

  function stop() {
    sequence++;
    loading = false;
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  }

  return {
    open, stop, span, ago, deadline, clock, stateOf, layoutRow, routeEdges, flowGraph,
    nodeClass, isDecision, isRecentRow, isLongTailRow, rowMatchesFilter,
    isClosedRow, arrangeGroups, relatedRelations,
    COL_W, NODE_W, LANE_H, GUTTER,
  };
  }
  const page = createBoard();
  page.create = createBoard;
  return page;
})();
