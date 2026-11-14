/* The rail header's rendering meter (claunch-k2ewx), run against stubs.

   The status overlay reports the relay, the round trips, the PTY host and
   the machine -- all of them read from the daemon. This module adds the one
   number none of those carry: what this tab spent drawing itself. It is
   measured in the page from PerformanceObserver entries, so the harness
   drives the real module with a fake clock, a fake observer registry and a
   stub badge.

   What this file pins:
     - what the observers keep: long tasks, slow `event` entries (below the
       threshold is dropped), long animation frames, and the ring buffer's
       cap;
     - what the badge says: "render 0" while the window is quiet,
       "render <count> / <longest>ms" once something is in it, and back to
       "render 0" after the window empties;
     - the detail lines: the window count and longest, input-to-paint
       percentiles over the events above the threshold, the frame line when
       the browser reports long animation frames and an explicit "this
       browser reports none" when it does not;
     - a browser that supports none of the three types hides the badge
       instead of pinning a zero on the line;
     - the renderer line: whatever the page's registry reports is printed
       as `renderer: …`, the WebGPU note is always there (this build has no
       WebGPU renderer), and a missing registry is reported as missing
       rather than guessed at (claunch-k2ewx.1);
     - the page wires it: the badge lives inside the overlay, and
       render-meter.js loads after status-line.js and before app.js. */
const fs = require("fs");
const path = require("path");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "render-meter.js"), "utf8");
const line = fs.readFileSync(path.join(STATIC, "status-line.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

class El {
  constructor() {
    this.className = "";
    this.textContent = "";
    this.attrs = {};
  }
  get classList() {
    const self = this;
    const list = () => self.className.split(/\s+/).filter(Boolean);
    return {
      add(c) { if (!list().includes(c)) self.className = [...list(), c].join(" "); },
      remove(c) { self.className = list().filter((x) => x !== c).join(" "); },
      contains(c) { return list().includes(c); },
    };
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
}

/* A page with a clock we turn and a timer queue we run. */
function build(types) {
  let clock = 0;
  const timers = [];
  const handlers = {};
  const observed = [];

  class StubObserver {
    constructor(cb) { this.cb = cb; }
    observe(options) {
      observed.push(options.type);
      handlers[options.type] = this.cb;
    }
  }
  StubObserver.supportedEntryTypes = types;

  const emit = (type, entries) => {
    const cb = handlers[type];
    if (cb) cb({ getEntries: () => entries });
  };
  const advance = (ms) => {
    clock += ms;
    for (let guard = 0; guard < 50; guard += 1) {
      timers.sort((a, b) => a.at - b.at);
      const next = timers[0];
      if (!next || next.at > clock) break;
      timers.shift();
      next.fn();
    }
  };
  const setTimeoutStub = (fn, wait) => {
    timers.push({ at: clock + Math.max(0, wait || 0), fn });
    return timers.length;
  };

  const badge = new El();
  badge.className = "badge hidden";
  const doc = { getElementById: (id) => (id === "render-badge" ? badge : null) };
  const perf = { now: () => clock };
  let synced = 0;
  globalThis.StatusLine = { sync: () => { synced += 1; } };
  delete globalThis.RenderMeter;

  new Function("document", "performance", "PerformanceObserver", "setTimeout", src)(
    doc, perf, StubObserver, setTimeoutStub);

  return {
    badge, observed, emit, advance, api: globalThis.RenderMeter,
    syncs: () => synced,
  };
}

/* ---- 1. a browser that reports none of the three types hides the badge ---- */
{
  const w = build([]);
  check("no supported type => the badge stays hidden",
        w.badge.classList.contains("hidden"), w.badge.className);
  check("no supported type => nothing says anything", w.badge.textContent === "",
        w.badge.textContent);
  check("every observer was asked for", w.observed.length === 0, w.observed);
}

/* ---- 2. a quiet window reads as zero, with a detail that says so ---- */
{
  const w = build(["longtask", "event", "long-animation-frame"]);
  check("the observers are opened", w.observed.join(",") === "longtask,event,long-animation-frame",
        w.observed);
  check("the badge shows at once", !w.badge.classList.contains("hidden"), w.badge.className);
  check("a quiet window reads as render 0", w.badge.textContent === "render 0",
        w.badge.textContent);
  const title = w.badge.getAttribute("title") || "";
  check("the detail says the window is quiet", /last 60s: nothing over 50ms/.test(title), title);
  check("input percentiles are left out with no events", !/input to paint/.test(title), title);
  check("the detail names the trace-only limits",
        /only in a DevTools trace/.test(title), title);
}

/* ---- 3. a long task is kept, counted and described ---- */
{
  const w = build(["longtask", "event"]);
  w.emit("longtask", [{ duration: 120, startTime: 0 }, { duration: 20, startTime: 10 }]);
  w.advance(1000);
  check("one long task is counted", w.badge.textContent === "render 1 / 120ms",
        w.badge.textContent);
  const title = w.badge.getAttribute("title") || "";
  check("the detail carries the window's longest", /longest 120ms/.test(title), title);
  check("the recent list names the task", /1\.0s ago {2}task {2}120ms/.test(title), title);
  check("a 20ms task is not a long task",
        (w.api.count() === 1), w.api.count());
  check("the line was told to redraw", w.syncs() > 0, w.syncs());
}

/* ---- 4. input-to-paint is measured over the events above the threshold ---- */
{
  const w = build(["longtask", "event"]);
  w.emit("event", [
    { name: "keydown", duration: 30, startTime: 0 },     // under EVENT_MIN_MS
    { name: "keydown", duration: 80, startTime: 100 },
    { name: "keydown", duration: 200, startTime: 200 },
  ]);
  check("a 30ms event is not kept", w.api.count() === 2, w.api.count());
  const s = w.api.now();
  check("two events are in the window", s.n60 === 2, s.n60);
  const title = (w.advance(1000), w.badge.getAttribute("title") || "");
  check("p50 is the smaller of the two", /p50 80ms/.test(title), title);
  check("p90 is the larger of the two", /p90 200ms/.test(title), title);
  check("the maximum is the slowest", /max 200ms/.test(title), title);
  check("the event count is the kept one", /over 2 event\(s\) over 64ms/.test(title), title);
  check("the recent list carries the event's name", /keydown/.test(title), title);
}

/* ---- 5. long frames, and the browsers that do not report them ---- */
{
  const withFrames = build(["longtask", "event", "long-animation-frame"]);
  withFrames.emit("long-animation-frame", [{ duration: 90, startTime: 0 }]);
  const title = (withFrames.advance(1000), withFrames.badge.getAttribute("title") || "");
  check("a long frame is counted", /frames over 50ms: 1/.test(title), title);

  const withoutFrames = build(["longtask", "event"]);
  withoutFrames.advance(1000);
  const said = withoutFrames.badge.getAttribute("title") || "";
  check("a browser without long frames says so",
        /this browser reports no long animation frames/.test(said), said);
}

/* ---- 6. the ring buffer holds its cap ---- */
{
  const w = build(["longtask", "event"]);
  const burst = [];
  for (let i = 0; i < 250; i += 1) burst.push({ duration: 60 + i, startTime: i });
  w.emit("longtask", burst);
  check("the buffer stops at its cap", w.api.count() === w.api.cap, w.api.count());
  w.advance(1000);
  check("the pill counts what is in the window", w.badge.textContent === "render 200 / 309ms",
        w.badge.textContent);
  const lines = (w.badge.getAttribute("title") || "").split("\n");
  const recents = lines.filter((l) => /s ago {2}/.test(l));
  check("the recent list is five lines", recents.length === 5, recents);
}

/* ---- 7. the window empties and the badge goes back to zero ---- */
{
  const w = build(["longtask", "event"]);
  w.emit("longtask", [{ duration: 400, startTime: 0 }]);
  w.advance(1000);
  check("the task is on the pill", w.badge.textContent === "render 1 / 400ms", w.badge.textContent);
  w.advance(61000);
  check("the window emptied", w.badge.textContent === "render 0", w.badge.textContent);
  const title = w.badge.getAttribute("title") || "";
  check("the detail says the window is quiet again",
        /last 60s: nothing over 50ms/.test(title), title);
}

/* ---- 8. the detail says which renderer is paying (claunch-k2ewx.1) ---- */
{
  globalThis.RendererState = {
    line: () => "session terminal WebGL canvas; CLI terminal not open in this tab",
  };
  const w = build(["longtask", "event"]);
  const title = w.badge.getAttribute("title") || "";
  check("the detail prints the registry's reading",
        /renderer: session terminal WebGL canvas; CLI terminal not open/.test(title), title);
  check("the detail says this build has no WebGPU renderer",
        /webgpu: none in this build/.test(title), title);
  delete globalThis.RendererState;

  const bare = build(["longtask", "event"]);
  const said = bare.badge.getAttribute("title") || "";
  check("a page without a registry says the reading is not reported",
        /renderer: not reported/.test(said), said);
}

/* ---- 9. the page wires it ---- */
{
  const header = html.slice(html.indexOf('<aside id="sidebar">'), html.indexOf("</header>"));
  const overlay = header.slice(header.indexOf('id="status-overlay"'));
  check("the render badge lives inside the overlay",
        overlay.includes('id="render-badge"'), overlay.slice(0, 200));
  check("status-line.js knows the group",
        /"render-badge"/.test(line) && /"render-badge": "render"/.test(line));
  const meter = html.indexOf("static/render-meter.js");
  check("render-meter.js loads after status-line.js",
        meter > html.indexOf("static/status-line.js"));
  check("render-meter.js loads before app.js", meter < html.indexOf("static/app.js"));
}

if (failures) {
  console.log(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("rendermeter_check: ok");
