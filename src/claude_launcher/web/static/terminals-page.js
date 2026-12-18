/* The Terminals page (#/terminals, claunch-supqt.2): every remote terminal
   enrolled with this daemon (docs/remote-terminal.md), what each session may
   do on it, and the commands that ran there.

   What it reads: GET /api/terminals ({terminals, requests, grants}) and
   GET /api/terminal-audit ({active, ended}: the jobs still queued or running
   and the newest ended ones from the daemon's audit log, whose command and
   output head were masked before they were written).

   What it writes: nothing of its own. Every button posts to a person's route
   that the notice card and the session's #term-remote line already use
   (/api/terminals/<id>/{approve,reject,revoke},
   /api/terminal-requests/<id>/{approve,reject},
   /api/terminal-grants/<id>/{revoke,extend}) through app.js's `terminalPost`, and the
   daemon takes those only from the dashboard's login cookie (d-approve-path).

   app.js hands its hooks over at load with `TerminalsPage.create({...})`, as
   PrPage takes `api`: `api(path, opts)` is the page's request layer (base
   path, connection budget, 401 re-login), `post(path, body)` is
   `terminalPost` (returns "" or the refusal's text), `expiries()` returns
   TERMINAL_EXPIRIES ([expiry, label, title] rows), `badge(count)` sets the
   menu badge and `grantVerbs(grant)` is `terminalGrantVerbs` (Extend, Forever
   on/off, Revoke -- the same buttons as the #term-remote line).

   The model functions below are plain data so tests/web/terminalspage_check.js
   runs them without a page. */
globalThis.TerminalsPage = (() => {
  const POLL_MS = 5000;
  const VIEW = "terminals-view";
  const AUDIT_LIMIT = 50;

  let hooks = { api: null, post: null, expiries: null, badge: null, grantVerbs: null };
  let timer = null;
  let busy = new Set();   // "<path>" in flight
  let error = "";
  let last = null;        // {list, audit, listError, auditError}

  function create(spec) {
    hooks = { ...hooks, ...(spec || {}) };
  }

  /* ---- model ---------------------------------------------------------- */

  function osText(platform) {
    const p = platform || {};
    return [p.os, p.release, p.arch].filter(Boolean).join(" ") || "?";
  }

  /* The buttons a terminal row shows, by its enrolment state: [label, class,
     title, path]. A rejected or revoked terminal has none -- it enrols again
     with `claunch terminal run`. */
  function terminalVerbs(rec) {
    const base = `/api/terminals/${encodeURIComponent(rec.terminal_id)}`;
    if (rec.status === "pending") {
      return [
        ["Approve", "approve", "let this PC run commands for sessions you grant", `${base}/approve`],
        ["Reject", "clear", "refuse the enrolment; the PC gets no token", `${base}/reject`],
      ];
    }
    if (rec.status === "approved") {
      return [["Revoke", "clear",
        "end this terminal's token and every grant on it; running commands are stopped",
        `${base}/revoke`]];
    }
    return [];
  }

  /* A pending session request's buttons: one approve per expiry, then reject.
     [label, class, title, path, body]. */
  function requestVerbs(req, expiries) {
    const base = `/api/terminal-requests/${encodeURIComponent(req.id)}`;
    return (expiries || []).map(([expiry, text, title]) =>
      [text, "approve", title, `${base}/approve`, { expiry }]
    ).concat([["Reject", "clear", "refuse the request; nothing runs", `${base}/reject`, null]]);
  }

  /* A grant's buttons come from app.js (`terminalGrantVerbs`, shared with
     the #term-remote line) so the two places offer the same verbs. Without
     the hook only Revoke is drawn. */
  function grantVerbs(grant) {
    if (typeof hooks.grantVerbs === "function") return hooks.grantVerbs(grant);
    return [["Revoke", "clear", "end this session's access now; its running commands are stopped",
      `/api/terminal-grants/${encodeURIComponent(grant.id)}/revoke`, null]];
  }

  /* What needs a person: terminals waiting to enrol and session requests
     waiting for a grant. The menu badge shows this count. */
  function waitingCount(list) {
    const doc = list || {};
    const terminals = (doc.terminals || []).filter((t) => t.status === "pending").length;
    const requests = (doc.requests || []).filter((r) => r.status === "pending").length;
    return terminals + requests;
  }

  const STATUS_ORDER = { pending: 0, approved: 1, rejected: 2, revoked: 3 };

  function buildModel(list, audit) {
    const doc = list || {};
    const terminals = (doc.terminals || []).slice().sort((a, b) =>
      ((STATUS_ORDER[a.status] ?? 9) - (STATUS_ORDER[b.status] ?? 9)) ||
      String(a.name || "").localeCompare(String(b.name || "")));
    const requests = (doc.requests || []).filter((r) => r.status === "pending");
    const grants = (doc.grants || []).filter((g) => (g.state || "active") === "active");
    const a = audit || {};
    const jobs = (a.active || []).concat(a.ended || []);
    return {
      terminals: terminals.map((t) => ({
        id: t.terminal_id,
        name: t.name || t.terminal_id,
        os: osText(t.platform),
        host: t.hostname || "",
        status: t.status || "?",
        online: !!t.online,
        heartbeat: t.last_heartbeat_at || "",
        lease: !!t.pool_lease_active,
        running: (t.running || []).length,
        verbs: terminalVerbs(t),
      })),
      requests: requests.map((r) => ({
        id: r.id, session: r.session || "?", terminal: r.terminal || r.terminal_id || "?",
        reason: r.reason || "", at: r.requested_at_iso || "",
      })),
      grants: grants.map((g) => ({
        id: g.id, session: g.session || "?", terminal: g.terminal || g.terminal_id || "?",
        expiry: g.expiry || "?", expires: g.expires_at_iso || "", granted: g.granted_at_iso || "",
        by: g.granted_by || "", before_forever: g.before_forever || null,
      })),
      jobs: jobs.map((j) => ({
        id: j.job_id, session: j.session || "?", terminal: j.terminal || j.terminal_id || "?",
        shell: j.shell || "", cwd: j.cwd || "", command: j.command || "",
        state: j.state || "?", exit: j.exit_code, start: j.created_at || "",
        end: j.ended_at || "", head: j.output_head || "",
      })),
      waiting: waitingCount(doc),
      empty: !terminals.length,
      truncated: !!a.truncated,
    };
  }

  /* ---- reads ---------------------------------------------------------- */

  async function readJson(path) {
    if (typeof hooks.api !== "function") throw new Error("no api() injected");
    const resp = await hooks.api(path);
    let body = {};
    try { body = await resp.json(); } catch { body = {}; }
    if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
    return body;
  }

  async function load() {
    const out = { list: null, audit: null, listError: "", auditError: "" };
    const [list, audit] = await Promise.allSettled([
      readJson("/api/terminals"),
      readJson(`/api/terminal-audit?limit=${AUDIT_LIMIT}`),
    ]);
    if (list.status === "fulfilled") out.list = list.value;
    else out.listError = String(list.reason && list.reason.message || list.reason);
    if (audit.status === "fulfilled") out.audit = audit.value;
    else out.auditError = String(audit.reason && audit.reason.message || audit.reason);
    return out;
  }

  /* ---- drawing -------------------------------------------------------- */

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function shortTime(iso) {
    if (!iso) return "-";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString();
  }

  function table(head, rows) {
    const t = el("table", "term-admin-table");
    const tr = el("tr");
    for (const h of head) tr.appendChild(el("th", "", h));
    const thead = el("thead");
    thead.appendChild(tr);
    t.appendChild(thead);
    const tbody = el("tbody");
    for (const r of rows) tbody.appendChild(r);
    t.appendChild(tbody);
    return t;
  }

  function cell(row, text, className) {
    const td = el("td", className || "", text);
    row.appendChild(td);
    return td;
  }

  function actionCell(row, verbs) {
    const td = el("td", "term-admin-actions");
    for (const [text, cls, title, path, body] of verbs) {
      const b = el("button", `wf-btn ${cls}`, text);
      b.title = title;
      b.disabled = busy.has(path);
      b.addEventListener("click", () => act(path, body));
      td.appendChild(b);
    }
    row.appendChild(td);
  }

  function section(root, title, note) {
    const box = el("section", "term-admin-section");
    box.appendChild(el("h3", "", title));
    if (note) box.appendChild(el("p", "wf-note", note));
    root.appendChild(box);
    return box;
  }

  function render() {
    const root = document.getElementById(VIEW);
    if (!root) return;
    const state = last || { list: null, audit: null, listError: "", auditError: "" };
    const m = buildModel(state.list, state.audit);
    const page = el("div", "term-admin");
    const top = el("div", "term-admin-head");
    top.appendChild(el("h2", "", "Terminals"));
    const again = el("button", "wf-btn", "Refresh");
    again.addEventListener("click", () => refresh());
    top.appendChild(again);
    page.appendChild(top);
    page.appendChild(el("p", "wf-note",
      "Remote PCs enrolled with this daemon (docs/remote-terminal.md). Approving, granting " +
      "and revoking work only from this dashboard; sessions ask with terminal_request."));
    if (error) page.appendChild(el("div", "tr-error", error));
    if (state.listError) page.appendChild(el("div", "tr-error", `terminals: ${state.listError}`));

    const ts = section(page, `Terminals (${m.terminals.length})`);
    if (m.empty) {
      ts.appendChild(el("p", "wf-note", "No terminal has enrolled. On the remote PC run:"));
      ts.appendChild(el("pre", "term-admin-howto",
        "claunch terminal add-daemon http://<this daemon's address>:<port>\nclaunch terminal run"));
      ts.appendChild(el("p", "wf-note", "Its enrolment then waits here for Approve."));
    } else {
      ts.appendChild(table(
        ["Name", "OS", "Status", "Online", "Last heartbeat", "Pool lease", "Running", ""],
        m.terminals.map((t) => {
          const r = el("tr", `term-admin-row ${t.status}`);
          const name = cell(r, t.name);
          name.title = `${t.id}${t.host ? ` · ${t.host}` : ""}`;
          cell(r, t.os);
          cell(r, t.status, `term-admin-status ${t.status}`);
          cell(r, t.status === "approved" ? (t.online ? "online" : "offline") : "-",
            t.online ? "term-admin-on" : "term-admin-off");
          cell(r, shortTime(t.heartbeat));
          cell(r, t.lease ? "lease in progress" : "-");
          cell(r, String(t.running));
          actionCell(r, t.verbs);
          return r;
        })));
    }

    const expiries = typeof hooks.expiries === "function" ? hooks.expiries() : [];
    const rs = section(page, `Waiting session requests (${m.requests.length})`);
    if (!m.requests.length) rs.appendChild(el("p", "wf-note", "no session is waiting for a grant"));
    else {
      rs.appendChild(table(["Session", "Terminal", "Reason", "Asked", ""],
        m.requests.map((q) => {
          const r = el("tr");
          cell(r, q.session);
          cell(r, q.terminal);
          cell(r, q.reason || "-");
          cell(r, shortTime(q.at));
          actionCell(r, requestVerbs(q, expiries));
          return r;
        })));
    }

    const gs = section(page, `Grants (${m.grants.length})`);
    if (!m.grants.length) gs.appendChild(el("p", "wf-note", "no session holds a terminal"));
    else {
      gs.appendChild(table(["Session", "Terminal", "Expiry", "Ends", "Granted", ""],
        m.grants.map((g) => {
          const r = el("tr");
          cell(r, g.session);
          cell(r, g.terminal);
          cell(r, g.expiry);
          cell(r, g.expiry === "1h" ? shortTime(g.expires)
            : g.expiry === "session" ? "when the session ends" : "no limit");
          cell(r, `${shortTime(g.granted)}${g.by ? ` (${g.by})` : ""}`);
          actionCell(r, grantVerbs(g));
          return r;
        })));
    }

    const js = section(page, "Recent commands",
      "Commands and output heads as the audit log keeps them, secrets masked. " +
      `Newest first, up to ${AUDIT_LIMIT}.`);
    if (state.auditError) js.appendChild(el("div", "tr-error", `history: ${state.auditError}`));
    else if (!m.jobs.length) js.appendChild(el("p", "wf-note", "no command has run"));
    else {
      js.appendChild(table(["Started", "Session", "Terminal", "Command", "State", "Exit"],
        m.jobs.map((j) => {
          const r = el("tr", `term-admin-job ${j.state}`);
          cell(r, shortTime(j.start));
          cell(r, j.session);
          cell(r, j.terminal);
          const c = cell(r, j.command, "term-admin-cmd");
          c.title = [j.shell && `shell: ${j.shell}`, j.cwd && `cwd: ${j.cwd}`,
            j.end && `ended: ${shortTime(j.end)}`, j.head && `output:\n${j.head}`]
            .filter(Boolean).join("\n");
          cell(r, j.state);
          cell(r, j.exit === null || j.exit === undefined ? "-" : String(j.exit));
          return r;
        })));
      if (m.truncated) js.appendChild(el("p", "wf-note", "older lines are in the daemon's audit.jsonl"));
    }
    root.replaceChildren(page);
  }

  /* ---- actions -------------------------------------------------------- */

  async function act(path, body) {
    if (busy.has(path) || typeof hooks.post !== "function") return;
    busy.add(path);
    render();
    try {
      error = await hooks.post(path, body || {});
    } finally {
      busy.delete(path);
    }
    await refresh();
  }

  async function refresh() {
    last = await load();
    if (last.list && typeof hooks.badge === "function") hooks.badge(waitingCount(last.list));
    render();
  }

  function open() {
    stop();
    error = "";
    render();
    refresh();
    timer = setInterval(refresh, POLL_MS);
  }

  function stop() {
    if (timer) clearInterval(timer);
    timer = null;
  }

  return {
    create, open, stop, refresh,
    buildModel, terminalVerbs, requestVerbs, grantVerbs, waitingCount, osText,
  };
})();
