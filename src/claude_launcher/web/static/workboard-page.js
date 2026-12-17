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
   - edges draw the relations: the issue tree (parent-child), dependency
     edges (blocks, related), issue-to-session work links, session spawn
     parent to child, and session or issue to plan, thread, message, decision
     and pin;
   - a node is clicked to open the detail panel below the canvas; a session's
     detail carries the `type for this session` input;
   - a decision waiting on the user that sits on an interested (pinned) row
     or is itself pinned is marked `hot` and repeated in the attention strip
     above the rows so it is noticed at a glance.

   Pinned rows and rows with an open decision for the user come first. The
   page reads again every 15 seconds while visible and stops when another
   page opens. */
globalThis.WorkboardPage = (() => {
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

  /* Tie-break when two nodes share a timestamp: structure first. */
  const KIND_RANK = {
    issue: 0, session: 1, plan: 2, thread: 3, pin: 4, message: 5,
    nudge: 6, gate: 7, ask: 8, qa: 9, spawn: 10, kill: 11, adopt: 12, restart: 13,
  };

  let data = null;
  let error = "";
  let loading = false;
  let sequence = 0;
  let pollTimer = null;
  let project = "";
  const drafts = new Map();      // session -> unsent text of its input box
  const flowScroll = new Map();  // row id -> horizontal scroll of its flow canvas
  let selected = null;           // {rowId, key} of the node open in the detail panel
  let pendingScroll = false;
  let focus = null;

  const view = () => (typeof document !== "undefined" && document.getElementById
    ? document.getElementById("work-view") : null);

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

  /* Whether an event is "interested": it is pinned itself, or it sits on a
     pinned row. The daemon sets `interested`; an older answer falls back to
     the event's own `pinned` flag. */
  function isInterested(e) {
    return e.interested != null ? !!e.interested : !!e.pinned;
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
    if (e.kind === "session") cls.push(`st-${stateOf(e).cls}`);
    if (selectedNow) cls.push("selected");
    return cls.join(" ");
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
    const events = (row && row.events) || [];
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
      if (e.kind === "issue" && e.issue_id) return issueBandOf(e.issue_id);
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
      const rootNode = {
        key: rootKey, eventId: null, kind: "epic", band: rootBandKey, col: 0,
        at: (row.issue && Number.isFinite(row.issue.updated_at)) ? row.issue.updated_at : null,
        title: (row && (row.title || rootId)) || rootId, event: null,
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
      rootBand.label = sessionRoot || "";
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
    const edgeSeen = new Set();
    const addEdge = (from, to, type) => {
      if (!from || !to || from === to) return;
      if (!nodeByKey.has(from) || !nodeByKey.has(to)) return;
      const sig = `${from}\u0000${to}\u0000${type}`;
      if (edgeSeen.has(sig)) return;
      edgeSeen.add(sig);
      edges.push({ from, to, type });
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
      if (ed.type === "parent-child") addEdge(b, a, "parent");
      else addEdge(a, b, "dep");
    }
    for (const e of events) {
      if (e.kind !== "issue" || !e.issue_id) continue;
      const kidKey = `issue:${e.issue_id}`;
      if (!nodeByKey.has(kidKey)) continue;
      const parented = edges.some((x) => x.to === kidKey && x.type === "parent");
      if (parented) continue;
      const parentKey = e.parent_issue && e.parent_issue !== e.issue_id
        ? issueKeyOf(e.parent_issue) : null;
      if (parentKey) addEdge(parentKey, kidKey, "parent");
      else if (rootKey) addEdge(rootKey, kidKey, "parent");
    }
    for (const e of events) {
      if (e.kind !== "session" || !e.session) continue;
      const sk = `session:${e.session}`;
      const linked = Array.isArray(e.issues) ? e.issues.slice() : [];
      for (const iid of linked) {
        const ik = issueKeyOf(iid);
        if (ik) addEdge(ik, sk, "works");
      }
      if (e.parent && nodeByKey.has(`session:${e.parent}`)) {
        addEdge(`session:${e.parent}`, sk, "spawn");
      }
    }
    for (const e of events) {
      if (!e.id || e.kind === "issue" || e.kind === "session") continue;
      const ek = e.id;
      const sk = e.session && nodeByKey.has(`session:${e.session}`) ? `session:${e.session}` : null;
      if (e.kind === "thread") {
        let linked = false;
        for (const iid of (Array.isArray(e.issues) ? e.issues : [])) {
          const ik = issueKeyOf(iid);
          if (ik) { addEdge(ik, ek, "thread"); linked = true; }
        }
        if (sk) addEdge(sk, ek, "attach");
        else if (!linked && rootKey) addEdge(rootKey, ek, "attach");
        continue;
      }
      if (e.kind === "pin") {
        const ik = e.pin_issue ? issueKeyOf(e.pin_issue) : null;
        if (ik) addEdge(ik, ek, "pin");
        if (sk) addEdge(sk, ek, "attach");
        else if (!ik && rootKey) addEdge(rootKey, ek, "attach");
        continue;
      }
      if (e.kind === "message") {
        const senders = (Array.isArray(e.sessions) && e.sessions.length)
          ? e.sessions : (e.session ? [e.session] : []);
        let linked = false;
        for (const name of senders) {
          if (nodeByKey.has(`session:${name}`)) {
            addEdge(`session:${name}`, ek, "attach");
            linked = true;
          }
        }
        if (!linked && rootKey) addEdge(rootKey, ek, "attach");
        continue;
      }
      if (sk) addEdge(sk, ek, "attach");
      else if (rootKey) addEdge(rootKey, ek, "attach");
    }

    return { root: rootKey, rootBand: rootBandKey, columns: col, bands, nodes, edges };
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

  function eventCard(e, nowS, selectedNow) {
    const cls = ["wb-ev", `k-${e.kind}`];
    if (e.pinned) cls.push("pinned");
    if (e.needs_user && !e.parked) cls.push("needs");
    if (e.parked) cls.push("parked");
    if (e.urgent) cls.push("urgent");
    if (e.for_parent) cls.push("for-parent");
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
    if (e.at != null) {
      const when = node("span", "wb-when", ago(e.at, nowS));
      when.title = new Date(e.at * 1000).toLocaleString();
      head.appendChild(when);
    }
    card.appendChild(head);

    if (e.kind === "session") {
      const line = node("div", "wb-session-state");
      const st = stateOf(e);
      const dot = node("span", `wb-dot st-${st.cls}`);
      dot.title = st.text;
      line.appendChild(dot);
      line.appendChild(node("span", "wb-state", st.text));
      if (e.role) line.appendChild(node("span", "wb-role", e.role));
      if (e.detail) line.appendChild(node("span", "wb-node-task", e.detail));
      card.appendChild(line);
      if (e.input) card.appendChild(inputBox(e.session));
    } else if (e.detail) {
      card.appendChild(node("div", "wb-ev-detail", e.detail));
    }

    if (e.kind === "issue") {
      const meta = node("div", "wb-ev-meta");
      if (e.status) meta.appendChild(node("span", `wb-issue-status s-${e.status}`, e.status));
      if (e.assignee) meta.appendChild(node("span", "wb-assignee", e.assignee));
      if (e.priority != null) meta.appendChild(node("span", "wb-priority", `P${e.priority}`));
      if (meta.childNodes.length) card.appendChild(meta);
    } else if (e.kind === "message") {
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
    if (row.needs_user) head.appendChild(node("span", "wb-badge needs", `결정 ${row.needs_user}`));
    if (row.parked) head.appendChild(node("span", "wb-badge parked", `정리 ${row.parked}`));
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
    return epic;
  }

  function selectNode(rowId, key) {
    if (selected && selected.rowId === rowId && selected.key === key) return;
    selected = { rowId, key };
    pendingScroll = false;
    render();
  }

  function nodeContent(n, nowS) {
    const e = n.event;
    const cls = n.kind === "epic"
      ? `wb-node k-epic wb-root-node${selected && selected.key === n.key ? " selected" : ""}`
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

  function edgePath(x1, y1, x2, y2) {
    const dx = x2 - x1;
    const c = Math.max(36, Math.min(160, Math.abs(dx) * 0.45));
    if (dx >= 0) {
      return `M ${x1} ${y1} C ${x1 + c} ${y1}, ${x2 - c} ${y2}, ${x2} ${y2}`;
    }
    const bulge = 26;
    return `M ${x1} ${y1} C ${x1 - c} ${y1 + bulge}, ${x2 + c} ${y2 + bulge}, ${x2} ${y2}`;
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

    const nodeByKey = new Map(layout.nodes.map((n) => [n.key, n]));
    for (const ed of layout.edges) {
      const a = nodeByKey.get(ed.from);
      const b = nodeByKey.get(ed.to);
      if (!a || !b) continue;
      const ax = GUTTER + a.col * COL_W;
      const bx = GUTTER + b.col * COL_W;
      const ay = AXIS_H + (laneIndex.get(a.band) || 0) * LANE_H + LANE_H / 2;
      const by = AXIS_H + (laneIndex.get(b.band) || 0) * LANE_H + LANE_H / 2;
      const forward = bx >= ax;
      const x1 = forward ? ax + NODE_W : ax;
      const x2 = forward ? bx : bx + NODE_W;
      const path = document.createElementNS(SVG, "path");
      path.setAttribute("class", `wb-edge e-${ed.type}`);
      path.setAttribute("d", edgePath(x1, ay, x2, by));
      path.setAttribute("marker-end", `url(#${markerId})`);
      const tip = document.createElementNS(SVG, "title");
      tip.textContent = `${ed.from} → ${ed.to} (${ed.type})`;
      path.appendChild(tip);
      svg.appendChild(path);
    }
    inner.appendChild(svg);

    // nodes
    for (const n of layout.nodes) {
      const btn = nodeContent(n, nowS);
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
      try { flow.setPointerCapture(ev.pointerId); } catch { /* not capturable */ }
    });
    flow.addEventListener("pointermove", (ev) => {
      if (!drag || ev.pointerId !== drag.id) return;
      const dx = ev.clientX - drag.x;
      if (!drag.moved && Math.abs(dx) > 4) {
        drag.moved = true;
        flow.classList.add("dragging");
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

    if (flowScroll.has(row.id)) flow.scrollLeft = flowScroll.get(row.id) || 0;
    return flow;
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
      const box = node("div", "wb-ev k-epic selected");
      const head = node("div", "wb-ev-head");
      head.appendChild(node("span", "wb-ev-kind", "에픽"));
      const title = node(row.issue && row.issue.id ? "a" : "span", "wb-ev-title",
        (row.issue && row.issue.title) || row.title || row.id);
      if (row.issue && row.issue.id) title.href = `#/beads/${encodeURIComponent(row.issue.id)}`;
      head.appendChild(title);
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
      panel.appendChild(box);
      return panel;
    }
    const e = (row.events || []).find((x) => x.id === selKey);
    if (!e) {
      panel.appendChild(node("div", "wb-detail-hint",
        "노드를 누르면 상세와 세션 입력이 여기에 표시됩니다."));
      return panel;
    }
    panel.appendChild(eventCard(e, nowS, true));
    return panel;
  }

  function rowView(row, nowS) {
    const el = node("div", "wb-row"
      + (row.pinned ? " pinned" : "")
      + (row.needs_user ? " has-needs" : ""));
    el.dataset.issue = row.id;
    el.dataset.kind = row.kind;
    el.appendChild(epicCell(row, nowS));
    const layout = layoutRow(row);
    el.appendChild(flowCanvas(row, layout, nowS));
    el.appendChild(detailPanel(row, layout, nowS));
    return el;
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

  function render() {
    const host = view();
    if (!host) return;
    const scroll = host.scrollTop;
    saveFocus();
    host.querySelectorAll(".wb-flow").forEach((f) => {
      if (f.dataset.row) flowScroll.set(f.dataset.row, f.scrollLeft);
    });
    host.replaceChildren();
    const top = node("div", "wb-top");
    top.appendChild(node("h2", "wb-title", "Work"));
    const c = data && data.counts;
    if (c) {
      let summary = `행 ${c.rows} · 응답 대기 ${c.needs_user} · 고정 ${c.pinned_rows} · ` +
        `실행 세션 ${c.live_sessions} · 작업 중 ${c.busy_sessions}`;
      if (c.interested_waiting) summary += ` · 관심 대기 ${c.interested_waiting}`;
      top.appendChild(node("span", "wb-summary", summary));
    }
    const pick = node("select", "wb-project-pick");
    pick.appendChild(new Option("모든 프로젝트", ""));
    for (const p of (data && data.projects) || []) pick.appendChild(new Option(p, p));
    pick.value = project;
    pick.addEventListener("change", () => { project = pick.value; load(); });
    top.appendChild(pick);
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
    const nowS = Date.now() / 1000;
    const broken = Object.entries(data.sources || {})
      .filter(([, v]) => v !== "ok" && v !== "absent");
    if (broken.length) {
      host.appendChild(node("div", "wb-error",
        "일부 출처를 읽지 못함: " + broken.map(([k, v]) => `${k} (${v})`).join(", ")));
    }
    const attention = data.attention || [];
    if (attention.length) host.appendChild(attentionBox(attention, nowS));
    if (!(data.rows || []).length) {
      host.appendChild(node("div", "wb-empty", "표시할 작업이 없습니다."));
      host.scrollTop = scroll;
      return;
    }
    const list = node("div", "wb-rows");
    for (const row of data.rows) list.appendChild(rowView(row, nowS));
    host.appendChild(list);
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
    if (!host || host.classList.contains("hidden")) return;
    const seq = ++sequence;
    loading = true; render();
    let retry = false;
    try {
      const q = project ? `?project=${encodeURIComponent(project)}` : "";
      const response = await fetchBoard(`/api/workboard${q}`);
      const body = await response.json();
      if (seq !== sequence) return;
      if (!response.ok) throw Error(body.error || `HTTP ${response.status}`);
      data = body; error = "";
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
    open, stop, span, ago, deadline, clock, stateOf, layoutRow, nodeClass, isDecision,
    COL_W, NODE_W, LANE_H, GUTTER,
  };
})();
