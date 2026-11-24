/* The frame table, driven directly against a context object.

   Contract `claunch-canvas-view-mode-e6w1s` 3절 0b: the twelve frames a
   socket publishes mean the same thing to the session screen and to a canvas
   tile, and that meaning lives in term-view.js. This harness builds a view
   over a fake context and drives each frame through it — no app.js, no page —
   because that is the point of the extraction: the rules are readable and
   testable without the screen they were written on.

   The tile column of the contract's table is what the checks below assert:
   `pong` goes to the link, `shutdown` is the page's to announce, `init` seeds
   the grid and reports the ending, `buffer`/`mouse`/`scrolled` belong to the
   focused view alone, `state` marks the head, `size_owner` reaches every
   attached view, `resize` is applied locally and never echoed, `notice` and
   `line_sync` are for the page, `exit` marks the ending and writes the line. */
const fs = require("fs");
const path = require("path");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(STATIC, "term-view.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
const app = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");

new Function(src)();
const TermView = globalThis.TermView;

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

/* ---- a context that records what it was asked -------------------------- */
function build(opts) {
  const o = opts || {};
  const calls = {
    fit: 0, refitSoon: [], sizeChip: 0, scrollChip: 0, input: 0,
    lineSync: [], flush: [], linkLog: [], notice: [], applyLineSync: [],
    resync: 0, repaint: 0, pong: 0, shutdown: [], exit: [], revive: [],
    resized: [], guarded: 0,
  };
  const grid = {
    cols: o.cols === undefined ? 80 : o.cols,
    rows: o.rows === undefined ? 24 : o.rows,
    written: [],
    resize(cols, rows) { this.cols = cols; this.rows = rows; calls.resized.push([cols, rows]); },
    write(s) { this.written.push(s); },
  };
  let granted = false;                 // a size claim in flight
  const view = TermView.create({
    term: () => grid,
    fit: () => { calls.fit += 1; },
    refitSoon: (ms) => calls.refitSoon.push(ms),
    onExit: (by, detail) => calls.exit.push({ by, ...(detail || {}) }),
    onRevive: (by, detail) => calls.revive.push({ by, ...(detail || {}) }),
    focused: () => (o.focused === undefined ? true : o.focused),
    status: (s) => calls.status.push(s),
    owns: {
      owner: { get: () => (o.owner === undefined ? true : o.owner),
               set: (v) => { o.owner = v; } },
      held: { get: () => !!o.held, set: (v) => { o.held = v; } },
    },
    attach: {
      pid: { get: () => (o.pid === undefined ? null : o.pid), set: (v) => { o.pid = v; } },
      boot: { get: () => (o.boot === undefined ? null : o.boot), set: (v) => { o.boot = v; } },
    },
    scroll: {
      alt: { get: () => !!o.alt, set: (v) => { o.alt = v; } },
      mouse: { get: () => !!o.mouse, set: (v) => { o.mouse = v; } },
      offset: { get: () => (o.offset || 0), set: (v) => { o.offset = v; } },
    },
    name: () => (o.name === undefined ? "s1" : o.name),
    sizeChip: () => { calls.sizeChip += 1; },
    scrollChip: () => { calls.scrollChip += 1; },
    input: () => { calls.input += 1; },
    lineSync: (name, force) => calls.lineSync.push([name, force]),
    flush: (same) => calls.flush.push(same),
    linkLog: (kind, detail) => calls.linkLog.push({ kind, ...(detail || {}) }),
    notice: (msg) => calls.notice.push(msg),
    applyLineSync: (msg) => calls.applyLineSync.push(msg),
    screen: () => (o.screen === undefined ? true : o.screen),
    pageFocused: () => !!o.pageFocused,
    pageHidden: () => !!o.hidden,
    resync: () => { calls.resync += 1; },
    guard: (fn) => { calls.guarded += 1; fn(); },
    repaint: () => { calls.repaint += 1; },
    pong: () => { calls.pong += 1; },
    shutdown: (msg) => calls.shutdown.push(msg),
    extra: null,
  });
  calls.status = [];
  return { view, calls, grid, get o() { return o; }, granted: () => granted };
}

function frame(view, msg) { view.handleFrame(msg); }

/* ---- the table itself -------------------------------------------------- */
check("the module answers the twelve frames the contract lists",
      Array.isArray(TermView && TermView.FRAMES)
        && TermView.FRAMES.length === 12
        && ["pong", "shutdown", "init", "buffer", "mouse", "scrolled", "state",
            "size_owner", "resize", "notice", "line_sync", "exit"]
             .every((f) => TermView.FRAMES.includes(f)),
      TermView && TermView.FRAMES);
check("the page loads it before app.js, which is what uses it",
      html.indexOf('src="static/term-view.js"') >= 0
        && html.indexOf('src="static/term-view.js"') < html.indexOf('src="static/app.js"'));
check("app.js builds the session screen's view from TermView",
      /const sessionTermView = TermView\.create\(\{/.test(app)
        && /function handleFrame\(msg\) \{\s*sessionTermView\.handleFrame\(msg\);/.test(app));
check("...and it hands in the six fields a tile has",
      ["term:", "fit:", "onExit:", "focused:", "status:", "owns:"]
        .every((k) => new RegExp(`\\n  ${k.replace(":", "\\:")}`).test(app)));
check("...keeping the session screen's own four where they were",
      /sizeOwner = !!v/.test(app) && /attachedPid = v/.test(app)
        && /name: \(\) => currentName/.test(app)
        && /sizeChip: \(\) => renderSizeChip\(\)/.test(app));

/* ---- pong -------------------------------------------------------------- */
{
  const w = build();
  frame(w.view, { type: "pong" });
  check("a pong goes to the link and changes nothing else",
        w.calls.pong === 1 && w.calls.scrollChip === 0 && w.grid.written.length === 0,
        w.calls);
}

/* ---- shutdown ---------------------------------------------------------- */
{
  const w = build();
  frame(w.view, { type: "shutdown", restart: false });
  frame(w.view, { type: "shutdown", restart: true });
  check("a shutdown is the page's to announce, both ways",
        w.calls.shutdown.length === 2
          && w.calls.shutdown[0].restart === false
          && w.calls.shutdown[1].restart === true);
  check("...and it does not touch the grid or the chips",
        w.grid.written.length === 0 && w.calls.scrollChip === 0 && w.calls.sizeChip === 0);
}

/* ---- init -------------------------------------------------------------- */
{
  const w = build({ pid: null, boot: null });
  frame(w.view, { type: "init", cols: 132, rows: 43, pid: 4242, boot_id: "b1",
                  status: "busy", alt: true, mouse: true });
  check("init seeds the grid through the echo guard, then fits it",
        w.grid.cols === 132 && w.grid.rows === 43 && w.calls.guarded === 1
          && w.calls.fit === 1 && w.calls.resized.length === 1,
        [w.grid.cols, w.grid.rows, w.calls.guarded, w.calls.fit]);
  check("...records the incarnation it is bound to",
        w.o.pid === 4242 && w.o.boot === "b1");
  check("...logs the init with pid, boot, status and exited",
        w.calls.linkLog.length === 1 && w.calls.linkLog[0].kind === "term.init"
          && w.calls.linkLog[0].pid === 4242 && w.calls.linkLog[0].boot === "b1"
          && w.calls.linkLog[0].status === "busy" && w.calls.linkLog[0].exited === false,
        w.calls.linkLog);
  check("...and says this is a different program than the one it knew",
        w.calls.linkLog[0].same === false);
  check("...claims the size, marks the head and reads the buffer",
        w.o.owner === true && w.o.held === true && w.calls.sizeChip === 1
          && w.calls.status[0] === "busy" && w.o.alt === true && w.o.mouse === true
          && w.o.offset === 0 && w.calls.scrollChip === 1);
  check("...asks for a line sync and flushes what was typed",
        w.calls.lineSync.length === 1 && w.calls.lineSync[0][0] === "s1"
          && w.calls.lineSync[0][1] === true && w.calls.flush.length === 1);
  check("...and adopts its own size once attached", w.calls.refitSoon[0] === 50);
  check("...a live init revives, an exited init ends", w.calls.revive.length === 1
        && w.calls.revive[0].by === "init" && w.calls.exit.length === 0);
}
{
  const w = build({ pid: 4242, boot: "b1" });
  frame(w.view, { type: "init", cols: 80, rows: 24, pid: 4242, boot_id: "b1",
                  status: "idle" });
  check("the same pid and boot is the same program", w.calls.linkLog[0].same === true);
  check("...and a daemon that sends no owner leaves this viewer sizing",
        w.o.owner === true);
}
{
  // The third case of the `same` calculation (claunch-nz1a1): a daemon
  // restart relaunches a session under the SAME pid — a retired record keeps
  // the pid it last had — so the boot id is the only thing that says the
  // child behind this socket was replaced. Without this check, deleting the
  // boot comparison from `same` stayed green.
  const w = build({ pid: 4242, boot: "b1" });
  frame(w.view, { type: "init", cols: 80, rows: 24, pid: 4242, boot_id: "b2",
                  status: "idle" });
  check("the same pid under a new boot is a different program",
        w.calls.linkLog[0].same === false, w.calls.linkLog[0]);
  check("...so what was typed for the old child is not flushed as its own",
        w.calls.flush.length === 1 && w.calls.flush[0] === false, w.calls.flush);
}
{
  // A daemon from before boot ids sends none: what it does not say cannot
  // make this a different program.
  const w = build({ pid: 4242, boot: "b1" });
  frame(w.view, { type: "init", cols: 80, rows: 24, pid: 4242, status: "idle" });
  check("a daemon that sends no boot id is taken at its pid",
        w.calls.linkLog[0].same === true, w.calls.linkLog[0]);
}
{
  const w = build({ pid: null, boot: null });
  frame(w.view, { type: "init", cols: 80, rows: 24, pid: 99, boot_id: "b2",
                  owner: false, status: "exited", exited: true, exit_code: 3 });
  check("an init that says exited ends the view as \"init\"",
        w.calls.exit.length === 1 && w.calls.exit[0].by === "init"
          && w.calls.exit[0].code === 3 && w.calls.revive.length === 0, w.calls.exit);
  check("...and does not claim a size it was told it does not own",
        w.o.owner === false);
}
{
  const w = build({ name: null });
  frame(w.view, { type: "init", cols: 80, rows: 24, pid: 1, status: "idle" });
  check("an init with no session name asks for no line sync",
        w.calls.lineSync.length === 0);
}

/* ---- buffer / mouse / scrolled: the focused view alone ------------------ */
{
  const w = build({ focused: true, alt: true, offset: 40 });
  frame(w.view, { type: "buffer", alt: false });
  check("a focused view follows the program out of the alternate screen",
        w.o.alt === false && w.o.offset === 0 && w.calls.scrollChip === 1);
}
{
  const w = build({ focused: true, alt: true, offset: 40 });
  frame(w.view, { type: "buffer", alt: true });
  check("...and keeps its place in the history while the program draws it",
        w.o.offset === 40, w.o.offset);
}
{
  const w = build({ focused: false, alt: false });
  frame(w.view, { type: "buffer", alt: true });
  frame(w.view, { type: "mouse", tracking: true });
  frame(w.view, { type: "scrolled", offset: 12 });
  check("a view that is not focused follows none of the three",
        !w.o.alt && !w.o.mouse && !w.o.offset && w.calls.scrollChip === 0,
        [w.o.alt, w.o.mouse, w.o.offset, w.calls.scrollChip]);
}
{
  const w = build({ focused: true, mouse: false, offset: 40 });
  frame(w.view, { type: "mouse", tracking: true });
  check("the program taking the mouse sends the wheel back to live",
        w.o.mouse === true && w.o.offset === 0);
}
{
  const w = build({ focused: true, offset: 0 });
  frame(w.view, { type: "scrolled", offset: 120 });
  check("a scrolled answer is the daemon's offset",
        w.o.offset === 120 && w.calls.scrollChip === 1);
}

/* ---- state ------------------------------------------------------------- */
{
  const w = build();
  frame(w.view, { type: "state", status: "busy" });
  check("a state frame marks the head and nothing else",
        w.calls.status[0] === "busy" && w.calls.input === 1
          && w.calls.scrollChip === 0 && w.calls.sizeChip === 0);
}

/* ---- size_owner -------------------------------------------------------- */
{
  const w = build({ focused: false, owner: true, held: true });
  frame(w.view, { type: "size_owner", owner: false, held: false });
  check("losing the size is applied to a view that is not focused too",
        w.o.owner === false && w.o.held === false && w.calls.sizeChip === 1);
  check("...and a view on screen with nobody sizing claims it", w.calls.refitSoon[0] === 50);
}
{
  const w = build({ focused: false, owner: true, held: true, screen: false });
  frame(w.view, { type: "size_owner", owner: false, held: false });
  check("a view that is not on screen does not claim it", w.calls.refitSoon.length === 0);
}
{
  const w = build({ focused: false, owner: true, held: true, hidden: true });
  frame(w.view, { type: "size_owner", owner: false, held: false });
  check("...nor one whose tab is in the background", w.calls.refitSoon.length === 0);
}

/* ---- resize ------------------------------------------------------------ */
{
  const w = build({ cols: 80, rows: 24, owner: true, focused: true, pageFocused: true });
  frame(w.view, { type: "resize", cols: 80, rows: 24 });
  check("a resize that says nothing new churns nothing",
        w.calls.resync === 0 && w.calls.fit === 0 && w.grid.written.length === 0);
}
{
  const w = build({ cols: 80, rows: 24, owner: true, focused: true, pageFocused: true });
  frame(w.view, { type: "resize", cols: 100, rows: 30 });
  check("the owner takes the size back instead of mirroring it",
        w.calls.resync === 1 && w.calls.resized.length === 0 && w.calls.fit === 0);
}
{
  const w = build({ cols: 80, rows: 24, owner: false, focused: true, pageFocused: true });
  frame(w.view, { type: "resize", cols: 100, rows: 30 });
  check("a view without the size mirrors the claimed grid",
        w.grid.cols === 100 && w.grid.rows === 30 && w.calls.guarded === 1);
  check("...shrinks its glyphs to fit and asks for a repaint",
        w.calls.fit === 1 && w.calls.repaint === 1 && w.calls.resync === 0);
  check("...and never echoes the claim back", w.calls.resized.length === 1);
}

/* ---- notice / line_sync ------------------------------------------------ */
{
  const w = build();
  frame(w.view, { type: "notice", text: "hi", level: "warn" });
  frame(w.view, { type: "line_sync", mode: "shared" });
  check("a notice and a line sync are handed to the page untouched",
        w.calls.notice.length === 1 && w.calls.notice[0].text === "hi"
          && w.calls.applyLineSync.length === 1
          && w.calls.applyLineSync[0].mode === "shared");
  check("...and neither touches the grid", w.grid.written.length === 0);
}

/* ---- exit -------------------------------------------------------------- */
{
  const w = build();
  frame(w.view, { type: "exit", code: 7 });
  check("an exit frame ends the view as \"exit\"",
        w.calls.exit.length === 1 && w.calls.exit[0].by === "exit"
          && w.calls.exit[0].code === 7);
  check("...and the line it leaves says how to come back",
        w.grid.written.length === 1 && /session exited \(code 7\)/.test(w.grid.written[0])
          && /press "resume"/.test(w.grid.written[0]), w.grid.written);
}

/* ---- a frame outside the table ---------------------------------------- */
{
  const w = build();
  frame(w.view, { type: "something_new" });
  frame(w.view, {});
  frame(w.view, null);
  check("an unknown frame is ignored rather than thrown",
        w.calls.fit === 0 && w.grid.written.length === 0 && w.calls.scrollChip === 0);
}

/* ---- a tile: only the six fields -------------------------------------- */
{
  let fits = 0;
  const exits = [];
  const statuses = [];
  const grid = { cols: 20, rows: 5, write: () => {},
                 resize(cols, rows) { this.cols = cols; this.rows = rows; } };
  const tile = TermView.create({
    term: () => grid,
    fit: () => { fits += 1; },
    onExit: (by, detail) => exits.push({ by, ...(detail || {}) }),
    focused: () => true,
    status: (s) => statuses.push(s),
    owns: {},
  });
  tile.handleFrame({ type: "init", cols: 20, rows: 5, pid: 7, status: "idle", alt: false });
  tile.handleFrame({ type: "resize", cols: 30, rows: 8 });
  tile.handleFrame({ type: "exit", code: 0 });
  check("a tile needs nothing but the six fields",
        fits >= 2 && exits.length === 1 && exits[0].by === "exit"
          && statuses[0] === "idle" && grid.cols === 30,
        [fits, exits, statuses, grid.cols]);
  check("...and the view reads back what it was told",
        tile.alt === false && tile.mouse === false && tile.offset === 0);
}

/* ---- the caller's accessors are read at each frame -------------------- */
{
  let grid = { cols: 4, rows: 2, write: () => {} };
  grid.resize = function (cols, rows) { this.cols = cols; this.rows = rows; };
  const view = TermView.create({
    term: () => grid, fit: () => {}, onExit: () => {}, focused: () => true,
    status: () => {}, owns: {},
  });
  view.handleFrame({ type: "init", cols: 4, rows: 2, pid: 1, status: "idle" });
  grid = { cols: 9, rows: 3, write: () => {} };
  grid.resize = function (cols, rows) { this.cols = cols; this.rows = rows; };
  view.handleFrame({ type: "resize", cols: 12, rows: 4 });
  check("a grid replaced after the view was built is the one it uses",
        grid.cols === 12 && grid.rows === 4, [grid.cols, grid.rows]);
}

if (failures) {
  console.log(`${failures} term-view check(s) failed`);
  process.exit(1);
}
console.log("all term-view checks passed");
