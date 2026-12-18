// What each key shows and what a press asks for. No I/O here: app.js reads
// the daemon and hands this module a view; the tests call it directly.
"use strict";

const PREFIX = "com.ulanzi.ulanzistudio.claunch.";
const ACTIONS = ["status", "daemon", "browser", "prev", "next", "pane"];
// The key's background, the same per action as the manifest's images.
const COLOURS = { status: "#3a2b2b", daemon: "#2b3a2f", browser: "#2b333a",
  prev: "#33303a", next: "#33303a", pane: "#3a372b" };
function colourOf(action) { return COLOURS[action] || "#2b2f3a"; }
const KINDS = { approvals: "Approve", qa: "QA", sessions: "Running" };
const PANES = { qa: "QA", threads: "Threads", plan: "Plan", wrapup: "Wrapup", run: "Run" };

function actionOf(uuid) {
  const name = String(uuid || "").startsWith(PREFIX) ? uuid.slice(PREFIX.length) : "";
  return ACTIONS.includes(name) ? name : "";
}

function short(name, n = 10) {
  const s = String(name || "");
  return s.length > n ? s.slice(0, n - 1) + "…" : s;
}

/* The figures the status keys show, from the daemon's own answers. Any
   answer may be null (not read, or failed): its figure is null then. */
function figures(raw) {
  const out = { approvals: null, qa: null, sessions: null };
  const sr = raw.spawnRequests;
  if (sr && Array.isArray(sr.requests)) {
    // The dashboard's gate cards show pending and failed requests (app.js
    // refreshSpawnGate): both still wait on the person.
    const open = sr.requests.filter((r) => r && (r.status === "pending" || r.status === "failed"))
      .sort((a, b) => String(a.requested_at || "").localeCompare(String(b.requested_at || "")));
    out.approvals = { count: open.length,
      first: open[0] ? { session: open[0].session || "", id: String(open[0].id || "") } : null };
  }
  const qa = raw.qaRail;
  if (qa && qa.sessions && typeof qa.sessions === "object") {
    let count = 0;
    let first = null;
    for (const [session, row] of Object.entries(qa.sessions)) {
      count += Number(row && row.unresolved) || 0;
      for (const w of (row && row.waiting) || []) {
        const at = String(w.updated_at || "");
        if (!first || at < first.at) first = { session, item: String(w.id || ""), at };
      }
    }
    out.qa = { count, first: first ? { session: first.session, item: first.item } : null };
  }
  const ss = raw.sessions;
  if (ss && ss.counts && typeof ss.counts.running === "number") {
    out.sessions = { count: ss.counts.running, first: null };
  }
  return out;
}

/* The browser row a command for `target` goes to, as the daemon would pick it. */
function targetRow(clients, target) {
  const rows = (clients && clients.clients) || [];
  if (!target || target === "auto") {
    const id = clients && clients.auto;
    return rows.find((r) => r.client_id === id) || null;
  }
  return rows.find((r) => r.client_id === target) || null;
}

function render(action, settings, view) {
  const s = settings || {};
  const row = view.row;
  switch (action) {
    case "status": {
      const kind = KINDS[s.kind] ? s.kind : "approvals";
      const fig = view.figures ? view.figures[kind] : null;
      return `${KINDS[kind]}\n${fig ? fig.count : "-"}`;
    }
    case "daemon":
      return view.daemon ? `Daemon\n${short(view.daemon.label)}` : "Daemon\noff";
    case "browser": {
      if (!view.target || view.target === "auto") return `Browser\nAuto${row ? "" : "\n(none)"}`;
      return `Browser\n${short(row ? row.label : "gone")}`;
    }
    case "prev": return `◀ Prev\n${short(row && row.prev) || "-"}`;
    case "next": return `Next ▶\n${short(row && row.next) || "-"}`;
    case "pane": {
      const pane = PANES[s.pane] ? s.pane : "threads";
      return `${PANES[pane]}\n${short(row && row.session) || "-"}`;
    }
    default: return "";
  }
}

function paneHash(session, pane, item) {
  let h = `#/s/${encodeURIComponent(session)}?pane=${encodeURIComponent(pane)}`;
  if (item) h += `&item=${encodeURIComponent(item)}`;
  return h;
}

/* What a press asks the daemon for: {action, args, fallback} where fallback
   is the dashboard address to open in a new tab when no browser took the
   command, or null when a new tab would not do it (prev/next have no
   history there). Null when the key has nothing to do. */
function press(action, settings, view) {
  const s = settings || {};
  switch (action) {
    case "status": {
      const kind = KINDS[s.kind] ? s.kind : "approvals";
      const fig = view.figures ? view.figures[kind] : null;
      const first = fig && fig.first;
      if (kind === "approvals" && first && (first.session || first.id)) {
        // the session that asked, and the request's own gate card (a
        // failed request's card waits for Retry / Manual / Reject)
        return { action: first.id ? "show_gate" : "open_session",
                 args: first.id ? { type: "spawn", rid: first.id, session: first.session }
                                : { session: first.session },
                 fallback: `#/s/${encodeURIComponent(first.session)}` };
      }
      if (kind === "qa" && first && first.session) {
        return { action: "open_pane", args: { session: first.session, pane: "qa", item: first.item },
                 fallback: paneHash(first.session, "qa", first.item) };
      }
      return { action: "open_hash", args: { hash: "#/" }, fallback: "#/" };
    }
    case "prev": return { action: "session_prev", args: {}, fallback: null };
    case "next": return { action: "session_next", args: {}, fallback: null };
    case "pane": {
      const pane = PANES[s.pane] ? s.pane : "threads";
      const session = view.row && view.row.session;
      return { action: "open_pane", args: { pane },
               fallback: session ? paneHash(session, pane) : null };
    }
    default: return null;
  }
}

/* The item after `current` in `list`, wrapping; the first when absent. */
function cycle(list, current) {
  if (!list.length) return undefined;
  const i = list.indexOf(current);
  return list[(i + 1) % list.length];
}

module.exports = { PREFIX, ACTIONS, COLOURS, colourOf, KINDS, PANES, actionOf, short, figures, targetRow,
                   render, press, cycle, paneHash };
