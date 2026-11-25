/* The attention path panel (claunch-5cijd.19): the context page's picture
   (static/ctxsum/path.js) in one window of the dashboard that stays open
   while the person moves between pages.

   Decisions (claunch-5cijd.19 DECISIONS, 2026-11-19):
   - d19-page: the panel replaces the page. #/context opens it (app.js
     openContextPage) and the address goes back to where it was; the wide
     view is the panel maximized.
   - d19-host: one panel of its own, drawn in the dashboard's document (no
     iframe), outside float-pool: it is not one of a session's windows and
     takes no part in their z-order or their count.
   - d19-source: the daemon says when the ledger changed on the control
     socket ({"type":"ledger","seq","parts"}, daemon/ledger_push.py); app.js
     hands the frame to ledger() and the panel re-reads those parts only.
     While that socket is down, or up to a daemon whose init frame does not
     say "ledger": true (one started before this change), the panel reads
     everything every pollMs; on the socket's return it reads once, for what
     it missed.
   - d21-dest (claunch-5cijd.21, 2026-11-24): on the canvas a session's
     link opens its floating tile (openDest). claunch-5cijd.29 (th-8ee12f
     m-1f950feb): elsewhere a plain click moves this window to the link;
     Ctrl/Cmd+click and a middle click open it in a new tab.
   - d19-motion: the panel appears in about 200 ms; path.js marks and moves
     what changed. prefers-reduced-motion turns both off (style.css,
     ctxsum/path.css).
   - claunch-5cijd.30 (th-8ee12f m-864e75aa): minimized, the panel is not
     drawn and one floating expand button (#attn-panel-fab) stands in its
     place, bottom-right by default (above the operator's dock), dragged to
     move. The panel's DOM, the
     path.js controller, its scroll and its range stay (the panel is only
     made invisible, visibility: hidden, so nothing is re-laid out); the
     reads a ledger frame or a poll asks for while minimized are kept and
     made once on expand. A reload keeps the minimized state.
     The button carries the open waits' count as a badge (the list's
     「열린 기다림 N」, none at 0; SCOPE CHANGE, th-8ee12f m-00e1b6ea): the
     list's every draw sends it, and while minimized the light waits answer
     alone (shape=waits) is read every pollMs to keep it current.

   Where it is, how big, whether open, minimized or maximized: localStorage
   STORE, read in try/catch; the panel works without it. */
(function () {
  "use strict";
  const STORE = "claunch.attnpanel";
  const MIN_W = 420, MIN_H = 220, MARGIN = 8;
  const conf = { pollMs: 15000 };
  const BASE = location.pathname.replace(/[^/]*$/, "");

  const defaults = () => {
    const w = Math.min(980, Math.max(MIN_W, window.innerWidth - 80));
    const h = Math.min(620, Math.max(MIN_H, window.innerHeight - 120));
    return { open: false, x: Math.max(MARGIN, window.innerWidth - w - 24), y: Math.max(MARGIN, window.innerHeight - h - 24), w, h, min: false, max: false,
      fx: null, fy: null };
  };
  const state = (() => {
    const d = defaults();
    try {
      const s = JSON.parse(localStorage.getItem(STORE) || "null");
      if (s && typeof s === "object") {
        for (const k of ["x", "y", "w", "h", "fx", "fy"]) if (Number.isFinite(s[k])) d[k] = s[k];
        for (const k of ["open", "min", "max"]) d[k] = !!s[k];
      }
    } catch { /* storage off */ }
    return d;
  })();
  function save() {
    try { localStorage.setItem(STORE, JSON.stringify(state)); } catch { /* storage off */ }
  }

  let el = null, body = null, fab = null, ctl = null, pollTimer = null, linkUp = null, pushOk = false, lastSeq = null;
  /* minimized, the waits' count alone is read every pollMs (claunch-5cijd.30 SCOPE CHANGE) */
  let waitsTimer = null;
  /* the reads asked for while minimized: null (none), "all", or a Set of parts */
  let pending = null;
  const stats = { ledger: 0, polls: 0, reconnects: 0, refreshes: [], deferred: 0, waits: 0 };

  function build() {
    if (el) return;
    el = document.createElement("section");
    el.id = "attn-panel";
    el.className = "attn-panel";
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-label", "주의 경로");
    el.hidden = true;
    el.innerHTML = `<header class="attn-panel-head">
  <span class="attn-panel-title">주의 경로</span>
  <span class="attn-panel-live" data-live="unknown" title="갱신 방식"></span>
  <button type="button" data-act="min" title="최소화" aria-label="최소화">–</button>
  <button type="button" data-act="max" title="최대화" aria-label="최대화">□</button>
  <button type="button" data-act="close" title="닫기" aria-label="닫기">×</button>
</header>
<div class="attn-panel-body"></div>
<div class="attn-panel-grip" aria-hidden="true"></div>`;
    body = el.querySelector(".attn-panel-body");
    document.body.appendChild(el);
    el.querySelector(".attn-panel-head").addEventListener("click", (e) => {
      const b = e.target.closest("button[data-act]");
      if (!b) return;
      if (b.dataset.act === "close") close();
      else if (b.dataset.act === "min") setMin(!state.min);
      else if (b.dataset.act === "max") setMax(!state.max);
    });
    el.querySelector(".attn-panel-head").addEventListener("dblclick", (e) => {
      if (!e.target.closest("button")) setMax(!state.max);
    });
    drag(el.querySelector(".attn-panel-head"), "move");
    drag(el.querySelector(".attn-panel-grip"), "size");
    fab = document.createElement("button");
    fab.type = "button";
    fab.id = "attn-panel-fab";
    fab.className = "attn-panel-fab";
    fab.hidden = true;
    fab.title = "주의 경로 펼치기 (끌어서 옮김)";
    fab.setAttribute("aria-label", "주의 경로 펼치기");
    fab.innerHTML = `<span class="attn-panel-fab-icon" aria-hidden="true">⤢</span><span class="attn-panel-fab-label">주의 경로</span><span class="attn-panel-fab-badge" hidden></span>`;
    document.body.appendChild(fab);
    // the count the list shows is the button's badge (claunch-5cijd.30 SCOPE CHANGE)
    body.addEventListener("ap-waits", (e) => badge(e.detail && e.detail.count));
    fabDrag();
    window.addEventListener("resize", () => { if (state.open) place(); });
    el.addEventListener("animationend", () => el.classList.remove("attn-panel-appear"));
  }

  /* the box inside the window: a panel moved or sized past an edge, or a
     window made smaller, keeps its head on screen */
  function clamp() {
    const vw = window.innerWidth, vh = window.innerHeight;
    state.w = Math.max(MIN_W, Math.min(state.w, vw - 2 * MARGIN));
    state.h = Math.max(MIN_H, Math.min(state.h, vh - 2 * MARGIN));
    state.x = Math.max(MARGIN, Math.min(state.x, vw - state.w - MARGIN));
    state.y = Math.max(MARGIN, Math.min(state.y, vh - 40));
  }
  /* the expand button's place until it is dragged: bottom-right, above the
     operator's dock (operator_fab.css .fab-dock, right/bottom 16 px) when
     the page shows one, so the two do not cover each other */
  function fabHome(fw, fh) {
    const vw = window.innerWidth, vh = window.innerHeight;
    const dock = document.querySelector(".fab-dock");
    const dr = dock && dock.getClientRects().length ? dock.getBoundingClientRect() : null;
    if (dr && dr.width) return { x: dr.right - fw, y: dr.top - fh - 8 };
    return { x: vw - fw - 24, y: vh - fh - 24 };
  }
  /* the badge: the open waits' count, the same as the list's 「열린 기다림 N」;
     none at 0 */
  function badge(n) {
    if (!fab) return;
    const b = fab.querySelector(".attn-panel-fab-badge");
    const k = Number.isFinite(n) ? n : null;
    if (k == null) return;
    b.hidden = k <= 0;
    b.textContent = String(k);
    fab.setAttribute("aria-label", k > 0 ? `주의 경로 펼치기 (열린 기다림 ${k}건)` : "주의 경로 펼치기");
  }
  function waitsPoll() {
    const on = !!(state.open && state.min && ctl);
    if (on && !waitsTimer) {
      waitsTimer = setInterval(() => {
        if (document.hidden || !ctl || !state.min) return;
        stats.waits += 1;
        ctl.waitsCount().then(badge).catch(() => {});
      }, conf.pollMs);
    } else if (!on && waitsTimer) { clearInterval(waitsTimer); waitsTimer = null; }
  }
  function placeFab() {
    if (!fab) return;
    waitsPoll();
    fab.hidden = !(state.open && state.min);
    if (fab.hidden) return;
    const vw = window.innerWidth, vh = window.innerHeight;
    const fr = fab.getBoundingClientRect(), fw = fr.width || 120, fh = fr.height || 32;
    if (!Number.isFinite(state.fx) || !Number.isFinite(state.fy)) { const h = fabHome(fw, fh); state.fx = h.x; state.fy = h.y; }
    state.fx = Math.max(MARGIN, Math.min(state.fx, vw - fw - MARGIN));
    state.fy = Math.max(MARGIN, Math.min(state.fy, vh - fh - MARGIN));
    fab.style.left = `${state.fx}px`;
    fab.style.top = `${state.fy}px`;
  }
  /* a drag of the button moves it; a press that does not move expands */
  function fabDrag() {
    let moved = false;
    fab.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      const x0 = e.clientX, y0 = e.clientY, f0 = { x: state.fx, y: state.fy };
      moved = false;
      const move = (ev) => {
        if (!moved && Math.abs(ev.clientX - x0) + Math.abs(ev.clientY - y0) < 4) return;
        moved = true;
        fab.classList.add("attn-panel-fab-dragging");
        state.fx = f0.x + ev.clientX - x0; state.fy = f0.y + ev.clientY - y0;
        placeFab();
      };
      const up = () => {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        fab.classList.remove("attn-panel-fab-dragging");
        if (moved) save();
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
    fab.addEventListener("click", (e) => {
      if (moved) { moved = false; e.preventDefault(); return; }
      setMin(false);
    });
  }
  function place() {
    if (!el) return;
    clamp();
    el.classList.toggle("attn-panel-min", state.min);
    el.classList.toggle("attn-panel-max", state.max && !state.min);
    if (state.max && !state.min) {
      el.style.left = el.style.top = el.style.width = el.style.height = "";
    } else {
      el.style.left = `${state.x}px`;
      el.style.top = `${state.y}px`;
      el.style.width = `${state.w}px`;
      el.style.height = `${state.h}px`;
    }
    el.setAttribute("aria-hidden", String(state.min));
    el.querySelector('[data-act="max"]').setAttribute("aria-pressed", String(state.max));
    el.querySelector('[data-act="min"]').setAttribute("aria-pressed", String(state.min));
    placeFab();
    fit();
  }
  let fitTimer = 0;
  function fit() {
    if (!body || state.min) return;
    clearTimeout(fitTimer);
    fitTimer = setTimeout(() => { if (ctl) ctl.redraw(); }, 120);
  }

  function drag(handle, mode) {
    handle.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || e.target.closest("button") || (state.max && mode === "move")) return;
      e.preventDefault();
      const x0 = e.clientX, y0 = e.clientY, s0 = { ...state };
      el.classList.add("attn-panel-dragging");
      const move = (ev) => {
        if (mode === "move") { state.x = s0.x + ev.clientX - x0; state.y = s0.y + ev.clientY - y0; }
        else { state.w = s0.w + ev.clientX - x0; state.h = s0.h + ev.clientY - y0; }
        place();
      };
      const up = () => {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        el.classList.remove("attn-panel-dragging");
        save();
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
  }

  /* A session's record off the dashboard's session poll (app.js
     sessionsCache: status, parent, issue, task, briefing digest), read when
     a tooltip opens (claunch-5cijd.20 d20-brief): nothing is fetched, and a
     session the poll has not listed reads as none. */
  function sessionInfo(name) {
    // eslint-disable-next-line no-undef
    const list = typeof sessionsCache === "undefined" ? [] : sessionsCache || [];
    return list.find((s) => s && s.name === name) || null;
  }
  /* A link's destination (claunch-5cijd.21 d21-dest): on the canvas a
     session -- and the pane it names -- comes up as a floating tile there
     (app.js openSession / openSessionPane, which take the canvas path);
     true means it was opened here. Anywhere else, and for a destination
     that is not a session (an issue, a run page), false: path.js leaves
     the click to the link, which moves this window (claunch-5cijd.29). */
  function openDest(d) {
    const canvas = globalThis.CanvasPage;
    if (!canvas || typeof canvas.covers !== "function" || !canvas.covers()) return false;
    if (!d || !d.session || d.wf || d.issue) return false;
    /* eslint-disable no-undef */
    if (d.pane && typeof openSessionPane === "function") openSessionPane(d.session, d.pane, d.qid || d.tid || "");
    else if (typeof openSession === "function") openSession(d.session, {});
    else return false;
    /* eslint-enable no-undef */
    return true;
  }
  /* keepMin: the page's own load of a panel left minimized; any other open
     (#/context, the menu) shows the panel */
  function open(o) {
    build();
    const was = state.open && !el.hidden;
    state.open = true;
    if (state.min && !(o && o.keepMin)) { state.min = false; flush(); }
    el.hidden = false;
    place();
    if (!was) {
      el.classList.remove("attn-panel-appear");
      void el.offsetWidth;
      el.classList.add("attn-panel-appear");
    }
    if (!ctl && globalThis.AttnPath) {
      ctl = globalThis.AttnPath.mount(body, { scroller: body, popHost: body, dash: BASE,
        treeHref: `${BASE}static/ctxsum/tree.html`, sessionInfo, open: openDest });
    }
    startPoll();
    waitsPoll();
    save();
    return ctl;
  }
  function close() {
    state.open = false;
    if (el) el.hidden = true;
    if (fab) fab.hidden = true;
    pending = null;
    if (ctl) { ctl.destroy(); ctl = null; }
    if (body) body.innerHTML = "";
    stopPoll();
    waitsPoll();
    save();
  }
  function toggle() { if (state.open && el && !el.hidden) close(); else open(); }
  function setMin(v) {
    const was = state.min;
    state.min = !!v;
    if (state.min && el && el.contains(document.activeElement)) document.activeElement.blur();
    place();
    save();
    if (was && !state.min) { if (fab && document.activeElement === fab) el.querySelector('[data-act="min"]').focus(); flush(); }
  }
  function setMax(v) { const was = state.min; state.max = !!v; state.min = false; place(); save(); if (was) flush(); }
  /* the reads kept while minimized, made once */
  function flush() {
    if (!pending) return null;
    const parts = pending === "all" ? undefined : [...pending];
    pending = null;
    return read(parts, "expand");
  }

  function read(parts, why) {
    if (!ctl) return null;
    if (state.min) {
      stats.deferred += 1;
      pending = pending === "all" || !parts ? "all" : new Set([...(pending || []), ...parts]);
      return null;
    }
    stats.refreshes.push({ why, parts: parts || null, at: Date.now() });
    if (stats.refreshes.length > 50) stats.refreshes.shift();
    return ctl.refresh(parts);
  }
  /* the control socket's "ledger" frame */
  function ledger(msg) {
    if (!msg || typeof msg !== "object") return;
    if (msg.seq != null && msg.seq === lastSeq) return;
    lastSeq = msg.seq != null ? msg.seq : lastSeq;
    stats.ledger += 1;
    const parts = Array.isArray(msg.parts) && msg.parts.length ? msg.parts.map(String) : undefined;
    read(parts, "ledger");
  }
  /* The control socket went up (true) or down (false). push: its init
     frame said the daemon sends "ledger" frames; a socket that has just
     opened has not said yet. */
  const pushing = () => !!linkUp && pushOk;
  function live() {
    if (el) el.querySelector(".attn-panel-live").dataset.live = pushing() ? "push" : "poll";
  }
  function link(up, push) {
    const was = linkUp;
    linkUp = !!up;
    pushOk = linkUp && push === true;
    live();
    if (linkUp && was === false) { stats.reconnects += 1; read(undefined, "reconnect"); }
  }
  function startPoll() {
    if (pollTimer) return;
    live();
    pollTimer = setInterval(() => {
      if (pushing() || document.hidden) return;
      stats.polls += 1;
      read(undefined, "poll");
    }, conf.pollMs);
  }
  function stopPoll() { clearInterval(pollTimer); pollTimer = null; }
  function configure(o) {
    if (o && Number(o.pollMs) > 0) {
      conf.pollMs = Number(o.pollMs);
      if (pollTimer) { stopPoll(); if (state.open) startPoll(); }
      if (waitsTimer) { clearInterval(waitsTimer); waitsTimer = null; waitsPoll(); }
    }
  }

  globalThis.AttnPanel = { open, close, toggle, setMin, setMax, ledger, link, configure, state, stats, conf, openDest,
    controller: () => ctl, element: () => el, fab: () => fab, pending: () => (pending === "all" ? "all" : pending ? [...pending] : null), STORE };
  // the panel left open comes back with the page, minimized if it was
  if (state.open) open({ keepMin: true });
})();
