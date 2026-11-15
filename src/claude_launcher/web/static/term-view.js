/* What one terminal's frame stream means.

   A socket's frames arrive at whatever is drawing one grid: the session
   screen's single terminal today, a canvas tile (`#/canvas`) next. Which frame
   resizes the grid, which one only marks the head, which ones belong to the
   focused view alone, and which one means the program is over — those are the
   same rules for both, and they are the rules this module holds (contract
   `claunch-canvas-view-mode-e6w1s` 3절, 「프레임별 타일 처리」).

   What differs is where a terminal lives and what surrounds it, so that is
   what the caller hands in: a context object with the six fields a tile has —
   `term`, `fit`, `onExit`, `focused`, `status`, `owns` — plus the hooks the
   page behind it needs. A hook a caller leaves out is a no-op, so the session
   screen passes the ones it has and a tile passes its own; nothing here reads
   a global, and nothing here knows which screen it is on.

   `#term-view` in index.html is a DOM fieldset (the terminal's own box). This
   module and its global are `TermView` — different things, different names.

   One frame is not here: `attach_error` (a refused attach, `channelFrame` in
   app.js) never reaches a view. What a deleted session's screen shows today
   is the link's own two lines — `[disconnected — reconnecting…]`, then
   `[still nothing — press reconnect in the header, or reload]` with the chip
   at `lost` — and the refusal's reason (`no session named 'sX'`) stays in the
   link log. Measured for contract 6절 on 2026-11-15; a tile uses the same
   wording, so stage 3 should move those two strings out of linkDown/
   scheduleReconnect rather than type them again. */
(function () {
  "use strict";

  /* Every frame this module answers, in the order the table reads them. A
     frame outside this list is ignored by the caller's own switch (the
     session screen logs nothing for it today either). */
  const FRAMES = [
    "pong", "shutdown", "init", "buffer", "mouse", "scrolled",
    "state", "size_owner", "resize", "notice", "line_sync", "exit",
  ];

  function noop() {}

  /* A `{get x, set x}` pair over a private slot, for a caller that does not
     keep the value itself (a tile, whose state is its own). */
  function slot(initial) {
    let value = initial;
    return { get: () => value, set: (next) => { value = next; } };
  }

  function pair(get, set) {
    return { get: get || (() => undefined), set: set || noop };
  }

  /* Build one view over one context. Everything is captured here once; the
     caller's accessors are read at each frame, so a value it replaces later
     (a new grid after `restoreTerminal`) is the one this view uses. */
  function create(spec) {
    const s = spec || {};
    const termOf = s.term;
    if (typeof termOf !== "function") {
      throw new Error("TermView.create needs a term() accessor");
    }
    const fit = s.fit || noop;
    const onExit = s.onExit || noop;
    const onRevive = s.onRevive || noop;
    const focused = s.focused || (() => true);
    const status = s.status || noop;
    const refitSoon = s.refitSoon || noop;
    const sizeChip = s.sizeChip || noop;
    const scrollChip = s.scrollChip || noop;
    const input = s.input || noop;            // status-dependent input affordances
    const lineSync = s.lineSync || noop;      // (name, force)
    const flush = s.flush || noop;            // (sameChild)
    const linkLog = s.linkLog || noop;        // (kind, detail)
    const notice = s.notice || noop;          // (msg)
    const applyLineSync = s.applyLineSync || noop;
    const screen = s.screen || (() => true);  // is this view the one on screen
    const pageFocused = s.pageFocused || (() => false);
    const pageHidden = s.pageHidden || (() => false);
    const resync = s.resync || noop;          // take the size back from a claim
    const guard = s.guard || ((fn) => fn());  // run without echoing a resize
    const repaint = s.repaint || noop;        // ask the daemon to redraw
    const pong = s.pong || noop;
    const shutdown = s.shutdown || noop;      // (msg) — the page says why
    const nameOf = s.name || (() => null);

    // The six fields. `owns` and `attach` default to private state so a tile
    // can pass `owns` alone; `scroll` is the wheel regime this view is in.
    const owns = s.owns || { owner: pair(), held: pair() };
    const owner = owns.owner || pair();
    const held = owns.held || pair();
    const attach = s.attach || { pid: pair(), boot: pair() };
    const pid = attach.pid || pair();
    const boot = attach.boot || pair();
    const scroll = s.scroll || { alt: slot(false), mouse: slot(false), offset: slot(0) };
    const altScreen = scroll.alt || slot(false);
    const mouseTracking = scroll.mouse || slot(false);
    const scrollOffset = scroll.offset || slot(0);

    /* The program this view is bound to is over. `by` names the telling:
       an `exit` frame published by the child ending, or an `init` that says
       the child had already ended before this socket existed. */
    function ended(by, detail) {
      onExit(by, detail);
    }

    function handleFrame(msg) {
      const type = msg && msg.type;

      if (type === "pong") {
        pong();
        return;
      }

      if (type === "shutdown") {
        // The daemon wrote this before it stopped answering, so the page can
        // know the outage was asked for instead of inferring it from silence
        // (claunch-9akgh). `restart` says which: a successor is coming, or
        // the daemon is being stopped and nothing will answer until someone
        // starts one. A stop must not be dressed up as a restart that will
        // resolve — the caller's hook keeps that distinction.
        shutdown(msg);
        return;
      }

      if (type === "init") {
        // Seed the grid with the session's current size without echoing it
        // back; the fit below sends this view's own size as the single resize.
        guard(() => termOf().resize(msg.cols, msg.rows));
        // The seeded grid may be another viewer's (an attach in a maximized
        // terminal): render it whole right now, before the refit below claims
        // the size — a 50ms flash of a grid overflowing its box is still a
        // scrollbar someone can see.
        fit();
        // Is this the same program we were talking to before the link
        // dropped? A respawn — or a daemon restart that relaunched the session
        // — keeps the name and replaces the child, and the pid alone cannot
        // say so across a restart, since a retired record keeps the pid it
        // last had.
        const same = pid.get() !== null
          && msg.pid === pid.get()
          && (!msg.boot_id || !boot.get() || msg.boot_id === boot.get());
        pid.set(msg.pid || null);
        boot.set(msg.boot_id || null);
        // Whether this socket starts on a live child is the first fact a
        // "session ended" over a running session is traced back to.
        linkLog("term.init", { session: nameOf(), pid: pid.get(), boot: boot.get(),
                               status: msg.status, exited: !!msg.exited, same });
        // A daemon from before size ownership sends no `owner`: every viewer
        // sized the session then, so this one does too.
        owner.set(msg.owner !== false);
        held.set(true);
        sizeChip();
        status(msg.status);
        input();
        const name = nameOf();
        if (name) lineSync(name, true);
        flush(same);
        // Adopt the viewer's size once attached.
        refitSoon(50);
        // A fresh socket always starts live, in whatever buffer the program
        // is drawing — and with whoever owns the mouse still owning it.
        altScreen.set(!!msg.alt);
        mouseTracking.set(!!msg.mouse);
        scrollOffset.set(0);
        scrollChip();
        // ...unless there is no program there at all. A viewer landing on a
        // session that had ALREADY finished (`#/s/<name>` for a killed one)
        // never receives an `exit` frame — that one is published by a child
        // ending, and this child ended before anybody subscribed — so the init
        // flag is the only telling there is. Reading it is what keeps this
        // terminal out of a loop: the repaint above hands xterm the program's
        // own mouse modes back (?1003h — any-event tracking is in a claude
        // session's final screen), so without it a mouse MOVEMENT over the
        // terminal writes to a child that is gone, the daemon ends the socket
        // on it, and the link answers a close it takes for an outage by
        // reconnecting, repainting, and being closed again a moment later.
        // That loop is what a reader sees as a terminal that will not sit
        // still.
        // ...and a live one is the same word for the other direction: the
        // child this socket is on is running, so nothing about this terminal
        // is over. The flag is not only the socket's, though — snapshotAttach
        // sets it from an ended record, and the poll then replaces the
        // snapshot with this live terminal once the record shows a running
        // session. That record carries the same pid, so termInputEnded's "the
        // poll lagging an `exit` frame" branch held "session ended — a line
        // sent now is queued ..." up over a running session for as long as the
        // reader stayed on it (claunch-8d9fg; the link log shows `term.init
        // ... exited=false` followed by `input.verdict ... ended=true
        // why="record running, same pid" by="snapshot"`). The daemon's own
        // word for this socket's child lifts it.
        if (msg.exited) ended("init", { status: msg.status, code: msg.exit_code });
        else onRevive("init", { status: msg.status });
        return;
      }

      if (type === "buffer") {
        // Only the focused view follows the program's buffer: on a canvas the
        // wheel belongs to the tile in use, and a background tile's buffer
        // change must not move it.
        if (!focused()) return;
        altScreen.set(!!msg.alt);
        if (!altScreen.get()) {
          // The TUI left the alternate screen: xterm's own scrollback takes
          // over for the wheel, and the daemon has already unfrozen us
          // (ws.py).
          scrollOffset.set(0);
        }
        scrollChip();
        return;
      }

      if (type === "mouse") {
        // The program took the mouse, or gave it back. Either way the wheel
        // changes hands; the daemon has already unfrozen us if it had to.
        if (!focused()) return;
        mouseTracking.set(!!msg.tracking);
        if (mouseTracking.get()) scrollOffset.set(0);
        scrollChip();
        return;
      }

      if (type === "scrolled") {
        // The daemon's clamped answer to a scroll control — the truth for the
        // chip and for sendInput's snap-to-live.
        if (!focused()) return;
        scrollOffset.set(msg.offset || 0);
        scrollChip();
        return;
      }

      if (type === "state") {
        // The head's status only: what the badge says, and whether a line can
        // be typed at all.
        status(msg.status);
        input();
        return;
      }

      if (type === "size_owner") {
        // The size changed hands. Losing it needs nothing more here: the new
        // owner's grid arrives as the `resize` frame below, and is mirrored.
        owner.set(!!msg.owner);
        held.set(!!msg.held);
        sizeChip();
        // The owner left and nobody sizes the session: the view on screen
        // claims it with its own size.
        if (!held.get() && screen() && !pageHidden()) refitSoon(50);
        return;
      }

      if (type === "resize") {
        const term = termOf();
        if (term.cols === msg.cols && term.rows === msg.rows) {
          // This view's own claim echoing back, or no news. Filtering on the
          // dims (rather than on visibility, as this used to) is also what
          // keeps a stale echo over the relay from churning the grid.
        } else if (owner.get() && pageFocused() && screen()) {
          // This view holds the size and something else set it (the REST
          // resize, a daemon restart): take it back. Only the owner does this,
          // and only one viewer is the owner, so nothing answers back.
          resync();
        } else {
          // Not the view in use: mirror the claimed grid — it is the daemon's
          // truth, and a grid that disagrees with the PTY wraps every long
          // line into garble — then shrink the glyphs until the whole of it
          // fits this box (fit), and ask for a repaint to fill the new shape.
          guard(() => termOf().resize(msg.cols, msg.rows));
          fit();
          repaint();
        }
        return;
      }

      if (type === "notice") {
        notice(msg);
        return;
      }

      if (type === "line_sync") {
        applyLineSync(msg);
        return;
      }

      if (type === "exit") {
        // Not a broken link: the program finished under this socket. The
        // notice belongs where this frame lands rather than in `onExit`,
        // because this is the case where it arrives after the program's own
        // last output.
        ended("exit", { code: msg.code });
        termOf().write(
          `\r\n\x1b[90m[session exited (code ${msg.code})] ` +
          `- press "resume" above to relaunch it\x1b[0m\r\n`
        );
        return;
      }
    }

    return {
      handleFrame,
      /* The view's own reading of the program's modes, for a caller that
         decides anything outside a frame (the wheel, snap-to-live). */
      get alt() { return altScreen.get(); },
      get mouse() { return mouseTracking.get(); },
      get offset() { return scrollOffset.get(); },
    };
  }

  globalThis.TermView = { create, FRAMES };
})();
