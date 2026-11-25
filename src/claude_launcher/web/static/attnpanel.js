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
    return { open: false, x: Math.max(MARGIN, window.innerWidth - w - 24), y: Math.max(MARGIN, window.innerHeight - h - 24), w, h, min: false, max: false };
  };
  const state = (() => {
    const d = defaults();
    try {
      const s = JSON.parse(localStorage.getItem(STORE) || "null");
      if (s && typeof s === "object") {
        for (const k of ["x", "y", "w", "h"]) if (Number.isFinite(s[k])) d[k] = s[k];
        for (const k of ["open", "min", "max"]) d[k] = !!s[k];
      }
    } catch { /* storage off */ }
    return d;
  })();
  function save() {
    try { localStorage.setItem(STORE, JSON.stringify(state)); } catch { /* storage off */ }
  }

  let el = null, body = null, ctl = null, pollTimer = null, linkUp = null, pushOk = false, lastSeq = null;
  const stats = { ledger: 0, polls: 0, reconnects: 0, refreshes: [] };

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
      el.style.height = state.min ? "" : `${state.h}px`;
    }
    body.hidden = state.min;
    el.querySelector('[data-act="max"]').setAttribute("aria-pressed", String(state.max));
    el.querySelector('[data-act="min"]').setAttribute("aria-pressed", String(state.min));
    fit();
  }
  let fitTimer = 0;
  function fit() {
    if (!body || state.min) return;
    body.style.setProperty("--ap-view-h", `${body.clientHeight}px`);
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
  function open() {
    build();
    const was = state.open && !el.hidden;
    state.open = true;
    if (state.min) state.min = false;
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
    save();
    return ctl;
  }
  function close() {
    state.open = false;
    if (el) el.hidden = true;
    if (ctl) { ctl.destroy(); ctl = null; }
    if (body) body.innerHTML = "";
    stopPoll();
    save();
  }
  function toggle() { if (state.open && el && !el.hidden) close(); else open(); }
  function setMin(v) { state.min = !!v; place(); save(); }
  function setMax(v) { state.max = !!v; state.min = false; place(); save(); }

  function read(parts, why) {
    if (!ctl) return null;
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
    if (o && Number(o.pollMs) > 0) { conf.pollMs = Number(o.pollMs); if (pollTimer) { stopPoll(); if (state.open) startPoll(); } }
  }

  globalThis.AttnPanel = { open, close, toggle, setMin, setMax, ledger, link, configure, state, stats, conf, openDest,
    controller: () => ctl, element: () => el, STORE };
  // the panel left open comes back with the page
  if (state.open) open();
})();
