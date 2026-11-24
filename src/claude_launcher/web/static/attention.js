/* The dashboard's half of the attention event log (claunch-5cijd.11).

   `ClaunchAttention.note(kind, {session, pane, ref})` files one event of the
   person's attention: a session page opened or focused, a canvas tile
   focused / clicked / maximized, a panel opened or focused, a notice card
   clicked or dismissed. The kinds are the daemon's `attention_log.ATTN_KINDS`
   (dashboard rows), and `docs/context-summary.md` 「주의 사건 로그」 lists
   them. Something merely shown on the screen is never noted: the callers
   sit on a press, a focus or an open.

   Two filters run here, before anything leaves the page:
     hidden   -- nothing is noted while `document.hidden` is true (a tab in
                 the background, a minimised window): focus that moves there
                 is not the person's;
     debounce -- a repeat of the same (kind, session, pane, ref) within
                 DEBOUNCE_MS is dropped, so a run of clicks on one tile is
                 one row.
   Events are batched and posted every FLUSH_MS (and at once when the page
   goes hidden). Only `ref` is sent; the daemon fills `refs`. */
(function () {
  "use strict";
  const DEBOUNCE_MS = 2000;
  const FLUSH_MS = 3000;
  const MAX_BATCH = 100;
  const KINDS = new Set([
    "session.open", "session.focus",
    "tile.focus", "tile.click", "tile.maximize",
    "panel.open", "panel.focus",
    "notice.click", "notice.dismiss",
  ]);

  let queue = [];
  let timer = null;
  const last = new Map();
  let send = (events) => fetch("api/attention/events", {
    method: "POST", credentials: "same-origin", keepalive: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ events }),
  });
  let now = () => Date.now();

  function hidden() {
    return typeof document !== "undefined" && !!document.hidden;
  }

  function text(v) { return v === undefined || v === null ? "" : String(v); }

  function note(kind, fields) {
    if (!KINDS.has(kind)) return false;
    if (hidden()) return false;
    const f = fields || {};
    const session = text(f.session), pane = text(f.pane), ref = text(f.ref);
    const key = [kind, session, pane, ref].join("\u0000");
    const t = now();
    const was = last.get(key);
    if (was !== undefined && t - was >= 0 && t - was < DEBOUNCE_MS) return false;
    last.set(key, t);
    if (last.size > 512) {
      for (const k of Array.from(last.keys()).slice(0, 256)) last.delete(k);
    }
    queue.push({ kind, session, pane, ref, at: t / 1000 });
    if (queue.length >= MAX_BATCH) flush();
    else if (!timer) timer = setTimeout(flush, FLUSH_MS);
    return true;
  }

  function flush() {
    if (timer) { clearTimeout(timer); timer = null; }
    while (queue.length) {
      const events = queue.splice(0, MAX_BATCH);
      try {
        const p = send(events);
        if (p && typeof p.catch === "function") p.catch(() => {});
      } catch { /* a lost batch is lost; the page keeps working */ }
    }
  }

  function configure(opts) {
    const o = opts || {};
    if (typeof o.send === "function") send = o.send;
    if (typeof o.now === "function") now = o.now;
  }

  function pending() { return queue.slice(); }

  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("visibilitychange", () => { if (document.hidden) flush(); });
  }

  globalThis.ClaunchAttention = {
    note, flush, configure, pending, DEBOUNCE_MS, FLUSH_MS, KINDS: Array.from(KINDS),
  };
})();
