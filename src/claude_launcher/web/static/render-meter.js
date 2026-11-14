/* The rail header's rendering meter (claunch-k2ewx).

   The status overlay already reports the relay, the round trips, the PTY
   host and the machine -- every one of those numbers is read from the
   daemon. None of them says what this tab spent drawing itself, which is
   the number a person feels while typing and the one a Chrome trace
   otherwise costs a minute to get.

   What the page can observe without a profiler:
     - `longtask` entries: main-thread work over 50ms;
     - `event` entries over EVENT_MIN_MS: a key press or click measured
       from the input to the next paint (Chrome's Event Timing);
     - `long-animation-frame` entries: a frame that took over 50ms to
       produce. Only Chrome reports these, and only at that size -- a frame
       between 16.7ms and 50ms needs a permanent rAF loop to see, and that
       loop's own cost would be part of what it measures.
   The style-recalc count and the function that caused a recalc are not
   readable from page JavaScript; they exist only in a DevTools trace, and
   the group says so rather than pretending the numbers here explain them.

   One more line belongs with those numbers: which renderer the terminal is
   actually drawing with (claunch-k2ewx.1). A slow key press on the WebGL
   canvas and the same press on xterm's DOM rows are different problems, and
   the counts alone cannot tell them apart. app.js keeps the reading
   (globalThis.RendererState) and calls RenderMeter.touch() when it changes,
   so the detail follows a lost context without waiting for an event.

   Cost: the observers push into a ring buffer and nothing else; the string
   and the DOM writes happen at most once a second, and only while
   something happened in the window. A quiet page runs no timer at all,
   and the badge says "render 0" instead of disappearing -- a surface that
   hides until it fires is one a person cannot tell from a broken one. */
(() => {
  "use strict";

  const CAP = 200;              // measured events kept, oldest dropped first
  const PILL_MS = 10000;        // what the pill's count and maximum cover
  const WINDOW_MS = 60000;      // what the detail's counts cover
  const RECENT = 5;             // events listed one per line
  const PAINT_MS = 1000;        // the soonest two repaints, in ms
  const EVENT_MIN_MS = 64;      // Chromium's own "slow event" threshold
  const LONG_MS = 50;           // what counts as a long task

  const events = [];            // {at, kind, ms, name}, oldest first
  const kinds = [];             // the entry types this browser reports
  let timer = null;
  let lastPaint = 0;

  function nowMs() {
    return typeof performance !== "undefined" && performance.now
      ? performance.now() : Date.now();
  }

  function supports(type) {
    try {
      return typeof PerformanceObserver === "function"
        && Array.isArray(PerformanceObserver.supportedEntryTypes)
        && PerformanceObserver.supportedEntryTypes.includes(type);
    } catch {
      return false;
    }
  }

  function record(kind, ms, at, name) {
    events.push({ kind, ms, at: typeof at === "number" ? at : nowMs(), name: name || "" });
    if (events.length > CAP) events.splice(0, events.length - CAP);
    schedule();
  }

  function observe(type, handle, options) {
    if (!supports(type)) return;
    try {
      const po = new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) handle(entry);
      });
      po.observe(Object.assign({ type, buffered: true }, options || {}));
      kinds.push(type);
    } catch {
      // A type the browser names but refuses is simply not measured; the
      // detail line says which ones are missing.
    }
  }

  /* The soonest repaint that the window can call for: PAINT_MS after the
     last one while anything is still inside the window. */
  function schedule() {
    if (timer != null) return;
    const now = nowMs();
    const wait = Math.max(0, PAINT_MS - (now - lastPaint));
    timer = setTimeout(() => {
      timer = null;
      paint();
      const newest = events.length ? events[events.length - 1].at : -Infinity;
      if (nowMs() - newest <= WINDOW_MS) schedule();
    }, wait);
  }

  /* Nearest rank: the smallest value at or above the p-th percentile, so a
     single slow key press is visible in p90 rather than averaged away. */
  function percentile(sorted, p) {
    if (!sorted.length) return 0;
    const i = Math.ceil((p / 100) * sorted.length) - 1;
    return sorted[Math.min(sorted.length - 1, Math.max(0, i))];
  }

  function summarize(now) {
    let n10 = 0, max10 = 0, n60 = 0, max60 = 0;
    const inputs = [];
    let frames = 0;
    for (const e of events) {
      if (now - e.at > WINDOW_MS) continue;
      n60 += 1;
      if (e.ms > max60) max60 = e.ms;
      if (now - e.at <= PILL_MS) {
        n10 += 1;
        if (e.ms > max10) max10 = e.ms;
      }
      if (e.kind === "input") inputs.push(e.ms);
      if (e.kind === "frame") frames += 1;
    }
    inputs.sort((a, b) => a - b);
    return { n10, max10, n60, max60, inputs, frames };
  }

  /* The renderer line comes from app.js, which is the module that loads the
     addon and therefore the only one that knows whether it is still live.
     render-meter.js loads before app.js (index.html), so the reading is
     taken at paint time and an absent registry is reported as such rather
     than guessed at. */
  function rendererLine() {
    try {
      const state = globalThis.RendererState;
      if (state && typeof state.line === "function") return state.line();
    } catch {
      // A registry that throws is still no reading; the line says so below.
    }
    return "not reported (this page has no renderer registry yet)";
  }

  function detail(s, now) {
    const lines = [];
    lines.push(s.n60
      ? `last ${Math.round(WINDOW_MS / 1000)}s: ${s.n60} slow event(s), longest ${Math.round(s.max60)}ms`
      : `last ${Math.round(WINDOW_MS / 1000)}s: nothing over ${LONG_MS}ms on this tab's main thread`);
    lines.push(`renderer: ${rendererLine()}`);
    lines.push(`webgpu: none in this build -- only @xterm/addon-webgl is vendored,`);
    lines.push(`so the two paths above are WebGL and xterm's DOM rows.`);
    if (s.inputs.length) {
      lines.push(`input to paint: p50 ${Math.round(percentile(s.inputs, 50))}ms`
        + ` / p90 ${Math.round(percentile(s.inputs, 90))}ms`
        + ` / max ${Math.round(s.inputs[s.inputs.length - 1])}ms`
        + ` over ${s.inputs.length} event(s) over ${EVENT_MIN_MS}ms`);
    }
    if (kinds.includes("long-animation-frame")) {
      lines.push(s.frames
        ? `frames over ${LONG_MS}ms: ${s.frames}`
        : `frames over ${LONG_MS}ms: none`);
    } else {
      lines.push(`frames: this browser reports no long animation frames`);
    }
    for (const e of events.slice(-RECENT).reverse()) {
      const ago = Math.max(0, (now - e.at) / 1000);
      const what = e.kind === "input" ? `input ${e.name || "event"}` : e.kind;
      lines.push(`${ago.toFixed(1)}s ago  ${what}  ${Math.round(e.ms)}ms`);
    }
    lines.push(`what this is: this tab's main thread. Style recalc counts and the`);
    lines.push(`function that caused them are only in a DevTools trace.`);
    return lines;
  }

  function paint() {
    const badge = typeof document !== "undefined" && document
      ? document.getElementById("render-badge") : null;
    lastPaint = nowMs();
    if (!badge) return;
    if (!kinds.length) {
      // Not one observer this browser will run: the group has nothing to
      // say, and the line drops it the way it drops an empty badge.
      badge.classList.add("hidden");
      globalThis.StatusLine?.sync();
      return;
    }
    const now = lastPaint;
    const s = summarize(now);
    badge.classList.remove("hidden");
    badge.textContent = s.n10
      ? `render ${s.n10} / ${Math.round(s.max10)}ms`
      : "render 0";
    badge.setAttribute("title", detail(s, now).join("\n"));
    globalThis.StatusLine?.sync();
  }

  function start() {
    observe("longtask", (e) => {
      if ((e.duration || 0) >= LONG_MS) record("task", e.duration, e.startTime);
    });
    observe("event", (e) => {
      const ms = e.duration || 0;
      if (ms >= EVENT_MIN_MS) record("input", ms, e.startTime, e.name);
    }, { durationThreshold: EVENT_MIN_MS });
    observe("long-animation-frame", (e) => {
      if ((e.duration || 0) >= LONG_MS) record("frame", e.duration, e.startTime);
    });
    paint();
  }

  // The page's own harnesses load this module in a stub DOM, so it holds to
  // the document it is given rather than assuming the browser's. The
  // reading side is exposed for them: the buffer's cap and what the badge
  // would say now, without waiting for a repaint.
  globalThis.RenderMeter = {
    cap: CAP,
    count: () => events.length,
    now: () => summarize(nowMs()),
    // app.js calls this when a terminal's renderer changes (a lost WebGL
    // context, a terminal built after load): the detail would otherwise
    // keep saying what was true at the previous measured event.
    touch: paint,
  };
  if (typeof document !== "undefined" && document) start();
})();
