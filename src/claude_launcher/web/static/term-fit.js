/* One session terminal: the grid, and the rules that size it to its box.

   The session screen built its xterm and sized it in app.js, over the page's
   globals (`term`, `fitAddon`, `ws`, `sizeOwner`, …). A canvas tile is a
   second session terminal (contract `claunch-canvas-view-mode-e6w1s` 4절
   3단계), and the first version of it was a second recipe: its own options,
   its own fit, no non-owner path and no box observer (th-0cdcb8, review
   m-8374a6f6). This module is the one recipe both use.

     build(spec)   the xterm itself: the options the session screen settled on,
                   the fit addon, the GPU renderer, and the per-instance hooks
                   (input, resize, wheel, keys, the copy installers). What
                   differs between callers arrives in the spec.
     sizer(spec)   the size rules, over accessors (the way `TermView.create`
                   takes its state): `localFit` sizes the session to the box
                   while this viewer owns the size, `fitView` shrinks the
                   glyphs to show a grid someone else owns, `requestSize` asks
                   for the size nobody holds, `sendOwnSize` is what a grid's
                   own resize tells the PTY, and `stealSize` takes it.
     watch(box, f) one observer per box, calling `f` when the box's size
                   actually changed — the grip, a header that grew, the window.

   The session screen passes accessors over its globals, so every frame does
   what it did before this was extracted; a tile passes its own state. */

globalThis.TermFit = (() => {
  "use strict";

  /* The floor for fitView's shrinking, well below the reader's minimum: this
     is where a 384-column attach grid still fits a browser panel whole.
     Unreadably small beats a scrollbar — the grid this size is another
     viewer's, and this box only surveys it. */
  const VIEW_FONT_MIN = 4;
  const FONT_FAMILY = "Cascadia Mono, Consolas, Menlo, monospace";
  const OPEN = 1; // WebSocket.OPEN, and ChannelLink's readyState for an open channel

  const call = (fn, ...args) => (typeof fn === "function" ? fn(...args) : undefined);

  /* The xterm a session terminal is drawn with. `spec`:
       host        the element it opens into
       fontSize    the reader's size, in px
       background  the page's terminal background
       onData      what typed bytes go to
       onResize    what the grid's own resize tells the PTY
       wheel       xterm's custom wheel handler, if this view browses its own way
       keys        xterm's custom key handler
       installs    per-instance installers run after open() (copy, OSC 52, …)
       gpu         the page's GPU renderer hook
     Every hook is optional: a caller that wires its own (the session screen
     does, in freshAttach) passes none of them. */
  function build(spec) {
    const s = spec || {};
    if (!s.host || typeof Terminal !== "function") return null;
    const term = new Terminal({
      fontFamily: FONT_FAMILY,
      fontSize: s.fontSize,
      theme: { background: s.background },
      // A real scrollback: the browser's own scrolling on the main buffer
      // (the scrollbar, momentum, touch drag, find-in-page). On the alternate
      // screen xterm keeps this empty by construction, and there the program
      // owns the wheel.
      scrollback: 5000,
      // A program with mouse tracking on takes every drag as a mouse report;
      // Option on a Mac (Shift elsewhere) forces xterm's own selection, and
      // only with this flag (claunch-ekrwr).
      macOptionClickForcesSelection: true,
    });
    const fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(s.host);
    call(s.gpu, term);
    // Wired once, for the life of this terminal object.
    if (typeof s.onData === "function") term.onData(s.onData);
    for (const install of s.installs || []) call(install, term);
    if (typeof s.onResize === "function") term.onResize(s.onResize);
    if (typeof s.wheel === "function") term.attachCustomWheelEventHandler(s.wheel);
    if (typeof s.keys === "function") term.attachCustomKeyEventHandler(s.keys);
    return { term, fitAddon };
  }

  /* The size rules. `spec` (all accessors, read at call time):
       term(), fitAddon(), link()     the grid, its addon, the channel
       fontSize()                     the reader's chosen size
       owner {get,set}, held {get,set} the size ownership (daemon/ws.py)
       applying()                     a server-driven resize is being applied
       quiet()                        a drag's live refit (keep the PTY out)
       canFit()                       the box is on screen and measurable
       onScreen()                     the view is on screen at all
       sizeChip()                     repaint the take-size affordance */
  function sizer(spec) {
    const s = spec || {};
    const termOf = () => call(s.term) || null;
    const addonOf = () => call(s.fitAddon) || null;
    const linkOf = () => call(s.link) || null;
    const fontOf = () => call(s.fontSize);
    const owner = s.owner || { get: () => true, set: () => {} };
    const held = s.held || { get: () => false, set: () => {} };
    const applying = s.applying || (() => false);
    const quiet = s.quiet || (() => false);
    const canFit = s.canFit || (() => !!addonOf());
    const onScreen = s.onScreen || (() => true);
    const sizeChip = s.sizeChip || (() => {});
    const open = () => {
      const link = linkOf();
      return link && link.readyState === OPEN ? link : null;
    };

    /* What xterm renders with, as distinct from the size the reader chose:
       fitView may take the rendering below the choice to fit a foreign grid,
       and localFit restores the choice before measuring the box. */
    function setRenderFont(px) {
      const term = termOf();
      if (term && term.options.fontSize !== px) term.options.fontSize = px;
    }

    /* Make the grid as it IS fit the box as it is — by shrinking glyphs, never
       by resizing the session. This is the viewer's move when the grid
       belongs to someone else; the promise it keeps is that the terminal never
       draws outside its box, so the page never grows a scrollbar.

       One step per pixel of font is a font change and a measurement each, and
       a measurement is a style recalculation and a layout of the whole page
       (657 ms of main thread in the 2026-11-14 trace, claunch-xi94z). The grid
       a font size renders is inversely proportional to it, so one measurement
       says where the fit lands; the loops then settle the cell rounding, and a
       pixel the estimate left behind is given back — never above the reader's
       size. */
    function fitView() {
      const term = termOf();
      const fitAddon = addonOf();
      if (!term || !fitAddon || !onScreen()) return;
      const chosen = fontOf();
      let size = chosen;
      setRenderFont(size);
      let p = fitAddon.proposeDimensions();
      if (!p || (p.cols >= term.cols && p.rows >= term.rows)) return;
      const want = Math.min(size * p.cols / term.cols, size * p.rows / term.rows);
      const target = Math.max(VIEW_FONT_MIN, Math.min(size - 1, Math.floor(want)));
      if (target < size) {
        size = target;
        setRenderFont(size);
        p = fitAddon.proposeDimensions();
      }
      while (p && size > VIEW_FONT_MIN && (p.cols < term.cols || p.rows < term.rows)) {
        size -= 1;
        setRenderFont(size);
        p = fitAddon.proposeDimensions();
      }
      while (p && size < chosen && size < Math.ceil(want)) {
        setRenderFont(size + 1);
        const up = fitAddon.proposeDimensions();
        if (!up || up.cols < term.cols || up.rows < term.rows) { setRenderFont(size); break; }
        size += 1;
        p = up;
      }
    }

    /* Size the SESSION to this box, at the reader's chosen font size. Every
       fit must pass through here — a fit measured while fitView has the glyphs
       shrunk would claim a grid far wider than the reader can read.

       A viewer that does not hold the size leaves its grid alone (it mirrors
       the owner's). While nobody holds it, this box's dimensions are the
       claim; while another viewer does, nothing is asked at all — a focus or a
       refit is not a steal. Taking it is the take-size control. */
    function localFit() {
      if (!canFit()) return;
      if (!owner.get()) {
        if (!held.get()) requestSize();
        fitView();
        return;
      }
      setRenderFont(fontOf());
      addonOf().fit();
    }

    /* Ask the daemon for the session's size, at this box's dimensions, without
       touching the local grid: if it is granted, the `size_owner` and `resize`
       frames that follow make this viewer the owner and fit it. */
    function requestSize() {
      const link = open();
      const fitAddon = addonOf();
      if (!link || !fitAddon) return;
      setRenderFont(fontOf());
      const p = fitAddon.proposeDimensions();
      if (!p || !(p.cols > 0) || !(p.rows > 0)) return;
      link.send(JSON.stringify({ type: "resize", cols: p.cols, rows: p.rows }));
    }

    /* What this viewer tells the PTY when its own grid changed size: a resize
       applied from a server broadcast is not echoed back (or two viewers
       ping-pong forever), a drag's live refit keeps the PTY out of it (one
       resize per pointermove reflows the session's TUI dozens of times,
       claunch-arhf5.1), and only the size owner sizes the session. */
    function sendOwnSize({ cols, rows }) {
      if (applying()) return;
      if (quiet()) return;
      if (!owner.get()) return;
      const link = open();
      if (link) link.send(JSON.stringify({ type: "resize", cols, rows }));
    }

    /* Take the size from whoever holds it: the session is resized to this
       box, and the other viewers mirror it from now on. */
    function stealSize() {
      const term = termOf();
      const link = open();
      if (!term || !link) return;
      link.send(JSON.stringify({ type: "steal" }));
      owner.set(true);
      held.set(true);
      sizeChip();
      localFit();
      link.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
      link.send(JSON.stringify({ type: "repaint" }));
    }

    return { setRenderFont, fitView, localFit, requestSize, sendOwnSize, stealSize };
  }

  /* The content box (px) a grid of `cols` × `rows` needs in its host, by the
     fit addon's own arithmetic read backwards (vendor/addon-fit.js
     proposeDimensions): the renderer's cell, the scrollbar lane the addon
     takes off the width, and the grid element's padding. Half a cell is
     added on each axis, so the addon's floor lands on exactly `cols` and
     `rows` whatever sub-pixel the cell carries. Null while the renderer has
     no cell yet (a host that has not been on screen). The cell is read where
     the addon reads it, so the two cannot disagree. */
  function boxFor(term, cols, rows) {
    if (!term || !(cols > 0) || !(rows > 0)) return null;
    const dims = term._core && term._core._renderService
      && term._core._renderService.dimensions;
    const cell = dims && dims.css && dims.css.cell;
    if (!cell || !(cell.width > 0) || !(cell.height > 0) || !term.element) return null;
    const lane = term.options.scrollback === 0
      ? 0 : ((term.options.overviewRuler && term.options.overviewRuler.width) || 14);
    const cs = window.getComputedStyle(term.element);
    const px = (k) => parseInt(cs.getPropertyValue(k)) || 0;
    return {
      w: Math.ceil((cols + 0.5) * cell.width + lane + px("padding-left") + px("padding-right")),
      h: Math.ceil((rows + 0.5) * cell.height + px("padding-top") + px("padding-bottom")),
    };
  }

  /* Refit when the box the grid fills changes size — every way it can: a
     grip, a header that grew or shrank above it, the window, a tile moving
     between layouts. An observer pass that reports the same box costs
     nothing. Returns the disconnect. */
  function watch(box, onChange) {
    if (!box || typeof ResizeObserver !== "function" || typeof onChange !== "function") {
      return () => {};
    }
    let w = -1;
    let h = -1;
    const observer = new ResizeObserver(() => {
      if (box.clientWidth === w && box.clientHeight === h) return;
      w = box.clientWidth;
      h = box.clientHeight;
      onChange();
    });
    observer.observe(box);
    return () => observer.disconnect();
  }

  return { build, sizer, watch, boxFor, VIEW_FONT_MIN, FONT_FAMILY };
})();
