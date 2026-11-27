/* Floating mode (claunch-xkw8o, claunch-arhf5): one pane floating means every
   pane floats, on a canvas the session itself is a window on.

   What has to hold:
     state    -- sessLayoutFor reads the mode, the open-window list and each
                 window's box (px from #main's right/bottom edges); junk falls
                 back field by field, and a single-pane layout remembered by
                 the older version still opens its pane.
     canvas   -- floating is not exclusive: two panes are up at once, each
                 opening its own window, and closing one leaves the rest.
                 Docking again is exclusive — one pane, in the column.
     session  -- the terminal is a window too: #terminal moves into
                 #term-session's body while floating and back into the column
                 when it ends, and its head carries the way out (`dock`).
     box      -- every window's box is clamped to #main, painted as the four
                 CSS variables the stylesheet reads, and a shrinking window
                 only pulls the painted boxes back in.
     drag     -- a window's head moves it, its grip sizes it, the head's own
                 controls are presses; one write lands at release. Pressing
                 any window raises it above the others.
     wiring   -- the stylesheet carries the layer, the windows, the grip and
                 the input line that stays below the canvas; the markup
                 carries the session's window. */
const assert = require("assert/strict");
const fs = require("fs");
const path = require("path");

/* term-fit.js (TermFit) is the page script the session terminal's size rules
   and grid recipe live in; app.js reads it as a page global, so it is put on
   this realm's global before any app.js code runs. */
new Function(require("fs").readFileSync(require("path").join(__dirname,
  "../../src/claude_launcher/web/static/term-fit.js"), "utf8"))();

const STATIC = path.join(__dirname, "../../src/claude_launcher/web/static");
const read = (f) => fs.readFileSync(path.join(STATIC, f), "utf8").replace(/\r\n/g, "\n");
const app = read("app.js");
// The pool the windows' registry, z band, budget and box clamping live in
// (claunch-canvas-implement-lntx1): the sandbox gets its own copy of it, the
// same way it gets a copy of app.js, so two builds do not share members.
const poolSrc = read("float-pool.js").replace(/^globalThis\.FloatPool = /m, "const FloatPool = ");
const css = read("style.css");
const html = read("index.html");
// The toolbar keeps its own order and glyph lists; the panel's toggle left
// both when it left the row (claunch-arhf5.1.2).
const toolbar = read("toolbar.js");
const frameSrc = read("split-frame.js");

function sliceTo(from, to) {
  const a = app.indexOf(from);
  const b = app.indexOf(to, a);
  if (a < 0 || b < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return app.slice(a, b);
}
function sliceLine(decl) {
  const start = app.indexOf(decl);
  if (start < 0) throw new Error("missing " + decl);
  return app.slice(start, app.indexOf("\n", start) + 1);
}
function sliceFn(name) {
  const start = app.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  let end = app.indexOf("{", app.indexOf(")", start));
  for (let depth = 0; ; end++) {
    if (app[end] === "{") depth++;
    else if (app[end] === "}" && !--depth) return app.slice(start, end + 1);
  }
}

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

/* The conversation pane's tab press: app.js hands the new mode to
   TalkPane.setMode and nothing else in this sandbox mounts it, so the calls
   are recorded here (setPaneMode's other half — the record rename — runs). */
const talkModes = [];
globalThis.TalkPane = { setMode: (m) => talkModes.push(m), unmount() {} };

/* ---- stub DOM ---------------------------------------------------------- */
const MAIN_BOX = { width: 900, height: 620, top: 40, left: 260, right: 1160, bottom: 660 };

/* `el` in this sandbox writes className, the markup fixture writes classList;
   either spelling is the same node's classes for the checks below. */
function hasClass(x, cls) {
  if (!x) return false;
  if (x.classList && x.classList.contains(cls)) return true;
  const name = typeof x.className === "string" ? x.className : "";
  return name.split(/\s+/).includes(cls);
}

function node(tag) {
  const n = {
    tag, attrs: {}, kids: [], text: "", classes: new Set(), handlers: {},
    title: "", captured: [], dataset: {}, parentNode: null, hidden: false, innerHTML: "",
    style: { vars: {}, zIndex: "", setProperty(k, v) { this.vars[k] = String(v); } },
    getBoundingClientRect: () => MAIN_BOX,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    appendChild(c) { c.parentNode = n; n.kids.push(c); return c; },
    append(...cs) { for (const c of cs) n.appendChild(c); },
    insertBefore(c, before) {
      c.parentNode = n;
      const at = n.kids.indexOf(before);
      if (at < 0) n.kids.push(c); else n.kids.splice(at, 0, c);
      return c;
    },
    removeChild(c) { n.kids = n.kids.filter((k) => k !== c); c.parentNode = null; return c; },
    replaceChildren(...cs) { n.kids = []; for (const c of cs) n.appendChild(c); },
    addEventListener(k, fn) { (n.handlers[k] ||= []).push(fn); },
    setPointerCapture(id) { n.captured.push(id); },
    fire(k, ev) { (n.handlers[k] || []).forEach((fn) => fn(ev || {})); },
  };
  n.classList = {
    add: (...cs) => cs.forEach((c) => n.classes.add(c)),
    remove: (...cs) => cs.forEach((c) => n.classes.delete(c)),
    toggle: (c, on) => (on ? n.classes.add(c) : n.classes.delete(c)),
    contains: (c) => n.classes.has(c),
  };
  // Just enough of a selector engine for the one lookup the page makes
  // (a transient window's body): a single class name.
  n.querySelector = (sel) => {
    const cls = String(sel || "").replace(/^\./, "");
    if (!cls || cls.includes(" ")) return null;
    let hit = null;
    const walk = (x) => {
      if (hit || !x) return;
      if (hasClass(x, cls)) { hit = x; return; }
      for (const k of x.kids || []) walk(k);
    };
    for (const k of n.kids || []) walk(k);
    return hit;
  };
  return n;
}

const prelude = `
let currentPage = "terminal";
let currentName = "s15";
// The HTML view names the session whose transcript is on screen
// (sessionLineOnPage reads it).
let transcriptName = null;
let transcriptMachine = null;
const splitPanes = new Map();
let splitGen = 0;
function paneFor(kind) { return splitPanes.get(kind) || null; }
function paneKinds() { return [...splitPanes.keys()]; }
function openSplit(name, kind, opts) {
  const win = !!(opts && opts.win);
  // A frame with a root and the controls the page calls on it: the real
  // floatFromDocked/dockFromFloat move this root between homes.
  const frame = { root: el("div", "split-frame"), setFloat() {}, setMax() {} };
  const rec = { kind, name, win, host: win ? ensureFloatWin(kind) : $("term-wf"),
                frame, body: null };
  splitPanes.set(kind, rec);
  calls.opened.push([name, kind, rec.win]);
  return rec;
}
function closeSplitKind(kind) {
  const rec = splitPanes.get(kind);
  if (!rec) return;
  splitPanes.delete(kind);
  calls.closed.push(kind);
  if (rec.win) dropFloatWin(kind);
}
function closeSplit() { for (const kind of paneKinds()) closeSplitKind(kind); }
function applySplitRatio(r) { calls.ratios.push(r); }
// The session head's own size changes are the observer's business (its title
// and pills settle after the first paint); the recorded callback is fired by
// the checks below.
const resizeObservers = [];
const ResizeObserver = class {
  constructor(cb) { this.cb = cb; resizeObservers.push(this); }
  observe() {} disconnect() {}
};
function isOperatorSession() { return false; }
function operatorQa() { return false; }
function threadsNews() { return false; }
function markThreadsSeen() {}
function threadNoticeClear() {}
function applyTalkRows() {}
// The click's own destination (threadNoticeOpen reads both): the notice block
// is the subject here only through its last line, so the page's other modules
// are stubs.
globalThis.ThreadsPane = { focus(session, tid) { focusCalls.push([session, tid]); } };
const focusCalls = [];
let openedSession = "";
function openSession(name) { openedSession = name; }
// The two windows a click opens (claunch-az237.22): the bead page is read
// through api() and drawn with the page's own pane, so both are recorded here
// and the checks below read what the window asked for.
const beadApi = [];
const api = async (path) => {
  beadApi.push(path);
  return { ok: true, json: async () => ({ issue: { id: "b1", title: "one" } }) };
};
const beadPanes = [];
function beadsDetailPane(id, detail, opts) {
  beadPanes.push([id, detail, opts]);
  return el("div", "beads-detail");
}
`;
const expose = `
Object.assign(exports, {
  winBox, paintWinBox, clampFloatWins, writeWinBox, raiseFloatWin, winShows,
  sessLayoutFor, setSessLayout, syncSplitPane, toggleSplitPane, splitAfterPress,
  floatPanesAfterPress, showPaneChoice, setPaneMode,
  frontFloatPane, floatWindowKind, threadNoticeOpen,
  noticeFocus: () => focusCalls.slice(),
  noticeTarget: () => openedSession,
  // A function, not a getter: Object.assign copies the value a getter gives
  // once, so a getter here would freeze the null it had at expose time and
  // every check of it would read that instead of the live request. (No
  // backticks in this comment: the block it sits in is a template literal.)
  floatFrontWanted: () => floatFrontWanted,
  openSessionWindow, closeSessionWindow, openSplit, closeSplitKind, closeSplit,
  openBeadFloat, openReportFloat, dropTransientFloat, closeTransientFloats,
  transientFloatKeys, followBeadLinkInFloat,
  beadApi: () => beadApi.slice(), beadPanes: () => beadPanes.slice(),
  paneFor, paneKinds, splitPanes, pool: FloatPool,
  resizeObservers, paintFloatTop,
  floatPanes: () => [...splitPanes.keys()],
  setName: (n) => { currentName = n; },
  setPage: (p) => { currentPage = p; },
  setTranscript: (n) => { transcriptName = n; },
});`;

function build(o = {}) {
  const store = new Map();
  if (o.stored !== undefined) store.set("claunch_sesslayout:/", JSON.stringify(o.stored));
  const storage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
  };
  const nodes = {};
  for (const id of ["main", "term-split", "term-wf", "term-session", "term-session-body",
                    "term-session-dock", "term-header", "terminal", "term-composer",
                    "term-splitbtn", "term-simsbtn", "term-categorybtn", "term-chartbtn",
                    "term-rebrief", "term-qabtn", "term-threadsbtn", "term-clibtn",
                    "term-vmbtn", "term-wrapupbtn", "term-planbtn", "term-subprocbtn"]) {
    nodes[id] = node(id);
  }
  // The session's input line under the column: a window's default corner
  // stands on its top edge (floatFloor). "hidden" is the page without one.
  const shelf = o.shelf === "hidden"
    ? { top: MAIN_BOX.bottom, bottom: MAIN_BOX.bottom, height: 0, left: MAIN_BOX.left, right: MAIN_BOX.right, width: MAIN_BOX.width }
    : { top: 560, bottom: 660, height: 100, left: MAIN_BOX.left, right: MAIN_BOX.right, width: MAIN_BOX.width };
  nodes["term-composer"].getBoundingClientRect = () => shelf;
  // The session head above the column: once the terminal has moved into its
  // own window, this is what the canvas top is measured from (floatCanvasTop).
  nodes["term-header"].getBoundingClientRect = () =>
    ({ top: 40, bottom: 120, height: 80, left: MAIN_BOX.left, right: MAIN_BOX.right, width: MAIN_BOX.width });
  // The markup's hidden classes: the bar, the pane slot and the session's
  // window come up only when the layout asks for them.
  for (const id of ["term-split", "term-wf", "term-session"]) nodes[id].classList.add("hidden");
  nodes["term-session"].dataset.kind = "session";
  // The terminal starts in the column, as the markup has it, in the box the
  // docked column gives it (the session window's default comes from it).
  nodes["main"].appendChild(nodes["term-split"]);
  nodes["main"].appendChild(nodes["term-wf"]);
  nodes["main"].appendChild(nodes["term-session"]);
  nodes["main"].appendChild(nodes["term-composer"]);
  nodes["main"].insertBefore(nodes["terminal"], nodes["term-split"]);
  nodes["terminal"].getBoundingClientRect = () =>
    ({ top: 120, bottom: 560, left: 260, right: 1160, width: 900, height: 440 });
  const body = node("body");
  const calls = { opened: [], closed: [], ratios: [], refits: 0, panels: 0 };
  const ctx = {};
  new Function(
    "exports", "$", "document", "BASE", "localStorage", "MOBILE_MQ", "refitSoon",
    "canFit",
    "refreshQaRail", "refreshThreadsRail", "refreshPlanRail", "calls", "el",
    poolSrc +
    prelude +
    sliceTo("const SESSLAYOUT_KEY =", "/* Bind the terminal to a session") +
    sliceLine("let splitWasCanvas") +
    sliceFn("isTalkPane") +
    sliceFn("talkShows") +
    sliceFn("winShows") +
    sliceFn("sessionLineOnPage") +
    sliceFn("syncSplitPane") +
    sliceFn("splitAfterPress") +
    sliceFn("floatPanesAfterPress") +
    // The click a thread notice makes (claunch-ozwp0): the page's own
    // destination for it, so a change to what the click asks for is measured
    // here rather than only in the helper it calls.
    sliceFn("threadNoticeOpen") +
    sliceFn("toggleSplitPane") +
    sliceFn("showPaneChoice") +
    sliceFn("setPaneMode") +
    sliceTo("/* ---- floating windows (claunch-xkw8o, claunch-arhf5) ----",
            "/* ------------------------------------------------------------------ */\n/* the rail's width") +
    // The two windows a click opens (claunch-az237.22) live in the beads
    // section, after the rail's drawing; their machinery is the canvas's, so
    // it is measured here with the rest of it.
    sliceFn("beadsPanelFloats") +
    sliceTo("const BEAD_FLOAT = ", "/* The panel's one write") +
    expose
  )(ctx, (id) => nodes[id], { body }, "/", storage,
    { matches: !!o.narrow }, () => calls.refits++,
    // No grid in this stub: the refit these checks assert is wired (the calls
    // it makes) is measured for real in floatrefit_browser.cjs.
    () => false,
    () => calls.panels++, () => calls.panels++, () => calls.panels++, calls,
    (tag, cls, text) => {
      const n = node(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    });
  return { ctx, nodes, body, store, calls };
}

/* --- the remembered state ------------------------------------------------ */
{
  const w = build({});
  const lay = w.ctx.sessLayoutFor("never-seen");
  check("a session nobody has floated is docked", lay.float === false, lay.float);
  check("...with no windows and no boxes of its own",
        lay.floatPanes.length === 0 && lay.floats.run.w === null
        && lay.termRect.right === null, lay);
}
{
  const w = build({ stored: { s15: { float: 1, floatPanes: ["run", "threads", "run", "bogus"],
                                     floats: { run: { w: "320", h: 210.4, right: 0, bottom: 18 } },
                                     termRect: { w: 700, h: 400, right: 12, bottom: 100 } } } });
  const lay = w.ctx.sessLayoutFor("s15");
  check("a truthy flag is the flag", lay.float === true);
  check("the open windows keep their order, drop repeats and unknown kinds",
        lay.floatPanes.join() === "run,threads", lay.floatPanes);
  check("px strings read as numbers, a fraction is a whole pixel",
        lay.floats.run.w === 320 && lay.floats.run.h === 210, lay.floats.run);
  check("zero is a real offset (the window against that edge)", lay.floats.run.right === 0);
  check("the session's own box is read too",
        lay.termRect.w === 700 && lay.termRect.bottom === 100, lay.termRect);
}
{
  // A layout remembered by the single-pane version: the flag, the pane and
  // the one box it had.
  const w = build({ stored: { s15: { split: true, pane: "threads", float: true,
                                     floatW: 400, floatH: 300, floatRight: 40, floatBottom: 30 } } });
  const lay = w.ctx.sessLayoutFor("s15");
  check("an older floating layout opens the pane it was showing",
        lay.floatPanes.join() === "threads", lay.floatPanes);
  check("...in the box that version remembered",
        lay.floats.threads.w === 400 && lay.floats.threads.bottom === 30, lay.floats.threads);
}
{
  // Junk must read as "not set", not as zero: a zero would pin the window to
  // the corner instead of letting the default follow the window.
  const w = build({ stored: { s15: { floats: { run: { w: "wide", h: -4, right: "12", bottom: true } } } } });
  const lay = w.ctx.sessLayoutFor("s15");
  check("a word is not a length", lay.floats.run.w === null, lay.floats.run.w);
  check("nor is a negative one", lay.floats.run.h === null, lay.floats.run.h);
  check("a numeric string is", lay.floats.run.right === 12, lay.floats.run.right);
  check("a boolean is not", lay.floats.run.bottom === null, lay.floats.run.bottom);
}

/* --- floating is not exclusive ------------------------------------------ */
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run", "threads"] } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  check("floating is marked on the page", w.body.classes.has("split-float"));
  check("...the canvas layer is up", !w.nodes["term-wf"].classes.has("hidden"));
  check("...the bar is gone (there is no boundary to drag)",
        w.nodes["term-split"].classes.has("hidden"));
  check("...and the mode is not the docked split", !w.body.classes.has("term-split"));
  check("both panes opened as windows, each on the session",
        w.calls.opened.length === 2 && w.calls.opened.every(([n, , win]) => n === "s15" && win),
        w.calls.opened);
  check("every open window's button reads pressed at once",
        w.nodes["term-splitbtn"].attrs["aria-pressed"] === "true"
        && w.nodes["term-threadsbtn"].attrs["aria-pressed"] === "true",
        ["run", w.nodes["term-splitbtn"].attrs["aria-pressed"]]);
  check("a pane that is not open reads off",
        w.nodes["term-simsbtn"].attrs["aria-pressed"] === "false");

  // Pressing a third button adds a window; the other two stay.
  w.ctx.toggleSplitPane("sims");
  w.ctx.syncSplitPane();
  check("a third pane joins the canvas",
        w.ctx.sessLayoutFor("s15").floatPanes.join() === "run,threads,sims",
        w.ctx.sessLayoutFor("s15").floatPanes);
  check("...and its window is opened",
        w.ctx.paneFor("sims") && w.ctx.paneFor("sims").win);
  // Pressing a lit button closes only its window.
  w.ctx.toggleSplitPane("threads");
  w.ctx.syncSplitPane();
  check("closing one window leaves the others up",
        w.ctx.sessLayoutFor("s15").floatPanes.join() === "run,sims"
        && w.calls.closed.includes("threads") && !w.calls.closed.includes("run"),
        w.calls.closed);
  check("...and the page stays floating",
        w.body.classes.has("split-float") && w.ctx.paneFor("run"));

  // Closing the last pane keeps the session's window — the canvas remains.
  w.ctx.toggleSplitPane("run");
  w.ctx.toggleSplitPane("sims");
  w.ctx.syncSplitPane();
  check("with no panes left the session still floats",
        w.ctx.sessLayoutFor("s15").float === true
        && w.ctx.sessLayoutFor("s15").floatPanes.length === 0
        && !w.nodes["term-session"].classes.has("hidden"));
}

/* --- docking again is exclusive ----------------------------------------- */
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run", "sims"] } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  w.ctx.setSessLayout("s15", { float: false, floatPanes: [], split: true, pane: "run" });
  check("docking ends the mode", !w.body.classes.has("split-float"));
  check("...the session window goes away", w.nodes["term-session"].classes.has("hidden"));
  check("...and the terminal is back in the column, above the bar",
        w.nodes["terminal"].parentNode === w.nodes["main"]
        && w.nodes["main"].kids.indexOf(w.nodes["terminal"])
           < w.nodes["main"].kids.indexOf(w.nodes["term-split"]));
  check("...with exactly one pane open, in the column",
        w.ctx.splitPanes.size === 1 && !w.ctx.paneFor("run").win, w.ctx.paneKinds());
  check("...and its button pressed alone",
        w.nodes["term-splitbtn"].attrs["aria-pressed"] === "true"
        && w.nodes["term-simsbtn"].attrs["aria-pressed"] === "false");
}
{
  // The box on a pane's head unchecked is the way out: the pane docks and
  // the rest of the windows close.
  const w = build({ stored: { s15: { float: true, floatPanes: ["run", "sims"] } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  w.ctx.setSessLayout("s15", { float: false, floatPanes: [], split: true, pane: "sims" });
  check("unchecking on a window docks that pane",
        w.ctx.splitPanes.size === 1 && w.ctx.paneFor("sims") && !w.ctx.paneFor("sims").win);
}

/* --- the session is a window too ---------------------------------------- */
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"] } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  check("floating moves the terminal into the session's window",
        w.nodes["terminal"].parentNode === w.nodes["term-session-body"]);
  check("...and the window is up", !w.nodes["term-session"].classes.has("hidden"));
  check("...painted where the stylesheet reads it",
        w.nodes["term-session"].style.vars["--float-w"] != null
        && w.nodes["term-session"].style.vars["--float-bottom"] === "100px",
        w.nodes["term-session"].style.vars);
  check("...in the box the docked terminal had",
        w.nodes["term-session"].style.vars["--float-w"] === "876px"
        && w.nodes["term-session"].style.vars["--float-h"] === "440px",
        w.nodes["term-session"].style.vars);
  const sessionVars = { ...w.nodes["term-session"].style.vars };
  w.ctx.toggleSplitPane("sims");
  w.ctx.syncSplitPane();
  check("opening another pane does not move or resize the session's window",
        w.nodes["term-session"].style.vars["--float-w"] === sessionVars["--float-w"]
        && w.nodes["term-session"].style.vars["--float-h"] === sessionVars["--float-h"]
        && w.nodes["term-session"].style.vars["--float-right"] === sessionVars["--float-right"]
        && w.nodes["term-session"].style.vars["--float-bottom"] === sessionVars["--float-bottom"],
        { before: sessionVars, after: w.nodes["term-session"].style.vars });
  check("...because the box it opened in is remembered",
        w.ctx.sessLayoutFor("s15").termRect.h === 440,
        w.ctx.sessLayoutFor("s15").termRect);
  w.ctx.toggleSplitPane("sims");
  // Docking puts the terminal back where the markup had it.
  w.ctx.setSessLayout("s15", { float: false, floatPanes: [], split: false });
  check("docking returns the terminal to the column",
        w.nodes["terminal"].parentNode === w.nodes["main"]
        && w.nodes["main"].kids.indexOf(w.nodes["terminal"])
           < w.nodes["main"].kids.indexOf(w.nodes["term-split"]));
  check("...and hides the window", w.nodes["term-session"].classes.has("hidden"));
}
{
  // A remembered box that had to be tightened to fit this viewport is only
  // painted that way: writing the fit back would make the shrink permanent,
  // and the reader's box is what the window returns to on a wider screen.
  const w = build({ stored: { s15: { float: true, floatPanes: [],
                                     termRect: { w: 3000, h: 2000, right: 12, bottom: 100 } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  check("a saved box is painted as it fits, never rewritten to the fit",
        parseInt(w.nodes["term-session"].style.vars["--float-w"], 10)
          === MAIN_BOX.width - 24
        && w.ctx.sessLayoutFor("s15").termRect.w === 3000,
        { painted: w.nodes["term-session"].style.vars["--float-w"],
          saved: w.ctx.sessLayoutFor("s15").termRect });
}
{
  // Below the breakpoint nothing floats; the choice is kept for when the
  // screen comes back.
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"] } }, narrow: true });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  check("a narrow window keeps every pane down and unfloated",
        w.nodes["term-wf"].classes.has("hidden") && !w.body.classes.has("split-float")
        && w.ctx.splitPanes.size === 0);
  check("...while the buttons still tell the truth about the choice",
        w.nodes["term-splitbtn"].attrs["aria-pressed"] === "true");
}
{
  // On the session's HTML view there is no terminal to put in a window: the
  // panes float over the transcript page and the terminal stays home.
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"] } } });
  w.ctx.setName("s15");
  w.ctx.setPage("log");
  w.ctx.setTranscript("s15");
  w.ctx.syncSplitPane();
  check("the session's window stays down on the HTML view",
        w.nodes["term-session"].classes.has("hidden")
        && w.nodes["terminal"].parentNode === w.nodes["main"]);
  check("...while the pane windows are up over it",
        w.body.classes.has("split-float") && w.ctx.paneFor("run"),
        { float: w.body.classes.has("split-float"), kinds: w.ctx.paneKinds() });
}

/* --- the boxes: defaults, minimums, staying inside #main ---------------- */
{
  const w = build({});
  const box = w.ctx.winBox("s15", "run");
  check("a pane's default is about the share the docked pane would have taken",
        box.w === Math.round(MAIN_BOX.width * 0.55)
        && box.h === Math.round(MAIN_BOX.height * 0.5), box);
  check("...sitting against the right edge",
        box.right === 12, box.right);
  check("...and its bottom stands on the session's input line, not clear of it",
        box.bottom === MAIN_BOX.bottom - 560, box.bottom);
}
{
  const w = build({ stored: { s15: { floatPanes: ["run", "sims", "threads"] } } });
  const first = w.ctx.winBox("s15", "run");
  const second = w.ctx.winBox("s15", "sims");
  const third = w.ctx.winBox("s15", "threads");
  check("each further window opens offset, so the one under it shows its head",
        second.right > first.right && third.right > second.right
        && second.bottom > first.bottom, [first, second, third].map((b) => [b.right, b.bottom]));
  check("...and the offset is capped so a long list stays on the canvas",
        third.right <= 12 + 28 * 4, third.right);
}
{
  // A page with no session input line has nothing to clear.
  const w = build({ shelf: "hidden" });
  const box = w.ctx.winBox("s15", "run");
  check("without an input line the corner keeps only its margin",
        box.bottom === 12, box.bottom);
}
{
  const w = build({ stored: { s15: { floats: { run: { w: 40, h: 10 } } } } });
  const box = w.ctx.winBox("s15", "run");
  check("a box below the minimum grows to it", box.w === 260 && box.h === 160, box);
}
{
  const w = build({ stored: { s15: { floats: { run: { w: 5000, h: 5000, right: 5000, bottom: 5000 } },
                                     termRect: { w: 5000, h: 5000, right: 5000, bottom: 5000 } } } });
  const box = w.ctx.winBox("s15", "run");
  const term = w.ctx.winBox("s15", "session");
  check("a box bigger than #main is cut to it",
        box.w <= MAIN_BOX.width && box.h <= MAIN_BOX.height, box);
  check("...and an offset that would push it out is pulled back in",
        box.right <= Math.max(0, MAIN_BOX.width - box.w)
        && box.bottom <= Math.max(0, MAIN_BOX.height - box.h), box);
  check("the session's window is clamped the same way",
        term.w <= MAIN_BOX.width && term.right <= Math.max(0, MAIN_BOX.width - term.w), term);
}
{
  // The painted boxes are clamped; the remembered numbers are not rewritten,
  // so a window comes back where it was when the window grows again.
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"],
                                     floats: { run: { w: 8000, right: 8000 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const host = w.ctx.paneFor("run").host;
  const style = host.style.vars;
  check("the painted box is clamped to the window",
        parseInt(style["--float-w"], 10) <= MAIN_BOX.width - 24, style);
  check("...while what is remembered stays as written",
        w.ctx.sessLayoutFor("s15").floats.run.w === 8000
        && w.ctx.sessLayoutFor("s15").floats.run.right === 8000);
  w.ctx.clampFloatWins();
  check("clamping again is idempotent", host.style.vars["--float-w"] === style["--float-w"]);
}
{
  // The canvas starts under the session's head; a remembered box taller than
  // what is left of the column is cut to the canvas rather than drawn over
  // the head (the buttons above it are how the reader closes these windows).
  const w = build({ stored: { s15: { termRect: { w: 900, h: 6000, right: 0, bottom: 0 } } } });
  const box = w.ctx.winBox("s15", "session");
  check("a box taller than the canvas is cut to it",
        box.h === MAIN_BOX.height - 80 - 12, box.h);
  check("...so no window's top edge is above the canvas top",
        MAIN_BOX.height - box.bottom - box.h >= 80,
        { top_edge: MAIN_BOX.height - box.bottom - box.h });
  check("...and the canvas top is the session head's bottom",
        box.top === 120 - MAIN_BOX.top, box.top);
}
{
  // A box parked at the canvas top on a taller viewport keeps a large
  // `bottom` offset; on the shorter one that number alone would carry the
  // window up over the session head, so the canvas bounds the offset too.
  const w = build({ stored: { s15: { floatPanes: ["run"],
                                     floats: { run: { w: 400, h: 160, right: 40, bottom: 600 } } } } });
  const box = w.ctx.winBox("s15", "run");
  check("a box parked at the canvas top stays under it on a shorter viewport",
        MAIN_BOX.height - box.bottom - box.h === 80, box);
  check("...by moving the offset out of the head, not by squeezing the window",
        box.h === 160 && box.bottom === 380, box);
}
{
  const w = build({ stored: { s15: { floatPanes: ["run"],
                                     termRect: { w: 700, h: 160, right: 12, bottom: 600 } } } });
  const box = w.ctx.winBox("s15", "session");
  check("the session's window is bounded the same way",
        MAIN_BOX.height - box.bottom - box.h >= 80, box);
}
{
  // The head grows after the first paint (its title, its timer pills): the
  // canvas follows it, and the windows already up are cut again.
  const w = build({ stored: { s15: { float: true, floatPanes: [],
                                     termRect: { w: 700, h: 440, right: 12, bottom: 100 } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  check("the head's size is watched", w.ctx.resizeObservers.length, 1);
  const before = w.nodes["term-session"].style.vars["--float-h"];
  w.nodes["term-header"].getBoundingClientRect = () =>
    ({ top: 40, bottom: 160, height: 120, left: MAIN_BOX.left, right: MAIN_BOX.right, width: MAIN_BOX.width });
  w.ctx.resizeObservers[0].cb();
  check("a taller head moves the canvas top down",
        w.nodes["main"].style.vars["--float-top"] === "120px",
        w.nodes["main"].style.vars);
  check("...and the session's window is cut to what is left of the column",
        before === "440px" && w.nodes["term-session"].style.vars["--float-h"] === "400px",
        { before, after: w.nodes["term-session"].style.vars["--float-h"] });
}

/* --- several panes at once, and what a press may not take down ---------- */
{
  // A conversation button over the "both" window takes its own column down;
  // the windows that are neither talk windows stay up (claunch-arhf5 review).
  const w = build({});
  check("a conversation press on 'both' leaves the other windows up",
        w.ctx.floatPanesAfterPress({ floatPanes: ["run", "both"] }, "qa"),
        ["run", "threads"]);
  check("...the same from the threads side",
        w.ctx.floatPanesAfterPress({ floatPanes: ["both"] }, "threads"), ["qa"]);
  check("a press on a window's own kind still closes only that window",
        w.ctx.floatPanesAfterPress({ floatPanes: ["run", "sims"] }, "run"), ["sims"]);
}
{
  // A plan, a wrap-up or a new question opens its pane beside what is up:
  // the "both" window shows the conversation, so it does not already show
  // them (the docked path skipped these requests outright).
  const w = build({ stored: { s15: { split: true, pane: "both" } } });
  w.ctx.showPaneChoice("s15", "plan");
  check("a plan over an open conversation pane opens the plan",
        w.ctx.sessLayoutFor("s15").pane, "plan");
}
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["qa"] } } });
  w.ctx.showPaneChoice("s15", "wrapup");
  check("floating, a wrap-up request is a window of its own",
        w.ctx.sessLayoutFor("s15").floatPanes, ["qa", "wrapup"]);
  w.ctx.showPaneChoice("s15", "threads");
  check("...while a conversation request still merges into the talk window",
        w.ctx.sessLayoutFor("s15").floatPanes, ["both", "wrapup"]);
}

/* --- the conversation window's tabs rename its window with it ----------- */
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run", "both"],
                                     floats: { both: { w: 420, h: 300, right: 40, bottom: 30 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const host = w.ctx.paneFor("both").host;
  w.ctx.setPaneMode("s15", "both", "qa");
  check("the record moves to the new kind", !w.ctx.paneFor("both") && !!w.ctx.paneFor("qa"));
  check("...with its window, still on the canvas",
        w.ctx.paneFor("qa").host === host
        && w.nodes["term-wf"].kids.includes(host));
  check("...and the window's own key, which its box and its × are looked up by",
        host.dataset.kind === "qa" && w.ctx.pool.node("qa") === host
        && !w.ctx.pool.member("both"),
        { kind: host.dataset.kind, keys: w.ctx.pool.keys() });
  check("the box the reader had moves with it, so the window does not jump",
        w.ctx.winBox("s15", "qa").w === 420
        && w.ctx.sessLayoutFor("s15").floats.qa.w === 420,
        w.ctx.winBox("s15", "qa"));
  // A second tab press carries the record's kind, not the kind it opened as.
  const rec = w.ctx.paneFor("qa");
  w.ctx.setPaneMode("s15", rec.kind, "threads");
  check("a second tab press renames the same window again",
        !w.ctx.paneFor("qa") && w.ctx.paneFor("threads").host === host
        && host.dataset.kind === "threads"
        && w.ctx.sessLayoutFor("s15").floatPanes.includes("threads"),
        { kinds: w.ctx.paneKinds(), panes: w.ctx.sessLayoutFor("s15").floatPanes });
  check("...and the pane itself is told, not reopened", talkModes.slice(-2), ["qa", "threads"]);
  w.ctx.closeSplitKind("threads");
  check("× takes the window off the canvas, leaving no empty host",
        !w.nodes["term-wf"].kids.includes(host)
        && !w.ctx.pool.nodes().includes(host),
        w.ctx.pool.keys());
}

/* --- the session window's way out leaves a pane, as the others do ------- */
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run", "sims"] } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  w.nodes["term-session-dock"].fire("click");
  const lay = w.ctx.sessLayoutFor("s15");
  check("docking the session window returns to one docked pane, not none",
        lay.float === false && lay.floatPanes.length === 0
        && lay.split === true && lay.pane === "run", lay);
  check("...the one the canvas was entered from",
        !!w.ctx.paneFor("run") && w.ctx.paneFor("run").win === false);
}
{
  // With nothing but the session up there is no pane to bring back.
  const w = build({ stored: { s15: { float: true, floatPanes: [] } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  w.nodes["term-session-dock"].fire("click");
  const lay = w.ctx.sessLayoutFor("s15");
  check("with no windows up the terminal alone is the exclusive state",
        lay.float === false && lay.split === false && lay.floatPanes.length === 0, lay);
}

/* --- the drags ----------------------------------------------------------- */
function ev(target, x, y, id = 1) {
  return { target, clientX: x, clientY: y, pointerId: id, preventDefault() {} };
}
/* An event target inside `win`: it answers the selectors the drag code asks
   closest() with exactly the way the marked-up element would. `part` is
   "head" (a drag), "grip" (a size), a control tag (a press), or null (the
   window's body). */
function inWin(win, part) {
  return {
    closest(sel) {
      if (sel === ".float-win") return win;
      if (sel === ".split-frame-grip") return part === "grip" ? { part } : null;
      if (sel === ".split-frame-head, .float-win-head") {
        return part === "head" || part === "float-win-head" ? { part } : null;
      }
      if (sel === "button, input, label, select, a") {
        return ["button", "input", "label", "select", "a"].includes(part) ? { part } : null;
      }
      return null;
    },
  };
}

{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run", "sims"],
                                     floats: { run: { w: 400, h: 300, right: 40, bottom: 30 },
                                               sims: { w: 400, h: 300, right: 80, bottom: 60 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const runHost = w.ctx.paneFor("run").host;
  const simsHost = w.ctx.paneFor("sims").host;
  const before = Number(runHost.style.zIndex);
  check("windows are stacked", Number.isFinite(before) && Number(simsHost.style.zIndex) > before,
        [runHost.style.zIndex, simsHost.style.zIndex]);
  // A press on the window underneath raises it above the one on top.
  const main = w.nodes["main"];
  const t = inWin(runHost, "head");
  main.fire("pointerdown", ev(t, 500, 400));
  check("pressing a window raises it above the others",
        Number(runHost.style.zIndex) > Number(simsHost.style.zIndex),
        [runHost.style.zIndex, simsHost.style.zIndex]);
  check("...and the head drag is captured on that window",
        runHost.captured.length === 1 && runHost.classes.has("float-dragging"));
  main.fire("pointermove", ev(t, 450, 380));
  check("moving right/down takes that much off the edge offsets",
        runHost.style.vars["--float-right"] === "90px"
        && runHost.style.vars["--float-bottom"] === "50px", runHost.style.vars);
  main.fire("pointerup", ev(t, 450, 380));
  const lay = w.ctx.sessLayoutFor("s15");
  check("the move is written once, at release, under that window's kind",
        lay.floats.run.right === 90 && lay.floats.run.bottom === 50
        && lay.floats.run.w === 400 && lay.floats.run.h === 300
        && lay.floats.sims.right === 80, lay.floats);
  check("...and the drag is over", !runHost.classes.has("float-dragging"));
  // A burst of moves lands on the last delta, not their sum.
  main.fire("pointerdown", ev(t, 500, 400));
  main.fire("pointermove", ev(t, 480, 390));
  main.fire("pointermove", ev(t, 450, 380));
  main.fire("pointerup", ev(t, 450, 380));
  check("a burst of moves lands on the last delta, not their sum",
        w.ctx.sessLayoutFor("s15").floats.run.right === 140,
        w.ctx.sessLayoutFor("s15").floats.run.right);
}

/* --- a notice asks for a window, in front (claunch-ozwp0) ----------------- */
/* Clicking a thread notification opens the session with its threads pane up.
   On a canvas that pane is a window, and the click has to reach the window:
   opening it when it is down, and raising it above the others when it is up.
   The request outlives the call, because the window can only be raised once
   the session it belongs to is the one on screen. */
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"],
                                     floats: { run: { w: 400, h: 300, right: 40, bottom: 30 },
                                               threads: { w: 400, h: 300, right: 80, bottom: 60 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const runHost = w.ctx.paneFor("run").host;
  check("the request is answered only on a canvas",
        w.ctx.frontFloatPane("s15", "threads") === true);
  const lay = w.ctx.sessLayoutFor("s15");
  check("a window that was down comes up", lay.floatPanes.includes("threads"), lay.floatPanes);
  check("...not taking the ones already up down with it", lay.floatPanes.includes("run"), lay.floatPanes);
  const threadHost = w.ctx.paneFor("threads").host;
  check("...and it is drawn in front of them",
        Number(threadHost.style.zIndex) > Number(runHost.style.zIndex),
        [threadHost.style.zIndex, runHost.style.zIndex]);
  check("the request is spent once it lands", w.ctx.floatFrontWanted() === null,
        w.ctx.floatFrontWanted());
}
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run", "threads"],
                                     floats: { run: { w: 400, h: 300, right: 40, bottom: 30 },
                                               threads: { w: 400, h: 300, right: 80, bottom: 60 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const runHost = w.ctx.paneFor("run").host;
  const threadHost = w.ctx.paneFor("threads").host;
  // A press on the run window is the reader using it: the thread window is
  // now behind, which is the case the notice's click has to undo.
  w.nodes["main"].fire("pointerdown", ev(inWin(runHost, "head"), 500, 400));
  check("the case starts with another window in front",
        Number(runHost.style.zIndex) > Number(threadHost.style.zIndex),
        [runHost.style.zIndex, threadHost.style.zIndex]);
  check("a window already up is raised, not reopened",
        w.ctx.frontFloatPane("s15", "threads") === true
        && w.ctx.sessLayoutFor("s15").floatPanes.join() === "run,threads",
        w.ctx.sessLayoutFor("s15").floatPanes);
  check("...above the window that was in front",
        Number(threadHost.style.zIndex) > Number(runHost.style.zIndex),
        [threadHost.style.zIndex, runHost.style.zIndex]);
}
{
  const w = build({ stored: { s15: { split: true, pane: "run" } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  check("docked, the pane is a column and the request is refused",
        w.ctx.frontFloatPane("s15", "threads") === false);
  check("...leaving the docked layout for the caller to write",
        w.ctx.sessLayoutFor("s15").pane === "run"
        && w.ctx.sessLayoutFor("s15").floatPanes.length === 0,
        w.ctx.sessLayoutFor("s15"));
}
{
  // The click's session is not always the one on screen: a notice about a
  // session the reader is not looking at navigates first and reconciles
  // after. The window is only up once that reconcile has run, so the raise
  // has to survive until then — this is what the request is kept for.
  const w = build({ stored: { s16: { float: true, floatPanes: ["run"],
                                     floats: { run: { w: 400, h: 300, right: 40, bottom: 30 },
                                               threads: { w: 400, h: 300, right: 80, bottom: 60 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  check("a request for another session's window is kept",
        w.ctx.frontFloatPane("s16", "threads") === true
        && w.ctx.floatFrontWanted() && w.ctx.floatFrontWanted().session === "s16",
        w.ctx.floatFrontWanted());
  // The reader arrives on s16: the canvas reconciles for it.
  w.ctx.setName("s16");
  w.ctx.syncSplitPane();
  const runHost = w.ctx.paneFor("run").host;
  const threadHost = w.ctx.paneFor("threads").host;
  check("...and lands when that session is the one on screen",
        w.ctx.sessLayoutFor("s16").floatPanes.includes("threads")
        && Number(threadHost.style.zIndex) > Number(runHost.style.zIndex),
        { panes: w.ctx.sessLayoutFor("s16").floatPanes,
          z: [threadHost.style.zIndex, runHost.style.zIndex] });
  check("...spending it there", w.ctx.floatFrontWanted() === null, w.ctx.floatFrontWanted());
}
{
  // The click itself, end to end: a thread notice on a floating session asks
  // for the threads window, and the reader lands on the session with it.
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"],
                                     floats: { run: { w: 400, h: 300, right: 40, bottom: 30 },
                                               threads: { w: 400, h: 300, right: 80, bottom: 60 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const runHost = w.ctx.paneFor("run").host;
  w.ctx.threadNoticeOpen("s15", "th-a");
  const lay = w.ctx.sessLayoutFor("s15");
  check("the notice's click asks for the threads window", lay.floatPanes.includes("threads"),
        lay.floatPanes);
  check("...opens the session it is about", w.ctx.noticeTarget() === "s15",
        w.ctx.noticeTarget());
  check("...and puts that thread on the pane", w.ctx.noticeFocus().length === 1
        && w.ctx.noticeFocus()[0].join() === "s15,th-a", w.ctx.noticeFocus());
  const threadRec = w.ctx.paneFor("threads");
  check("...with the window in front of the one that was up",
        !!threadRec && threadRec.win
        && Number(threadRec.host.style.zIndex) > Number(runHost.style.zIndex),
        threadRec ? [threadRec.host.style.zIndex, runHost.style.zIndex] : "no threads window");
}
{
  // A thread notice for a session the reader is not on: the split the click
  // writes must not be what the click relies on for a floating session, and
  // the window comes up when the reader arrives.
  const w = build({ stored: { s16: { float: true, floatPanes: ["run"] } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  w.ctx.threadNoticeOpen("s16", "th-b");
  check("a notice about another floating session still asks for its window",
        w.ctx.sessLayoutFor("s16").floatPanes.includes("threads"),
        w.ctx.sessLayoutFor("s16"));
  w.ctx.setName("s16");
  w.ctx.syncSplitPane();
  const laterThread = w.ctx.paneFor("threads");
  const laterRun = w.ctx.paneFor("run");
  check("...which is in front by the time the reader is there",
        !!laterThread && !!laterRun
        && Number(laterThread.host.style.zIndex) > Number(laterRun.host.style.zIndex),
        laterThread && laterRun
          ? [laterThread.host.style.zIndex, laterRun.host.style.zIndex]
          : "a window is missing");
}
{
  // Docked, the click keeps writing the split it always wrote: a floating
  // request would be refused, and the column is the pane's home there.
  const w = build({ stored: { s15: { split: true, pane: "qa" } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  w.ctx.threadNoticeOpen("s15", "th-a");
  const lay = w.ctx.sessLayoutFor("s15");
  check("a docked notice opens the threads beside the questions",
        lay.split === true && lay.pane === "both", lay);
  check("...and stays docked", lay.floatPanes.length === 0, lay.floatPanes);
}
{
  // The two conversation columns are one window: a notice about the threads
  // asks for the window that shows them, whether it shows one column or both.
  const w = build({});
  const panes = ["run", "both"];
  check("a request for threads resolves to the window showing them",
        w.ctx.floatWindowKind(panes, "threads") === "both"
        && w.ctx.floatWindowKind(["run", "threads"], "threads") === "threads"
        && w.ctx.floatWindowKind(panes, "qa") === "both"
        && w.ctx.floatWindowKind(["run"], "threads") === null);
}
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"],
                                     floats: { run: { w: 400, h: 300, right: 40, bottom: 30 } } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const host = w.ctx.paneFor("run").host;
  const main = w.nodes["main"];
  const gripTarget = inWin(host, "grip");
  main.fire("pointerdown", ev(gripTarget, 800, 600));
  main.fire("pointermove", ev(gripTarget, 810, 610));
  main.fire("pointermove", ev(gripTarget, 830, 620));
  main.fire("pointerup", ev(gripTarget, 830, 620));
  const lay = w.ctx.sessLayoutFor("s15");
  // The grip sits on the bottom-right corner, so that is the corner the hand
  // moves and the left/top edges hold still (claunch-ymx0c). The box is
  // placed by right/bottom offsets, so holding the left/top still means
  // shrinking those offsets by exactly what the width/height gained. left/top
  // are derived here from #main and the box, the way the stylesheet places it.
  const leftOf = (b) => MAIN_BOX.width - b.right - b.w;
  const topOf = (b) => MAIN_BOX.height - b.bottom - b.h;
  check("the grip sizes the window from its corner",
        lay.floats.run.w === 430 && lay.floats.run.h === 320, lay.floats.run);
  check("...holding the opposite corner still",
        leftOf(lay.floats.run) === 460 && topOf(lay.floats.run) === 290,
        { left: leftOf(lay.floats.run), top: topOf(lay.floats.run) });
}
{
  // The session's grip grows the window from its bottom-right corner while
  // the opposite corner holds still (claunch-ymx0c), so the top edge cannot
  // move towards the session head however far the hand drags.
  const w = build({ stored: { s15: { float: true, floatPanes: [],
                                     termRect: { w: 600, h: 200, right: 12, bottom: 100 } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const main = w.nodes["main"];
  const grip = inWin(w.nodes["term-session"], "grip");
  main.fire("pointerdown", ev(grip, 800, 600));
  main.fire("pointermove", ev(grip, 890, 1400));
  main.fire("pointerup", ev(grip, 890, 1400));
  const term = w.ctx.sessLayoutFor("s15").termRect;
  check("sizing the session's window grows it and keeps its top edge still",
        term.h === 300 && term.bottom === 0, term);
  check("...which is the top edge it started with, below the canvas top",
        MAIN_BOX.height - term.bottom - term.h === 320
        && MAIN_BOX.height - term.bottom - term.h > 80,
        MAIN_BOX.height - term.bottom - term.h);
}
{
  const w = build({ stored: { s15: { float: true, floatPanes: ["run"],
                                     termRect: { w: 600, h: 400, right: 12, bottom: 100 } } } });
  w.ctx.setName("s15");
  w.ctx.syncSplitPane();
  const host = w.ctx.paneFor("run").host;
  const main = w.nodes["main"];
  // The frame head's own controls are presses, not drags of the window —
  // though they still raise it.
  for (const sel of ["button", "input", "label"]) {
    main.fire("pointerdown", ev(inWin(host, sel), 500, 400));
    check(`a press on the head's ${sel} is not a drag`, host.captured.length === 0);
  }
  // A press in the window's body is not a drag either.
  main.fire("pointerdown", ev(inWin(host, null), 500, 400));
  check("a press in the window's body is not a drag", host.captured.length === 0);
  // The session window's head drags and its box is written as its own.
  const twin = w.nodes["term-session"];
  const t2 = inWin(twin, "float-win-head");
  main.fire("pointerdown", ev(t2, 600, 500));
  check("the session's head drags its window", twin.captured.length === 1);
  main.fire("pointermove", ev(t2, 560, 480));
  main.fire("pointerup", ev(t2, 560, 480));
  const term = w.ctx.sessLayoutFor("s15").termRect;
  check("...into the session's own box",
        term.right === 12 + 40 && term.bottom === 100 + 20
        && term.w === 600 && term.h === 400, term);
  check("...which leaves the panes' boxes alone",
        w.ctx.sessLayoutFor("s15").floats.run.w === null);
  // And while docked, pressing the head is not a drag at all.
  w.ctx.setSessLayout("s15", { float: false, floatPanes: [], split: true });
  const host2 = w.ctx.paneFor("run").host;
  main.fire("pointerdown", ev(inWin(host2, "head"), 500, 400));
  check("a docked pane's head does not drag", host2.captured.length === 0);
}

/* --- the wiring the change hangs on ------------------------------------ */
check("syncSplitPane opens and closes the session's window",
      /if \(currentPage === "terminal"\) openSessionWindow\(name\);/.test(app)
      && /else closeSessionWindow\(\);/.test(app));
check("a new window is raised above the ones already up",
      /function ensureFloatWin\(kind\)[\s\S]{0,400}raiseFloatWin\(host\)/.test(app));
check("a press anywhere in a window raises it",
      /addEventListener\("pointerdown", \(e\) => \{\s*const host = floatWinOf\(e\);[\s\S]{0,200}raiseFloatWin\(host\)/.test(app)
      && /addEventListener\("focusin"[\s\S]{0,120}raiseFloatWin\(host\)/.test(app));
check("the window's box is written under its kind",
      /function writeWinBox\(host, box\)[\s\S]{0,900}key === SESSION_WIN[\s\S]{0,600}floats:/.test(app));
check("the mode is one switch: checking floating on any pane enters it for all",
      /function enterFloatMode\(name, kind\)[\s\S]{0,300}floatPanes: panes/.test(app)
      && /onFloat: \(on\) => \{ if \(on\) enterFloatMode\(name, rec\.kind\); else leaveFloatMode\(name, rec\.kind\); \}/.test(app));
check("a window's × closes only that window",
      /function closePaneForLayout\(name, kind, win\)[\s\S]{0,300}filter\(\(k\) => k !== kind\)/.test(app)
      && /onClose: \(\) => closePaneForLayout\(name, rec\.kind, rec\.win\)/.test(app));
check("the frame's controls speak for where the frame is now",
      /onMax: \(on\) => \{ if \(!rec\.win\) setSessLayout\(name, \{ max: !!on \}\); \}/.test(app));
check("the stylesheet turns the pane slot into a canvas layer",
      /body\.split-float #term-wf \{[\s\S]{0,400}position: absolute;[\s\S]{0,200}pointer-events: none;/.test(css));
check("...with one window per pane over it",
      /\.float-win \{[\s\S]{0,400}right: var\(--float-right, 12px\); bottom: var\(--float-bottom, 12px\);/.test(css)
      && /width: min\(var\(--float-w, 560px\), calc\(100% - 24px\)\)/.test(css));
check("...the session's terminal filling its window's body",
      /\.float-win-body > #terminal \{ flex: 1 1 0; min-height: 0; \}/.test(css));
check("...and the input line still the column's bottom row",
      /body\.split-float #term-composer,[\s\S]{0,120}margin-top: auto;/.test(css));
check("the grip is drawn only in a floating window",
      /\.split-frame-grip \{ display: none; \}/.test(css)
      && /\.float-win \.split-frame-grip \{\s*display: block;/.test(css));
check("the markup carries the session's window and its way out",
      /id="term-session" class="float-win hidden"/.test(html)
      && /id="term-session-dock"/.test(html));
check("a shrinking window re-clamps every window, not one",
      /clampFloatWins\(\);/.test(app));
// The grid is drawn in the window's box, and that box is painted with CSS
// variables no `resize` event follows (claunch-arhf5.1). floatrefit_browser.cjs
// measures what that costs and what the fix owes; this only holds the wiring
// in place for the runs that have no playwright.
// The observer is term-fit.js's (TermFit.watch, shared with a canvas tile):
// it fires on a real change of the box and app.js refits on it.
const termFit = read("term-fit.js");
check("the grid is refit when the box it is drawn in changes",
      /TermFit\.watch\(\$\("terminal"\), \(\) => refitSoon\(60\)\)/.test(app)
      && /new ResizeObserver\(\(\) => \{[\s\S]{0,300}onChange\(\);[\s\S]{0,40}\}\);\s*\n\s*observer\.observe\(box\);/.test(termFit));
check("...and while a size drag is still moving",
      /mode === "size" && floatDrag\.host\.dataset\.kind === SESSION_WIN\) floatFitLive\(\);/.test(app)
      && /mode === "size" && host\.dataset\.kind === SESSION_WIN\) floatFitSettle\(\);/.test(app));
check("a drag's live refit keeps the PTY out of it",
      /function sendOwnSize\(\{ cols, rows \}\) \{[\s\S]{0,300}if \(quiet\(\)\) return;/.test(termFit)
      && /quiet: \(\) => floatFitQuiet,/.test(app));
check("the conversation pane's tab press hands over the record's kind",
      /onMode: \(m\) => setPaneMode\(name, rec\.kind, m\)/.test(app));
// Each panel's own layout scale (claunch-arhf5.1.1, in the column too since
// claunch-arhf5.4). The session window is the exception the reader named --
// it already has the grip, the size ownership and the terminal's own zoom --
// so the control lives in the frame the panes share. The scale is a property
// of the panel and not of the window, so it is drawn and applied whether the
// panel is docked or a window. floatscale_browser.cjs measures what a press
// does in a real browser; this holds the wiring for the runs without
// playwright.
check("a pane's head carries its own layout scale",
      /ctl\.append\(scaleWrap, floatWrap, big, shut\);/.test(frameSrc)
      && /scaleWrap\.append\(scaleDown, scaleVal, scaleUp\);/.test(frameSrc));
check("...drawn in the column as well as in a window",
      /\.split-frame-scale \{ display: inline-flex;/.test(css)
      && !/\.split-frame\.floating \.split-frame-scale \{ display: inline-flex; \}/.test(css));
check("...laying the body out at another density, not resizing the window",
      /body\.style\.zoom = scale !== 1 \? String\(scale\) : "";/.test(frameSrc)
      && !/style\.zoom/.test(app));
check("...remembered per session and per pane kind",
      /scale: sessLayoutFor\(name\)\.scales\[rec\.kind\],/.test(app)
      && /onScale: \(z\) => \{\s*const lay = sessLayoutFor\(name\);\s*setSessLayout\(name, \{ scales: \{ \.\.\.lay\.scales, \[rec\.kind\]: z \} \}\);/.test(app));
check("...and read back from the session's layout",
      /const rawScales = raw\.scales && typeof raw\.scales === "object"/.test(app)
      && /scales\[kind\] = n;/.test(app));
check("...carried to the kind the pane becomes when its tabs rename it",
      /const scales = \{ \.\.\.lay\.scales \};[\s\S]{0,120}delete scales\[from\];/.test(app)
      && /const patch = \{ floatPanes: \[\.\.\.new Set\(panes\)\], scales \};/.test(app)
      && /setSessLayout\(name, \{ split: true, pane: to, scales \}\)/.test(app));
// The details panel's own window (claunch-arhf5.2). It is not one of the
// panes and not the session: the panel is the reader's reference column, so
// it has a toggle of its own and the panes' mode neither opens nor closes it.
// detailfloat_browser.cjs measures the behaviour; these hold the wiring.
// The toggle moved out of the terminal toolbar and into the panel's own head
// (claunch-arhf5.1.2): a control that moves the panel belongs on the panel,
// and the head is the one part of it the poll does not rebuild.
check("the panel's own head carries the float toggle",
      /function sessFloatButton\(name\)/.test(app)
      && /btn\.id = "sess-detailfloat";/.test(app)
      && /const float = sessFloatButton\(s\.name\);/.test(app)
      && /head\.appendChild\(float\);/.test(app));
check("...and the terminal toolbar no longer has one",
      !/term-detailfloat/.test(html) && !/term-detailfloat/.test(app)
      && !/term-detailfloat/.test(toolbar));
check("the panel is drawn as a head the poll leaves alone and a body it rebuilds",
      /const SESS_HEAD_LAYER = "sess-head-layer";/.test(app)
      && /const SESS_BODY_LAYER = "sess-body-layer";/.test(app)
      && /if \(head\.dataset\.sig !== sig\) \{[\s\S]{0,160}syncSessHead\(head, s\)/.test(app)
      && /const before = body\.childNodes \? \[\.\.\.body\.childNodes\] : \[\];/.test(app)
      && /if \(morph\) morphPanel\(body, view, before\);/.test(app)
      && /#sess-view > \.sess-head-layer,\n#sess-view > \.sess-body-layer \{ display: contents; \}/.test(css));
check("...and the head's varying values are written in place",
      /function syncSessHead\(layer, s\)/.test(app)
      && /\[data-sess-part="\$\{what\}"\]/.test(app)
      && /if \(status\.textContent !== text\) status\.textContent = text;/.test(app));
check("...and the markup carries its window, a child of #main like the session's",
      /id="detail-win" class="float-win hidden" data-kind="detail"/.test(html)
      && /id="detail-win-body"/.test(html) && /id="detail-win-dock"/.test(html));
check("the toggle is its own switch, read from the session's layout",
      /function detailFloatOn\(name\) \{[\s\S]{0,160}sessLayoutFor\(name\)\.detailFloat/.test(app)
      && /const floatDetail = !narrow && detailFloatOn\(sessName\);/.test(app));
check("...writing nothing but that flag",
      /setSessLayout\(name, \{ detailFloat: !!on \}\);/.test(app));
check("the panel moves into the window instead of being mounted twice",
      /function openDetailWindow\(name\) \{[\s\S]{0,700}body\.appendChild\(view\)/.test(app)
      && /function closeDetailWindow\(\) \{[\s\S]{0,300}FloatPool\.forget\(DETAIL_WIN\)/.test(app));
check("the window keeps a box of its own, read and written the way the panes' are",
      /key === DETAIL_WIN[\s\S]{0,120}lay\.detailRect/.test(app)
      && /if \(key === DETAIL_WIN\) \{[\s\S]{0,160}detailRect: \{ w: box\.w/.test(app));
check("a borrowed panel is left with the page that borrowed it",
      /if \(guest\) \{[\s\S]{0,900}closeDetailWindow\(\);/.test(app)
      && /btn\.disabled = !!guest \|\| narrow;/.test(app));
check("the window is cut to the canvas like the session's",
      /#detail-win \{[\s\S]{0,200}--float-top/.test(css));
check("the session's window is not one of the frames the control rides on",
      (app.match(/scale: sessLayoutFor\(/g) || []).length === 1
      && !/SplitFrame.*term-session|term-session.*SplitFrame/.test(app));
// The canvas's render budget (claunch-arhf5.3): N windows draw, the rest keep
// the frame they had and stop working, and a press is what brings one back.
// renderbudget_browser.cjs measures the behaviour in Chromium; this holds the
// wiring, and the one number that cannot be left to drift -- the budget never
// asks for more streams than one control socket carries.
const channelSrc = fs.readFileSync(
  path.join(__dirname, "../../src/claude_launcher/daemon/channel.py"), "utf8");
const maxChannels = Number((channelSrc.match(/^MAX_CHANNELS = (\d+)$/m) || [])[1]);
const budgetMax = Number((poolSrc.match(/^\s*const BUDGET_MAX = (\d+);$/m) || [])[1]);
const budgetDefault = Number((poolSrc.match(/^\s*const BUDGET_DEFAULT = (\d+);$/m) || [])[1]);
check("the budget's ceiling stays under the socket's channel limit",
      Number.isFinite(maxChannels) && Number.isFinite(budgetMax) && budgetMax <= maxChannels,
      { maxChannels, budgetMax });
check("...five by default, and the reader can move it",
      budgetDefault === 5 && /id="term-budget-out"/.test(html) && /id="term-budget-in"/.test(html)
      && /setSessLayout\(name, \{ budget: clampBudget\(n\) \}\)/.test(app));
// The machinery the canvas view mode shares (claunch-canvas-implement-lntx1)
// lives in float-pool.js: the page reads its numbers from there instead of
// keeping a second copy, and both surfaces clamp boxes through it. A retyped
// literal in app.js would drift from the pool with every check still green.
check("the window's numbers are read from the pool, not kept twice",
      /^const FLOAT_EDGE = FloatPool\.EDGE;/m.test(app)
      && /^const FLOAT_MIN_W = FloatPool\.MIN_W;/m.test(app)
      && /^const FLOAT_Z_MIN = FloatPool\.Z_MIN;/m.test(app)
      && /^const RENDER_BUDGET_DEFAULT = FloatPool\.BUDGET_DEFAULT;/m.test(app)
      && /^const WIN_SUSPENDED = FloatPool\.SUSPENDED_CLASS;/m.test(app)
      && !/^const FLOAT_EDGE = \d+;/m.test(app)
      && !/^const RENDER_BUDGET_DEFAULT = \d+;/m.test(app));
check("...and every window's box is clamped by the pool, which both surfaces share",
      /return FloatPool\.clampBox\(/.test(app)
      && /function clampBox\(saved, def_, main, top\)/.test(poolSrc));
/* The page that uses them is app.js; a module another extraction adds between
   them must not silently move either one after it. */
check("the pool loads before the page that uses it",
      html.indexOf('src="static/float-pool.js"') >= 0
        && html.indexOf('src="static/float-pool.js"') < html.indexOf('src="static/app.js"')
        && html.indexOf('src="static/term-view.js"') >= 0
        && html.indexOf('src="static/term-view.js"') < html.indexOf('src="static/app.js"'));
check("...counting windows, not channels",
      /function openFloatWinKeys\(\)/.test(app)
      && /budget = clampBudget\(opts\.budget/.test(poolSrc));
check("a suspended window keeps its frame and says so",
      /classList\.add\(SUSPENDED_CLASS\)/.test(poolSrc)
      && /function paintWinPause\(node, on, onPress\)/.test(app)
      && /\.float-win \.win-pause \{/.test(css)
      && /\.float-win\.win-suspended \{/.test(css));
check("...and the session's window gives up its stream, not its screen",
      /function sessionWinMember\(\) \{[\s\S]{0,400}closeLink\(\)/.test(app)
      && /function sessionWinMember\(\) \{[\s\S]{0,600}openSocket\(currentName\)/.test(app)
      && /if \(typeof m\.suspend === "function"\) m\.suspend\(\);/.test(poolSrc)
      && /if \(typeof m\.resume === "function"\) m\.resume\(\);/.test(poolSrc));
check("...a press or a focus is what resumes it",
      /if \(suspended\.has\(key\)\) resume\(key\);/.test(poolSrc)
      && /badge\.addEventListener|fresh\.addEventListener\("click"/.test(app));
check("...and nothing promotes one on its own",
      /never resumed here/.test(poolSrc.replace(/\s+/g, " ")));
// The poll answers "which windows are up" and is the only caller that fires on
// its own — every other trigger is a window or a press. So the budget is
// re-read where the session cache is replaced (claunch-arhf5.3 review). What
// the state itself may not do is narrow the budget (claunch-gptzz.1): the
// press below carries the last named number forward.
check("...and the session poll re-reads the budget",
      /sessionsCache = \[\s*\.\.\.incoming,[\s\S]{0,700}?if \(typeof syncRenderBudget === "function"\) syncRenderBudget\(\);/.test(app));
check("...a press takes its slot under the budget the reader set, not the default",
      /budget = clampBudget\(opts\.budget != null \? opts\.budget : budget\)/.test(poolSrc)
      && !/sessionNotDrawing/.test(app)
      && !/sleeping/.test(poolSrc));
check("the markup carries the budget's readout in the session window's head",
      /id="term-budget-level"/.test(html)
      && /id="term-session"[\s\S]{0,900}term-budget-level/.test(html));
// The session's text-size pill rides with the session (claunch-arhf5.4): up to
// the window's head while it floats, back into the header's own row when it
// docks. The pane frames' A− / A+ is not this control and never was.
check("the session's text-size pill moves into its window",
      /function moveTermZoomInto\(win\)/.test(app)
      && /moveTermZoomInto\(win\);/.test(app)
      && /moveTermZoomBack\(\);/.test(app));
check("...moved, not rebuilt, and put back where it was",
      /head\.insertBefore\(pill, head\.firstChild \|\| null\)/.test(app)
      && /termZoomHome = \{ parent: pill\.parentNode, next: pill\.nextSibling \}/.test(app));

/* ---- one pool per surface (contract 2.1) --------------------------------
   The canvas page builds its own pool instead of joining this one, so the
   machinery has to hand out independent ones: registry, LRU order and the
   `active` flag are what a surface owns, and only the numbers and the code
   are shared. Measured on a fresh copy of the module so this block's members
   never mix with the sandbox above. */
{
  const lib = new Function(`${poolSrc}\nreturn FloatPool;`)();
  const a = lib.create();
  const b = lib.create();
  check("create() hands out a pool of its own", a !== lib && b !== lib && a !== b);
  const nodeOf = (key) => {
    const n = { style: {}, dataset: { session: key } };
    return n;
  };
  a.register("w1", { node: nodeOf("w1") });
  b.register("t1", { node: nodeOf("t1") });
  check("...a key registered in one pool is not in the other",
        a.keys().join(",") === "w1" && b.keys().join(",") === "t1",
        [a.keys(), b.keys()]);
  check("...and the module's own pool holds neither",
        lib.keys().length === 0, lib.keys());
  a.setActive(false);
  check("...a surface leaving the screen leaves the other surfaces' flag alone",
        a.isActive() === false && b.isActive() === true && lib.isActive() === true,
        [a.isActive(), b.isActive(), lib.isActive()]);
  b.register("t2", { node: nodeOf("t2") });
  b.register("t3", { node: nodeOf("t3") });
  const out = b.sync({ budget: 1 });
  check("...and a budget is spent inside its own pool only",
        out.open === 3 && out.live === 1 && a.isSuspended("w1") === false
          && lib.isSuspended("w1") === false,
        { open: out.open, live: out.live, aSuspended: a.isSuspended("w1") });
  check("...while the constants and the clamping are shared, not copied",
        lib.EDGE === a.EDGE && lib.EDGE === b.EDGE
          && a.clampBox({}, { w: 300, h: 200, right: 0, bottom: 0 },
                        { width: 400, height: 300 }, 0).w
             === b.clampBox({}, { w: 300, h: 200, right: 0, bottom: 0 },
                            { width: 400, height: 300 }, 0).w);
}

/* --- the windows a click opens (claunch-az237.22) ------------------------
   The beads panel floats with the details panel. A card pressed there opens
   the bead page in a window of its own, and a report row embeds its page in
   one; 확대 is the page's own tab. They are windows of this machinery — the
   same frame, head, grip, z band and budget — but no session-head button
   opens them, so their keys are per-target and their boxes are not stored. */
function findIn(n, cls) {
  const out = [];
  const walk = (x) => {
    if (!x) return;
    if (hasClass(x, cls)) out.push(x);
    for (const k of x.kids || []) walk(k);
  };
  walk(n);
  return out;
}

(async () => {
  const w = build({});
  w.body.classList.add("detail-float");
  const src = "/api/sessions/s1/reports/r1.html";
  const host = w.ctx.openReportFloat(src, "s1");
  check("a report opens a window of its own",
        host && host.dataset.kind === "report:" + src, host && host.dataset.kind);
  check("...it is on the canvas, not hidden",
        !host.classList.contains("hidden")
          && (host.parentNode === w.nodes.main), host.parentNode && host.parentNode.tag);
  const grow = findIn(host, "float-win-expand")[0];
  check("...its 확대 is the page's own tab",
        !!grow && grow.href === src && grow.target === "_blank",
        grow && [grow.href, grow.target]);
  const frame = findIn(host, "transient-float-frame")[0];
  check("...and the page is embedded in the body",
        !!frame && frame.src === src, frame && frame.src);
  const again = w.ctx.openReportFloat(src, "s1");
  check("the same report pressed twice is the same window",
        again === host && w.ctx.transientFloatKeys().length === 1,
        w.ctx.transientFloatKeys());

  await w.ctx.openBeadFloat("b1");
  check("a bead opens a window named for it",
        w.ctx.transientFloatKeys().includes("bead:b1"),
        w.ctx.transientFloatKeys());
  const beadWin = w.ctx.pool.node("bead:b1");
  const beadGrow = findIn(beadWin, "float-win-expand")[0];
  check("...whose 확대 is the bead page, taken in this tab (the user asked to "
        + "be moved there, not sent to a second one)",
        !!beadGrow && beadGrow.href === "#/beads/b1"
          && !beadGrow.target, beadGrow && [beadGrow.href, beadGrow.target]);
  beadGrow.fire("click");
  check("...and the window goes with the route it opened",
        !w.ctx.transientFloatKeys().includes("bead:b1"),
        w.ctx.transientFloatKeys());
  check("...read by id and drawn with the page's own pane, embedded",
        w.ctx.beadApi().join(",") === "/api/beads/b1"
          && w.ctx.beadPanes().length === 1
          && w.ctx.beadPanes()[0][0] === "b1"
          && w.ctx.beadPanes()[0][2] && w.ctx.beadPanes()[0][2].embed === true,
        { api: w.ctx.beadApi(), panes: w.ctx.beadPanes().map((p) => [p[0], p[2]]) });
  check("its body is the bead pane, not the page's own node",
        findIn(beadWin, "beads-detail").length === 1,
        findIn(beadWin, "beads-detail").length);

  // The layout store is not written: a key that never repeats would leave an
  // entry per issue behind for a window nobody opens twice. Read the STORED
  // document, right after the transient write: sessLayoutFor rebuilds
  // `floats` from FLOAT_PANE_KINDS, so anything asserted on its output is
  // true with the guard or without it (the reviewer's catch, claunch-az237.22).
  w.ctx.writeWinBox(beadWin, w.ctx.winBox("s15", "bead:b1"));
  const stored = JSON.parse(w.store.get("claunch_sesslayout:/") || "{}");
  const storedFloats = (stored.s15 && stored.s15.floats) || {};
  check("a click's window is not remembered between visits",
        Object.keys(storedFloats).every((k) => !k.startsWith("bead:")
          && !k.startsWith("report:")), Object.keys(storedFloats));
  // ...and the same write for a PANE window does land, so the check above is
  // about the transient keys and not about writeWinBox being inert here.
  w.ctx.openSplit("s15", "run", { win: true });
  const runHost = w.ctx.pool.node("run");
  check("a pane opened for the comparison has a window", !!runHost);
  if (runHost) {
    w.ctx.writeWinBox(runHost, w.ctx.winBox("s15", "run"));
    const after = JSON.parse(w.store.get("claunch_sesslayout:/") || "{}");
    check("...while a pane's own box still is",
          !!(after.s15 && after.s15.floats && after.s15.floats.run),
          after.s15 && after.s15.floats && Object.keys(after.s15.floats));
  }

  // The click stands aside when the panel is docked, and for modifier presses.
  const link = { getAttribute: () => "#/beads/b9" };
  const ev = { target: { closest: () => link }, preventDefault() { ev.stopped = true; } };
  w.body.classList.remove("detail-float");
  check("docked, a bead link keeps its navigation",
        w.ctx.followBeadLinkInFloat(ev) === false && !ev.stopped
          && !w.ctx.transientFloatKeys().includes("bead:b9"));
  w.body.classList.add("detail-float");
  const ev2 = { target: { closest: () => link }, preventDefault() { ev2.stopped = true; } };
  check("floating, it opens the page in a window instead",
        w.ctx.followBeadLinkInFloat(ev2) === true && ev2.stopped === true
          && w.ctx.transientFloatKeys().includes("bead:b9"),
        w.ctx.transientFloatKeys());
  const ev3 = { target: { closest: () => link }, ctrlKey: true, preventDefault() {} };
  check("...and a Ctrl press is still the browser's",
        w.ctx.followBeadLinkInFloat(ev3) === false);

  w.ctx.closeTransientFloats();
  check("closing the panel's moment closes every window it opened",
        w.ctx.transientFloatKeys().length === 0
          && w.nodes.main.kids.every((k) => !k.classList.contains("transient-float")),
        w.ctx.transientFloatKeys());

  if (failures) { console.log(`${failures} check(s) failed`); process.exit(1); }
  console.log("all floating-mode checks passed");
})();
