/* Sub procedures of a cflow v2 run (docs/cflow-v2.md 2.12.1-2.12.3,
   claunch-8t5r0).

   Three surfaces read the same data:

   - SubprocUi.card(li, row): a line under the session card's v2 line while
     the session's run is inside a sub procedure call -- the procedure, fork
     or inline, and a fork that fell back to inline (claunch-8t5r0.3).
   - SubprocUi.header(): ONE icon-sized button in #term-header for the
     attached session, and the fact itself on a row BELOW the bar
     (#term-subproc-row) that the button toggles (claunch-y3fxf.1.3: the
     label used to sit in the bar and ate its width). A fallback is amber
     and carries its cause; a canvas tile's copy gets its own row inside
     the tile's header host. Both read `subprocs` of the session's
     /api/cflow2/rail row (daemon/cflow2_web.rail_subprocs); the
     notification of a fallback is the daemon's own (spawn_events, kind
     fallback).
   - SubprocPane: the split pane behind the header's ⤷ sub button. It lists
     the run's calls so far, open and finished, with a link to each callee
     run (`calls` of the same answer, claunch-5h24e.2), then
     every procedure the run could call (GET /api/cflow2/procedures), the
     ones that cannot run now disabled with the reason as their tooltip,
     an "available only" filter, a call as the user (POST /api/cflow2/call),
     and the procedure packs with their role filter (GET/POST
     /api/cflow2/packs*, claunch-8t5r0.4/.5).

   All text from the daemon goes in through textContent. */

function subprocNode(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

function subprocRailRow(name) {
  const cache = typeof cflow2RailCache === "object" && cflow2RailCache ? cflow2RailCache : {};
  const row = name ? cache[name] || null : null;
  // The rail hands an ended session over as a pointer (four words, no `cwd`)
  // until its whole row has been read. Such a row cannot answer a read
  // addressed to the run's directory, and drawing a chip from it would send
  // `cwd=undefined` to the daemon -- so it is "no run" here, the same answer
  // a session without a v2 run gets (claunch-dkqvr.1).
  if (row && typeof cflow2RailWhole === "function" && !cflow2RailWhole(row)) return null;
  return row;
}

/* One open call as a short phrase and a tooltip. `fallback` is the fork that
   could not happen: the call runs inline and the user is told why. */
function subprocDescribe(s) {
  if (s.masked_fail) {
    /* an invoke's callee failed and went on as an empty ok (docs/cflow-v2.md
       2.17.1, DECISION C): the call is over, the failure stays visible */
    const why = s.masked_fail.reason || "reason unknown";
    return { mode: "fail", fell: true, masked: true,
      title: [`sub procedure ${s.procedure} (call ${s.id || "?"}, invoke)`,
        `from node ${s.label || "?"}`,
        `${s.masked_fail.outcome || "fail"} passed on as ok (fail: value): ${why}`].join("\n") };
  }
  const fell = !!s.fallback;
  const mode = fell ? "fork→inline" : s.mode === "fork"
    ? ((s.fork || {}).status === "queued" ? "fork (starting)" : "fork") : "inline";
  const lines = [
    `sub procedure ${s.procedure} (call ${s.id}${s.by === "user" ? ", called by you" : ""})`,
    `from task ${s.label || "?"}`,
    `mode: ${mode}`,
  ];
  if ((s.fork || {}).session) lines.push(`fork session: ${s.fork.session}`);
  if (fell) lines.push(`fork failed, running inline: ${s.fallback.cause || "cause unknown"}`);
  if (s.handle) lines.push(`async handle: ${s.handle}`);
  if (s.pool_wait) lines.push(`waiting for the fork pool: ${s.pool_wait.why || ""}`);
  if (s.preempt) lines.push("runs before the rest of the run");
  const shown = s.handle ? `${mode} · async` : s.pool_wait && !fell ? `${mode} (pool wait)` : mode;
  return { mode: shown, fell, title: lines.join("\n") };
}

function subprocSummary(subs) {
  // a callee failure passed on as ok is the line shown first (DECISION C)
  const first = subs.find((s) => s.masked_fail) || subs[0];
  const d = subprocDescribe(first);
  const more = subs.length > 1 ? ` (+${subs.length - 1})` : "";
  const tail = d.masked ? `fail: ${first.masked_fail.reason || "reason unknown"}` : d.mode;
  return { text: `⤷ sub ${first.procedure} · ${tail}${more}`,
    fell: subs.some((s) => !!s.fallback || !!s.masked_fail),
    title: subs.map((s) => subprocDescribe(s).title).join("\n\n") };
}

globalThis.SubprocUi = (() => {
  function card(li, row) {
    const subs = (row && row.subprocs) || [];
    const old = li.querySelector(".sess-subproc");
    if (!subs.length) { if (old) old.remove(); return; }
    const sum = subprocSummary(subs);
    const line = old || subprocNode("div", null, "sess-subproc");
    const sig = JSON.stringify([sum.text, sum.fell, sum.title]);
    if (line.dataset.sig !== sig) {
      line.dataset.sig = sig;
      line.textContent = sum.text;
      line.title = sum.title;
      line.classList.toggle("fallback", sum.fell);
    }
    // Below the run's own line, which the caller may create after this.
    const place = () => {
      const v2 = li.querySelector(".sess-cflow2");
      if (v2 && v2.nextSibling !== line) v2.after(line);
      else if (!v2 && line.parentNode !== li) li.appendChild(line);
    };
    place();
    if (typeof queueMicrotask === "function") queueMicrotask(place);
  }

  /* The bar keeps ONE icon-sized button; the sentence moves to a row below it
     (claunch-y3fxf.1.3, th-e4f8bf m-1d260c87: 「버튼 하나만 남기고 토글되는
     헤더바 아래 라인으로」). The old chip carried the procedure name as its
     label and that label ate the header's width. */
  const boundToggles = new WeakSet();

  function paneOpen() {
    if (typeof toggleSplitPane === "function") toggleSplitPane("subprocs");
  }

  /* The row's one line: what the tooltip used to hold, as a sentence. */
  function subprocRowText(subs) {
    const first = subs.find((s) => s.masked_fail) || subs[0];
    const d = subprocDescribe(first);
    const more = subs.length > 1 ? ` (+${subs.length - 1})` : "";
    const mode = d.masked ? `fail: ${first.masked_fail.reason || "reason unknown"}` : d.mode;
    const who = first.by === "user" ? ", called by you" : "";
    return `sub procedure ${first.procedure} (call ${first.id || "?"}${who})`
      + ` from task ${first.label || "?"} · mode: ${mode}${more}`;
  }

  function subprocRowPaint(btn, row) {
    if (!row || !globalThis.StatusRow) return;
    let subs = [];
    try { subs = JSON.parse(btn.dataset.subs || "[]"); } catch { subs = []; }
    const open = btn.getAttribute("aria-expanded") === "true";
    if (!open || !subs.length || btn.classList.contains("hidden")) {
      globalThis.StatusRow.hide(row);
      return;
    }
    globalThis.StatusRow.apply(row, {
      kind: "subproc",
      tone: subs.some((s) => s.masked_fail) ? "error"
        : subs.some((s) => s.fallback || s.masked_fail) ? "warn" : "neutral",
      text: subprocRowText(subs),
      title: subs.map((s) => subprocDescribe(s).title).join("\n\n"),
      dismiss: "none",
      actions: [{ label: "⤷ pane", title: "open the sub procedure pane", onClick: paneOpen }],
    });
  }

  function subprocBindToggle(btn, rowOf) {
    if (!btn || boundToggles.has(btn)) return;
    boundToggles.add(btn);
    btn.addEventListener("click", (ev) => {
      /* A tile's copy sits in `.canvas-tile-head`, whose forward path sets
         location.hash and takes the reader off the canvas (the same rule
         landing-wait.js keeps, th-e4f8bf m-9af756d3). The default action is
         left alone: the attribute below is the state. */
      if (ev && ev.stopPropagation) ev.stopPropagation();
      const row = rowOf();
      /* On a phone the bar is hidden and the row band with it: the menu
         entry for this control has no row to open, so it keeps the old job
         (the pane) instead of toggling something nobody can see. */
      if (!row || (typeof btn.offsetParent !== "undefined" && btn.offsetParent === null)) {
        paneOpen();
        return;
      }
      const open = btn.getAttribute("aria-expanded") === "true";
      btn.setAttribute("aria-expanded", open ? "false" : "true");
      subprocRowPaint(btn, row);
    });
  }

  function subprocHeaderPaint(btn, rowOf, subs) {
    if (!btn) return;
    subprocBindToggle(btn, rowOf);
    const sum = subs.length ? subprocSummary(subs) : null;
    const sig = sum ? JSON.stringify([sum.text, sum.fell, sum.title]) : "hidden";
    const changed = (btn.dataset.sig || "hidden") !== sig;
    btn.dataset.sig = sig;
    /* The row reads the data the bar no longer shows, so the bar keeps it.
       Only the fields the row and its tooltip use. */
    btn.dataset.subs = JSON.stringify(subs.map((s) => ({
      id: s.id || "", procedure: s.procedure || "", label: s.label || "",
      mode: s.mode || "inline", by: s.by || "engine",
      fallback: s.fallback || null, masked_fail: s.masked_fail || null,
      handle: s.handle || null, pool_wait: s.pool_wait || null, fork: s.fork || null,
    })));
    btn.classList.toggle("hidden", !sum);
    btn.classList.toggle("fallback", !!(sum && sum.fell));
    /* No label in the bar: one glyph, plus the ⚠ that said "something fell
       back" at a glance. The words are in the row and the title. */
    const glyph = sum ? (sum.fell ? "⤷⚠" : "⤷") : "";
    if (btn.textContent !== glyph) btn.textContent = glyph;
    btn.title = sum ? `${sum.title}\n\nclick: the row under the bar` : "";
    if (!sum) btn.setAttribute("aria-expanded", "false");
    if (changed || !sum) subprocRowPaint(btn, rowOf());
  }

  /* A tile's copy is inside `.canvas-tile-head` (canvas-page.js), which is
     where landing-wait.js hangs the landing row too. */
  function subprocTileRow(mount, btn) {
    let host = mount.root;
    while (host && !(host.classList && host.classList.contains("canvas-tile-head"))) {
      host = host.parentElement || null;
    }
    if (!host) host = mount.root;
    let row = host.querySelector(".tile-subproc-row");
    if (!row) {
      row = document.createElement("div");
      row.className = "status-line tile-subproc-row hidden";
      host.appendChild(row);
    }
    return row;
  }

  function subprocTileSession(...roots) {
    for (const start of roots) {
      let el = start;
      while (el) {
        if (el.dataset && el.dataset.session) return el.dataset.session;
        el = el.parentElement || null;
      }
    }
    return null;
  }

  function header() {
    const btn = typeof document !== "undefined" ? document.getElementById("term-subproc") : null;
    if (btn) {
      const name = typeof currentName !== "undefined" ? currentName : null;
      const row = subprocRailRow(name);
      subprocHeaderPaint(btn, () => document.getElementById("term-subproc-row"),
        (row && row.subprocs) || []);
    }
    /* The surface list above names the session screen only; a canvas tile
       mounts the bar's copy and carries `data-sh` names instead of ids
       (session-header.js). Its copy belongs to the tile's session, not to
       the selected one (canvas-page.js:addTile). */
    if (typeof SessionHeader !== "undefined" && SessionHeader
        && Array.isArray(SessionHeader.mounts)) {
      const cache = typeof cflow2RailCache === "object" && cflow2RailCache ? cflow2RailCache : {};
      for (const m of SessionHeader.mounts) {
        if (!m || m.primed || !m.find) continue;
        const b = m.find("term-subproc");
        if (!b) continue;
        const owner = subprocTileSession(m.root, b);
        const row = owner ? cache[owner] : null;
        subprocHeaderPaint(b, () => subprocTileRow(m, b), (row && row.subprocs) || []);
      }
    }
  }

  return { card, header };
})();

async function subprocRequest(path, method = "GET", body) {
  const response = await api(path, {
    method,
    ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(result.error || `HTTP ${response.status}`);
  return result;
}

const SUBPROC_FILTER_KEY = "claunch.subprocs.availableOnly";

function subprocFilterGet() {
  try { return localStorage.getItem(SUBPROC_FILTER_KEY) === "1"; } catch { return false; }
}

function subprocFilterSet(on) {
  try { localStorage.setItem(SUBPROC_FILTER_KEY, on ? "1" : "0"); } catch { /* private window */ }
}

/* A starting `with` object for a call: every parameter with its default,
   a required one empty for the person to fill. */
function subprocDefaults(params) {
  const out = {};
  for (const [k, d] of Object.entries(params || {})) {
    const spec = d || {};
    if (spec.type === "block") continue;
    out[k] = "default" in spec ? spec.default : (spec.required ? "" : null);
  }
  return out;
}

function makeSubprocPane({ root, session }) {
  const node = subprocNode;
  let seq = 0;
  let availableOnly = subprocFilterGet();
  let open = null;    // the procedure whose call form is unfolded
  let note = "";

  async function load() {
    const my = ++seq;
    const el = root();
    if (!el) return;
    const row = subprocRailRow(session);
    if (!row) {
      el.replaceChildren(node("p", "This session has no cflow v2 run. A sub procedure is " +
        "called from a task of a v2 run.", "wf-note"));
      return;
    }
    let procs, packs;
    try {
      const q = `cwd=${encodeURIComponent(row.cwd)}&scope=${encodeURIComponent(row.scope)}`;
      [procs, packs] = await Promise.all([
        subprocRequest(`/api/cflow2/procedures?${q}`),
        subprocRequest(`/api/cflow2/packs?cwd=${encodeURIComponent(row.cwd)}`),
      ]);
    } catch (err) {
      if (my !== seq) return;
      el.replaceChildren(node("p", `could not read the sub procedures: ${err.message}`, "wf-note"));
      return;
    }
    if (my !== seq || !root()) return;
    draw(row, procs, packs);
  }

  function draw(row, procs, packs) {
    const el = root();
    const shell = node("div", null, "subproc-pane");
    const head = node("div", null, "subproc-head");
    head.append(node("span", procs.task_label ? `task ${procs.task_label}` : "no active task",
      "subproc-task"));
    head.append(node("span", `roles: ${(procs.roles || []).join(", ") || "unknown"}`,
      "subproc-muted"));
    if (procs.fork_calls) head.append(node("span", "this task forks forkable callees", "subproc-muted"));
    const filter = node("label", null, "subproc-filter");
    const box = node("input");
    box.type = "checkbox";
    box.checked = availableOnly;
    box.addEventListener("change", () => {
      availableOnly = box.checked;
      subprocFilterSet(availableOnly);
      draw(row, procs, packs);
    });
    filter.append(box, document.createTextNode(" available only"));
    head.append(filter);
    const reload = node("button", "↻", "subproc-btn");
    reload.type = "button";
    reload.title = "read the list again";
    reload.addEventListener("click", () => { note = ""; load(); });
    head.append(reload);
    shell.append(head);
    if (procs.refusal) shell.append(node("p", `No call can start now: ${procs.refusal}`, "subproc-refusal"));
    if (note) shell.append(node("p", note, "subproc-note"));

    shell.append(callSection(procs.calls || []));

    const list = node("ul", null, "subproc-list");
    const all = procs.procedures || [];
    const shown = availableOnly ? all.filter((p) => p.available) : all;
    for (const p of shown) list.append(item(row, procs, p));
    if (!shown.length) {
      list.append(node("li", availableOnly && all.length
        ? `none of the ${all.length} sub procedures can run now (clear the filter to see why)`
        : "no sub procedure is declared or installed", "subproc-muted"));
    }
    shell.append(node("h4", `Sub procedures (${all.filter((p) => p.available).length}/${all.length} available)`),
      list);
    shell.append(packSection(row, packs));
    el.replaceChildren(shell);
  }

  /* The run's calls so far, open and finished (claunch-5h24e.2): which task
     called which procedure, how it ended, and the callee run's page. */
  function callSection(calls) {
    const sec = node("div", null, "subproc-calls");
    sec.append(node("h4", `Calls in this run (${calls.length})`));
    if (!calls.length) {
      sec.append(node("p", "no sub procedure has been called in this run yet", "subproc-muted"));
      return sec;
    }
    const list = node("ul", null, "subproc-list");
    for (const c of calls.slice().reverse()) {
      const li = node("li", null, "subproc-item subproc-call subproc-call-" + (c.status || "unknown"));
      const top = node("div", null, "subproc-row");
      top.append(node("span", c.procedure || "?", "subproc-name"));
      const state = (c.status || "") + (c.outcome ? ` → ${c.outcome}` : "");
      top.append(node("span", state, `subproc-tag subproc-tag-${c.status || "unknown"}`));
      top.append(node("span", c.mode || "inline", "subproc-tag"));
      if (c.by) top.append(node("span", `by ${c.by}`, "subproc-muted"));
      li.append(top);
      const meta = node("div", null, "subproc-desc");
      meta.append(document.createTextNode(`${c.id} · task ${c.label || c.node || "?"}`));
      if (c.started) meta.append(document.createTextNode(` · ${String(c.started).replace("T", " ").slice(0, 19)}`));
      if (c.scope && c.cwd) {
        meta.append(document.createTextNode(" · "));
        const a = node("a", c.scope, "mono");
        a.href = "#/wf/" + encodeURIComponent(`${c.scope}|${c.cwd}`);
        a.title = "open the callee run";
        meta.append(a);
      }
      if (c.fallback && c.fallback.cause) {
        meta.append(document.createTextNode(` · fork→inline: ${c.fallback.cause}`));
      }
      if (c.handle) meta.append(document.createTextNode(` · async ${c.handle}`));
      if (c.masked_fail) {
        meta.append(document.createTextNode(
          ` · ${c.masked_fail.outcome || "fail"} passed on as ok: ${c.masked_fail.reason || "reason unknown"}`));
      }
      li.append(meta);
      list.append(li);
    }
    sec.append(list);
    return sec;
  }

  function item(row, procs, p) {
    const li = node("li", null, "subproc-item" + (p.available ? "" : " disabled"));
    li.title = p.available ? (p.description || p.name) : p.why;
    const top = node("div", null, "subproc-row");
    top.append(node("span", p.name, "subproc-name"));
    const tags = [p.source === "calls" ? "declared" : "pack", p.mode];
    if (p.forkable) tags.push("forkable");
    if (p.pack_roles) tags.push(`${p.pack_roles.type} ${p.pack_roles.roles.join(",")}`);
    if (p.filter_roles) tags.push(`own filter ${p.filter_roles.type}`);
    for (const t of tags) top.append(node("span", t, `subproc-tag subproc-tag-${String(t).split(" ")[0]}`));
    const run = node("button", open === p.name ? "cancel" : "call…", "subproc-btn");
    run.type = "button";
    run.disabled = !p.available;
    run.title = p.available ? `call ${p.name} on task ${procs.task_label}` : p.why;
    run.addEventListener("click", () => {
      open = open === p.name ? null : p.name;
      draw(row, procs, lastPacks);
    });
    top.append(run);
    li.append(top);
    if (p.description) li.append(node("div", p.description, "subproc-desc"));
    if (!p.available) li.append(node("div", `why not: ${p.why}`, "subproc-why"));
    if (open === p.name && p.available) li.append(callForm(row, procs, p));
    return li;
  }

  function callForm(row, procs, p) {
    const form = node("div", null, "subproc-form");
    const params = node("textarea", null, "subproc-params");
    params.rows = Math.min(10, 2 + Object.keys(p.params || {}).length);
    params.value = JSON.stringify(subprocDefaults(p.params), null, 2);
    params.title = Object.entries(p.params || {}).map(([k, d]) =>
      `${k}: ${(d || {}).type || "any"}${(d || {}).required ? " (required)" : ""}` +
      `${(d || {}).description ? " -- " + d.description : ""}`).join("\n") || "no parameters";
    const mode = node("select", null, "subproc-mode");
    for (const [v, label] of [["auto", p.mode === "fork" ? "auto (fork)" : "auto (inline)"],
      ["inline", "inline"]]) {
      const o = node("option", label);
      o.value = v;
      mode.append(o);
    }
    mode.value = "auto";
    const go = node("button", "call", "subproc-btn approve");
    go.type = "button";
    const err = node("span", "", "subproc-error");
    go.addEventListener("click", async () => {
      let w;
      try {
        w = JSON.parse(params.value || "{}");
        if (w === null || typeof w !== "object" || Array.isArray(w)) throw Error("an object");
      } catch (e) {
        err.textContent = `parameters must be a JSON object (${e.message})`;
        return;
      }
      for (const k of Object.keys(w)) if (w[k] === null) delete w[k];
      go.disabled = true;
      try {
        const out = await subprocRequest("/api/cflow2/call", "POST", {
          cwd: row.cwd, scope: row.scope, procedure: p.name, node: procs.task, with: w,
          mode: mode.value,
        });
        const c = out.called || {};
        note = `called ${p.name} as ${c.call} (${c.mode}); the session was told.`;
        open = null;
        if (typeof refreshCflow2Rail === "function") refreshCflow2Rail();
        load();
      } catch (e) {
        err.textContent = e.message;
        go.disabled = false;
      }
    });
    form.append(node("label", "parameters (JSON)", "subproc-muted"), params, mode, go, err);
    return form;
  }

  let lastPacks = null;
  function packSection(row, packs) {
    lastPacks = packs;
    const sec = node("section", null, "subproc-packs");
    sec.append(node("h4", "Procedure packs"));
    const list = node("ul", null, "subproc-list");
    for (const pk of packs.packs || []) list.append(packItem(row, pk));
    if (!(packs.packs || []).length) list.append(node("li", "no pack in the catalog or this workspace", "subproc-muted"));
    sec.append(list);
    return sec;
  }

  async function packOp(path, body) {
    try {
      await subprocRequest(path, "POST", body);
      note = "";
    } catch (e) {
      note = e.message;
    }
    load();
  }

  function packItem(row, pk) {
    const li = node("li", null, "subproc-item");
    const top = node("div", null, "subproc-row");
    top.append(node("span", pk.id, "subproc-name"));
    top.append(node("span", pk.installed ? `installed (${pk.layer})` : "catalog", "subproc-tag"));
    if (pk.error) top.append(node("span", pk.error, "subproc-why"));
    if (!pk.installed) {
      const b = node("button", "install", "subproc-btn");
      b.type = "button";
      b.title = "copy this pack into the workspace's .claunch/workflows/v2/packs";
      b.addEventListener("click", () => packOp("/api/cflow2/packs/install", { cwd: row.cwd, pack: pk.id }));
      top.append(b);
    } else if (pk.layer === "project") {
      const b = node("button", "remove", "subproc-btn");
      b.type = "button";
      b.title = "remove this pack from the workspace (the catalog copy stays)";
      b.addEventListener("click", () => {
        if (confirm(`Remove pack ${pk.id} from ${row.cwd}?`)) {
          packOp("/api/cflow2/packs/remove", { cwd: row.cwd, pack: pk.id });
        }
      });
      top.append(b);
    }
    li.append(top);
    if (pk.title || pk.description) li.append(node("div", [pk.title, pk.description].filter(Boolean).join(" — "), "subproc-desc"));
    li.append(node("div", `procedures: ${(pk.procedures || []).join(", ") || "none"}`, "subproc-muted"));
    li.append(rolesEditor(row, pk));
    return li;
  }

  function rolesEditor(row, pk) {
    const wrap = node("div", null, "subproc-roles");
    const kind = node("select");
    for (const [v, label] of [["", "every role"], ["whitelist", "only these roles"],
      ["blacklist", "every role but these"]]) {
      const o = node("option", label);
      o.value = v;
      kind.append(o);
    }
    kind.value = (pk.roles && pk.roles.type) || "";
    const roles = node("input");
    roles.type = "text";
    roles.placeholder = "roles, comma separated (e.g. unreal)";
    roles.value = ((pk.roles && pk.roles.roles) || []).join(", ");
    const save = node("button", "save roles", "subproc-btn");
    save.type = "button";
    const editable = pk.installed && pk.layer === "project";
    kind.disabled = roles.disabled = save.disabled = !editable;
    save.title = editable ? "write the role filter into this workspace's copy of the pack"
      : pk.installed ? `this pack is installed in the ${pk.layer} layer; install it into the workspace to edit its filter here`
        : "install the pack into the workspace first";
    wrap.title = save.title;
    save.addEventListener("click", () => {
      const names = roles.value.split(",").map((r) => r.trim()).filter(Boolean);
      const spec = kind.value ? { type: kind.value, roles: names } : null;
      if (spec && !names.length) { note = "name at least one role, or choose every role"; load(); return; }
      packOp("/api/cflow2/packs/roles", { cwd: row.cwd, pack: pk.id, roles: spec });
    });
    wrap.append(node("span", "role filter:", "subproc-muted"), kind, roles, save);
    return wrap;
  }

  return { open: load, stop: () => { ++seq; } };
}

/* One instance per call (claunch-canvas-implement-lntx1.5): the page's
   own panes use the default instance below, and a canvas panel window
   asks `SubprocPane.create()` for one of its own, so two windows of this
   kind never share a view, a poll or a selection. */
function SubprocPaneModule(deps) {
  let view = null, el = null, host = null, name = "";
  function mount(target, session) {
    if (view && host === target && name === session && target.contains(el)) return;
    unmount();
    el = document.createElement("div");
    el.className = "subproc-host";
    target.replaceChildren(el);
    name = session;
    host = target;
    view = makeSubprocPane({ root: () => el, session });
    view.open();
  }
  function unmount() {
    if (view) view.stop();
    view = null;
    if (el) el.remove();
    el = host = null;
    name = "";
  }
  return { mount, unmount };
}
globalThis.SubprocPane = SubprocPaneModule();
globalThis.SubprocPane.create = (deps) => SubprocPaneModule(deps);
