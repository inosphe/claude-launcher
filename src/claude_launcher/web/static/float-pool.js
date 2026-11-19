/* The floating canvas's pool (claunch-arhf5, claunch-arhf5.3) — the part of
   the windows' machinery that knows nothing about panes.

   A window is a member: a key, a node, and the hooks that stop and start what
   keeps it drawing. The pool owns the four things every surface that lays
   windows out needs, so that a second surface (the multi-session canvas,
   claunch-canvas-view-mode-e6w1s) can share them instead of copying app.js's:

   registry  which keys are up, and the node each one is drawn into
   z-order   the band a window's rank lives in, and the press that raises one
   pool      which windows are live, which gave up their slot, and the LRU
             order that decides who gives it up next
   box       the clamping every window's box goes through, so a remembered box
             can never be painted outside the canvas it belongs to

   The page keeps what is its own: measuring the canvas and the windows'
   defaults (winBox), painting the box and the pause badge, moving the DOM
   between docked and floating, and the stream or poll behind a window — those
   arrive as member hooks (`suspend` / `resume` / `paint`), so this file never
   reaches for a pane, a session or a socket.

   Only one surface is active at a time: a surface that is not active keeps its
   windows' DOM and last frames but counts none of them as open, so its poll,
   its budget and its LRU stop moving while another surface is on screen. */
globalThis.FloatPool = (() => {
  "use strict";

  const EDGE = 12;          // a window never touches #main's edge
  const STEP = 28;          // each further window opens offset from the last
  const MIN_W = 260;
  const MIN_H = 160;
  // The band the windows' ranks live in. It ends below the notice strip's
  // (style.css: #notices 30, #notice-head 31): a run's question is the last
  // thing a reader should lose behind a window (claunch-lseul.2).
  const Z_MIN = 10;
  const Z_MAX = 26;
  const BUDGET_DEFAULT = 5;
  const BUDGET_MIN = 1;
  // A budget is a window count, not a channel one, but a page cannot carry
  // more live terminal streams than one socket allows: above this the
  // seventeenth attach falls back to a socket of its own (claunch-gh4f).
  const BUDGET_MAX = 16;
  const SUSPENDED_CLASS = "win-suspended";
  const PAUSE_TEXT = "paused — press to resume";

  function clamp(v, lo, hi) { return Math.min(hi, Math.max(lo, Math.round(v))); }

  function clampBudget(n) {
    const v = Number(n);
    if (!Number.isFinite(v)) return BUDGET_DEFAULT;
    return Math.min(BUDGET_MAX, Math.max(BUDGET_MIN, Math.round(v)));
  }

  /* One pool per surface (contract 2.1). The registry, the rank band, the LRU
     order and the `active` flag are what a surface owns, so a second surface
     built here starts with none of them: a canvas tile never takes a session
     window's slot, and a surface being on screen never depends on the other's
     flag. Everything below `makePool` is the shared code both run. */
  function makePool() {
    const members = new Map();   // key -> member {key, node, suspend, resume, paint, session}
    const order = [];            // keys, most recently used first; open keys only
    const suspended = new Set();
    let z = Z_MIN;               // last rank handed out; higher is nearer the reader
    let active = true;           // is the surface that owns these windows on screen
    let syncing = false;         // apply() is running; resume()'s sync is a no-op
    // The last budget a caller named. A press resumes one window and must take
    // its slot under the same number the surface last drew with — reading the
    // default instead would raise a budget the reader had lowered.
    let budget = BUDGET_DEFAULT;
    let hooks = {rankOf: null};  // rankOf(node) -> the z the node paints at now

  /* What the pool cannot know: how to read a node's current rank (only the
     browser can say where it actually paints). Everything else is given. */
  function configure(opts) {
    hooks = Object.assign({}, hooks, opts || {});
    return hooks;
  }

  function register(key, opts) {
    if (!key) return null;
    const member = Object.assign({key}, opts || {});
    members.set(key, member);
    return member;
  }

  function unregister(key) {
    const had = members.delete(key);
    forget(key);
    const at = order.indexOf(key);
    if (at >= 0) order.splice(at, 1);
    return had;
  }

  /* Drop a window's suspension marks without resuming it: the window is not
     coming back on the canvas (it closed), so nothing may start drawing. */
  function forget(key) {
    suspended.delete(key);
    const at = order.indexOf(key);
    if (at >= 0) order.splice(at, 1);
  }

  function rename(from, to) {
    if (!from || !to || from === to) return false;
    const member = members.get(from);
    if (!member) return false;
    members.delete(from);
    member.key = to;
    members.set(to, member);
    const at = order.indexOf(from);
    if (at >= 0) order[at] = to;
    if (suspended.delete(from)) suspended.add(to);
    return true;
  }

  function member(key) { return members.get(key) || null; }
  function node(key) { const m = members.get(key); return m && m.node ? m.node : null; }
  function entries() {
    const out = [];
    for (const [key, m] of members) if (m && m.node) out.push([key, m.node]);
    return out;
  }
  function nodes() { return entries().map(([, n]) => n); }
  function keys() { return [...members.keys()]; }

  function hidden(n) {
    return !!(n && n.classList && n.classList.contains("hidden"));
  }

  /* The windows the budget counts: registered, and not hidden. */
  function openKeys() {
    const out = [];
    for (const [key, m] of members) {
      if (!m || !m.node || hidden(m.node)) continue;
      if (out.indexOf(key) < 0) out.push(key);
    }
    return out;
  }

  function setActive(on) { active = !!on; return active; }
  function isActive() { return active; }

  /* A press or a focus raises the window above the others, and is also the one
     thing that brings a suspended window back: the budget is spent by the
     reader's attention (claunch-arhf5.3). */
  function raise(key, target) {
    const n = target || node(key);
    if (!n || !n.style) return null;
    if (key) {
      touch(key);
      if (suspended.has(key)) resume(key);
    }
    if (z >= Z_MAX) renumber();
    z += 1;
    n.style.zIndex = String(z);
    return z;
  }

  /* Back onto the band in the order the reader last left them: the rank each
     one paints at now decides where it lands, so a window that was in front
     stays in front — only the numbers change, never the order. */
  function renumber() {
    const rank = typeof hooks.rankOf === "function" ? hooks.rankOf : () => 0;
    const list = nodes().slice().sort((a, b) => rank(a) - rank(b));
    list.forEach((n, i) => { if (n.style) n.style.zIndex = String(Z_MIN + i); });
    z = Z_MIN + list.length;
    return z;
  }

  /* Most recently used first. */
  function touch(key) {
    if (!key) return;
    const at = order.indexOf(key);
    if (at > 0) order.splice(at, 1);
    if (at !== 0) order.unshift(key);
  }

  function orderCopy() { return order.slice(); }
  function isSuspended(key) { return suspended.has(key); }
  function suspendedKeys() { return [...suspended]; }

  /* Stop what keeps the window drawing. The window itself stays where it is
     with its last frame; the member's own hook stops the stream or the poll,
     and its paint hook puts the badge up. */
  function suspend(key) {
    const m = members.get(key);
    const n = m && m.node;
    if (!n || suspended.has(key)) return false;
    suspended.add(key);
    if (n.classList) n.classList.add(SUSPENDED_CLASS);
    if (n.setAttribute) n.setAttribute("aria-busy", "false");
    if (typeof m.paint === "function") m.paint(true);
    if (typeof m.suspend === "function") m.suspend();
    return true;
  }

  function resume(key) {
    const m = members.get(key);
    const n = m && m.node;
    if (!n || !suspended.has(key)) return false;
    suspended.delete(key);
    if (n.classList) n.classList.remove(SUSPENDED_CLASS);
    if (n.removeAttribute) n.removeAttribute("aria-busy");
    if (typeof m.paint === "function") m.paint(false);
    touch(key);
    if (typeof m.resume === "function") m.resume();
    // The window draws again, so the budget has one more claimant: someone
    // else gives up the slot (the one touched longest ago). No budget is named
    // here — the pool re-applies the number it last drew with, so a press never
    // widens a budget the reader lowered (claunch-gptzz.1).
    sync();
    return true;
  }

  /* Put the whole canvas in line with the budget: prune the order, then
     suspend what must give up its slot and leave the rest alone. A window the
     reader suspended by ignoring it is never resumed here — a press is the
     only thing that brings one back.

     No session state enters this. A held, paused or delayed session's windows
     are counted like any other window's (claunch-gptzz.1): excluding them let
     the state take every window of a session down, and a press could not keep
     one up — the next poll closed it again. */
  function apply(opts) {
    const open = openKeys();
    const live = new Set(open);
    for (const key of [...suspended]) if (!live.has(key)) suspended.delete(key);
    for (let i = order.length - 1; i >= 0; i--) if (!live.has(order[i])) order.splice(i, 1);
    for (const key of open) if (order.indexOf(key) < 0) order.push(key);

    if (!active) return {open: 0, live: 0, budget: 0};
    // A caller that names no budget (a press resuming one window) keeps the
    // number the surface last drew with. Falling back to the default here
    // would raise a budget the reader had lowered.
    budget = clampBudget(opts.budget != null ? opts.budget : budget);
    // An open window with no slot that is not yet suspended is either one that
    // just opened or one whose surface just came back: it draws while there is
    // room and gives up when there is not. What gives up its slot is the
    // window the reader touched longest ago — never the one they just pressed,
    // which is at the front of the order.
    let drawing = open.filter((k) => !suspended.has(k)).length;
    for (const key of [...order].reverse()) {
      if (drawing <= budget) break;
      if (suspended.has(key)) continue;
      if (suspend(key)) drawing -= 1;
    }
    return {open: open.length, live: drawing, budget};
  }

  function sync(opts) {
    if (syncing) return null;
    syncing = true;
    try { return apply(opts || {}); } finally { syncing = false; }
  }

  /* The clamping every window's box goes through. `saved` is the box the
     reader left behind (or {} for a window that opens for the first time) and
     `def_` the box it should open in; `main` and `top` are the canvas the box
     has to fit in and the edge no window may stand above. The offsets are
     measured from the bottom edge, so a box parked near the canvas top has a
     large `bottom`: on a shorter viewport that number alone would push the
     window up over the head, so the canvas bounds it too. */
  function clampBox(saved, def_, main, top) {
    const s = saved || {};
    const d = def_ || {};
    const maxW = Math.max(MIN_W, Math.round(main.width - EDGE * 2));
    const maxH = Math.max(MIN_H, Math.round(main.height - top - EDGE));
    const w = clamp(s.w != null ? s.w : d.w, MIN_W, maxW);
    let h = clamp(s.h != null ? s.h : d.h, MIN_H, maxH);
    const right = clamp(s.right != null ? s.right : d.right,
      0, Math.max(0, Math.round(main.width - w - EDGE)));
    const bottom = clamp(s.bottom != null ? s.bottom : d.bottom,
      0, Math.max(0, Math.min(Math.round(main.height - h - EDGE),
                              Math.round(main.height - top - MIN_H))));
    // Cut to the canvas: the box grows from its bottom edge, so its top is
    // what crosses the head first.
    const room = Math.round(main.height - bottom - top);
    if (h > room) h = Math.max(1, room);
    return {w, h, right, bottom, main, top};
  }

  return {
    EDGE, STEP, MIN_W, MIN_H, Z_MIN, Z_MAX,
    BUDGET_DEFAULT, BUDGET_MIN, BUDGET_MAX,
    SUSPENDED_CLASS, PAUSE_TEXT,
    clamp, clampBudget, clampBox,
    configure,
    register, unregister, forget, rename, member, node, entries, nodes, keys,
    openKeys, setActive, isActive,
    raise, renumber, touch, order: orderCopy,
    isSuspended, suspendedKeys,
    suspend, resume, sync,
  };
  }

  /* The session screen's pool, and the way a second surface asks for one of its
     own (contract 2.1: one pool per surface). */
  const FloatPool = makePool();
  FloatPool.create = makePool;
  return FloatPool;
})();
