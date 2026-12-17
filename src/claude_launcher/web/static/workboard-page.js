/* The work board (#/work, claunch-7oy1d): the 2-D matrix of open top-level
   beads issues (epics) and their progress events.

   One read, GET /api/workboard (daemon/workboard.py), built on demand from
   the daemon's own records. The page draws:

   - one row per epic (or per session tree when the work has no issue), the
     left cell naming the issue, its status, the session counts and the
     child-issue progress bar;
   - the right side split into fixed columns, each carrying the row's
     ``events`` of that kind: decisions waiting on the user (gates, nudges,
     asks, QA, spawn/kill/adopt/restart requests), sessions (with the
     ``type for this session`` input), plan, child issues, thread messages,
     mesh messages and interest pins.

   Pinned rows and rows with an open decision for the user come first; a
   pinned row and a decision event carry their own highlight. The page reads
   again every 15 seconds while visible and stops when another page opens. */
globalThis.WorkboardPage = (() => {
  const POLL_MS = 15000;

  /* The right side's columns, in order. A column takes every event whose
     kind it names. */
  const KIND_COLUMNS = [
    { key: "decisions", title: "결정 필요",
      kinds: ["nudge", "gate", "ask", "qa", "spawn", "kill", "adopt", "restart"] },
    { key: "sessions", title: "세션", kinds: ["session"] },
    { key: "plan", title: "plan", kinds: ["plan"] },
    { key: "issues", title: "하위 일감", kinds: ["issue"] },
    { key: "threads", title: "스레드", kinds: ["thread"] },
    { key: "messages", title: "메시지", kinds: ["message"] },
    { key: "pins", title: "pin", kinds: ["pin"] },
  ];

  let data = null;
  let error = "";
  let loading = false;
  let sequence = 0;
  let pollTimer = null;
  let project = "";
  const drafts = new Map();   // session -> unsent text of its input box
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

  /* The events of one row grouped into the columns' keys. */
  function groupEvents(events) {
    const out = {};
    for (const col of KIND_COLUMNS) out[col.key] = [];
    const map = new Map();
    for (const col of KIND_COLUMNS) for (const k of col.kinds) map.set(k, col.key);
    for (const e of events || []) {
      const key = map.get(e.kind);
      if (key) out[key].push(e);
    }
    return out;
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

  function eventCard(e, nowS) {
    const cls = ["wb-ev", `k-${e.kind}`];
    if (e.pinned) cls.push("pinned");
    if (e.needs_user && !e.parked) cls.push("needs");
    if (e.parked) cls.push("parked");
    if (e.urgent) cls.push("urgent");
    if (e.for_parent) cls.push("for-parent");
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

  function rowView(row, nowS) {
    const el = node("div", "wb-row"
      + (row.pinned ? " pinned" : "")
      + (row.needs_user ? " has-needs" : ""));
    el.dataset.issue = row.id;
    el.dataset.kind = row.kind;
    el.appendChild(epicCell(row, nowS));
    const groups = groupEvents(row.events);
    for (const col of KIND_COLUMNS) {
      const cell = node("div", `wb-cell col-${col.key}`);
      cell.dataset.col = col.key;
      const list = groups[col.key];
      if (!list.length) cell.appendChild(node("span", "wb-empty-cell", "—"));
      else for (const e of list) cell.appendChild(eventCard(e, nowS));
      el.appendChild(cell);
    }
    return el;
  }

  function matrixHead() {
    const head = node("div", "wb-mhead");
    head.appendChild(node("div", "wb-head-epic", "에픽 · 최상위 일감"));
    for (const col of KIND_COLUMNS) {
      head.appendChild(node("div", `wb-head-col col-${col.key}`, col.title));
    }
    return head;
  }

  function render() {
    const host = view();
    if (!host) return;
    const scroll = host.scrollTop;
    saveFocus();
    host.replaceChildren();
    const top = node("div", "wb-top");
    top.appendChild(node("h2", "wb-title", "Work"));
    const c = data && data.counts;
    if (c) {
      top.appendChild(node("span", "wb-summary",
        `행 ${c.rows} · 응답 대기 ${c.needs_user} · 고정 ${c.pinned_rows} · ` +
        `실행 세션 ${c.live_sessions} · 작업 중 ${c.busy_sessions}`));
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
    if (!(data.rows || []).length) {
      host.appendChild(node("div", "wb-empty", "표시할 작업이 없습니다."));
      return;
    }
    const matrix = node("div", "wb-matrix");
    matrix.appendChild(matrixHead());
    for (const row of data.rows) matrix.appendChild(rowView(row, nowS));
    host.appendChild(matrix);
    host.scrollTop = scroll;
    restoreFocus();
  }

  async function load() {
    const host = view();
    if (!host || host.classList.contains("hidden")) return;
    const seq = ++sequence;
    loading = true; render();
    try {
      const q = project ? `?project=${encodeURIComponent(project)}` : "";
      const response = await api(`/api/workboard${q}`);
      const body = await response.json();
      if (seq !== sequence) return;
      if (!response.ok) throw Error(body.error || `HTTP ${response.status}`);
      data = body; error = "";
    } catch (exc) {
      if (seq !== sequence) return;
      error = String(exc.message || exc);
    } finally {
      if (seq === sequence) {
        loading = false; render();
        if (pollTimer) clearTimeout(pollTimer);
        pollTimer = setTimeout(load, POLL_MS);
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

  return { open, stop, span, ago, deadline, stateOf, groupEvents, KIND_COLUMNS };
})();
