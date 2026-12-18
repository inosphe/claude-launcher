/* Header verbs on both hosts (claunch-1ltfz.1).

   The session screen (#/s/<name>) and a canvas tile's header run the same
   fifteen verbs through app.js HEADER_VERBS. This check slices the table and
   runHeaderVerb out of app.js, stubs the functions each verb lands on, and
   presses every verb on both hosts: it records which function ran and with
   which session name. It also reads each session-screen listener and checks
   that it passes the attached session (currentName) through runHeaderVerb,
   and that canvas-page.js routes the same fifteen ids to hooks.verb. The
   sixteen pane buttons go the same way through HEADER_PANES and
   openHeaderPane (claunch-1ltfz.2). The ten viewer controls
   (claunch-1ltfz.3) are measured at the end: the ones that act the same on
   both hosts are verbs in the same table, and what a tile's copy shows is
   paintHeaderViewer's. */
"use strict";
const fs = require("fs");
const path = require("path");
const static_ = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(static_, "app.js"), "utf8");
const canvas = fs.readFileSync(path.join(static_, "canvas-page.js"), "utf8");
const cflow2def = fs.readFileSync(path.join(static_, "cflow2def.js"), "utf8");

let failures = 0;
function check(label, ok, detail) {
  if (ok) console.log("ok   " + label);
  else { failures++; console.log("FAIL " + label + (detail === undefined ? "" : " -- " + JSON.stringify(detail))); }
}

const VERBS = [
  "term-kill", "term-idle-hold", "term-pause", "term-archive", "term-resume",
  "term-pin", "term-fx", "term-title", "term-details", "term-goto", "term-fork",
  "term-merge", "term-reviewreq", "term-retro", "term-observer", "term-webdebug",
  // the viewer's controls that act the same on both hosts (claunch-1ltfz.3)
  "term-zoom-out", "term-zoom-in", "term-zoom-level",
  "term-procsbtn", "term-landingqbtn",
  // the HTML view's line block header, one remembered fold (plan c3-view)
  "term-blockbar",
  // the data chips and the move (claunch-1ltfz.4)
  "term-timer", "term-timer-skip", "term-hold", "term-defupdate", "term-reparent",
  // the pane list (claunch-u7mcb.6)
  "term-panesbtn",
];

const a = src.indexOf("const HEADER_VERBS = {");
const b = src.indexOf("\n}\n", src.indexOf("function runHeaderVerb(")) + 2;
check("app.js declares HEADER_VERBS and runHeaderVerb", a >= 0 && b > a);
const table = src.slice(a, b);

const calls = [];
const rec = (fn) => (...args) => { calls.push({ fn, args }); };
const stubs = {
  killSession: rec("killSession"), holdSession: rec("holdSession"),
  pauseSession: rec("pauseSession"), archiveSession: rec("archiveSession"),
  respawnSession: rec("respawnSession"), resumeAttachedSession: rec("resumeAttachedSession"),
  toggleSessionPin: rec("toggleSessionPin"), toggleTermFx: rec("toggleTermFx"),
  copyTermTitle: rec("copyTermTitle"),
  openDetail: rec("openDetail"), gotoSessionCardFromHeader: rec("gotoSessionCardFromHeader"),
  openQuickForkModal: rec("openQuickForkModal"), requestHandoff: rec("requestHandoff"),
  requestSessionReview: rec("requestSessionReview"), sendRetrospective: rec("sendRetrospective"),
  go: rec("go"), url: (p) => "/" + p,
  window: { open: rec("window.open") },
  setFontSize: rec("setFontSize"), setTermProcsOpen: rec("setTermProcsOpen"),
  setTermLandingQOpen: rec("setTermLandingQOpen"),
  setTranscriptBlockbar: rec("setTranscriptBlockbar"),
  // The data chips' actions, recorded with the reading/name they act on.
  termTimerClick: rec("termTimerClick"), termTimerSkipClick: rec("termTimerSkipClick"),
  readTermTimer: (name) => ({ reading: name }),
  toggleHold: rec("toggleHold"), openReparentModal: rec("openReparentModal"),
  // The pane list opens under the pressed button, with the mount's lookup.
  paneMenuToggle: (btn, find) => calls.push({ fn: "paneMenuToggle", args: [btn && btn.id, find] }),
  $: (id) => ({ id: "screen:" + id }),
  globalThis: { DefinitionUpdateUi: { apply: rec("DefinitionUpdateUi.apply") } },
  // the page's state the viewer verbs read: a size of 14 and both lines open
  fontSize: 14, FONT_STEP: 1, FONT_DEFAULT: 13,
  termProcsOpen: true, termLandingQOpen: true, transcriptBlockbar: true,
};
const names = Object.keys(stubs);
let ctx = { HEADER_VERBS: {}, runHeaderVerb: () => false };
try {
  ctx = new Function(...names, table + "\nreturn { HEADER_VERBS, runHeaderVerb };")(
    ...names.map((n) => stubs[n]));
} catch (err) {
  check("the table evaluates", false, String(err));
}

check("the table holds the fifteen header verbs, six viewer verbs, five data-chip verbs and the pane list",
      JSON.stringify(Object.keys(ctx.HEADER_VERBS).sort()) === JSON.stringify(VERBS.slice().sort()),
      Object.keys(ctx.HEADER_VERBS));

/* What each verb must land on, per host, and with which first argument.
   `name` is the session the press is for; undefined means the function
   reads the screen's own state (the title text, the screen's rail card). */
const EXPECT = {
  "term-kill": { session: ["killSession", "name"], canvas: ["killSession", "name"] },
  "term-idle-hold": { session: ["holdSession", "name"], canvas: ["holdSession", "name"] },
  "term-pause": { session: ["pauseSession", "name"], canvas: ["pauseSession", "name"] },
  "term-archive": { session: ["archiveSession", "name"], canvas: ["archiveSession", "name"] },
  "term-resume": { session: ["resumeAttachedSession", "name"], canvas: ["respawnSession", "name"] },
  "term-pin": { session: ["toggleSessionPin", "name"], canvas: ["toggleSessionPin", "name"] },
  // the tool-call pulse line (claunch-01zv7): one toggle for the whole page
  "term-fx": { session: ["toggleTermFx", undefined], canvas: ["toggleTermFx", undefined] },
  "term-title": { session: ["copyTermTitle", undefined], canvas: ["copyTermTitle", "name"] },
  "term-details": { session: ["openDetail", "name"], canvas: ["openDetail", "name"] },
  "term-goto": { session: ["gotoSessionCardFromHeader", undefined], canvas: ["gotoSessionCardFromHeader", "name"] },
  "term-fork": { session: ["openQuickForkModal", "name"], canvas: ["openQuickForkModal", "name"] },
  "term-merge": { session: ["requestHandoff", "name"], canvas: ["requestHandoff", "name"] },
  "term-reviewreq": { session: ["requestSessionReview", "name"], canvas: ["requestSessionReview", "name"] },
  "term-retro": { session: ["sendRetrospective", "name"], canvas: ["sendRetrospective", "name"] },
  "term-observer": { session: ["go", "#/observer/session/s2"], canvas: ["go", "#/observer/session/s2"] },
  "term-webdebug": { session: ["window.open", "/webdebug?session=s2"], canvas: ["window.open", "/webdebug?session=s2"] },
  // The page's one text size (m-637d2651) and the lines' one fold, on both
  // hosts; the argument is the value the press sets.
  "term-zoom-out": { session: ["setFontSize", 13], canvas: ["setFontSize", 13] },
  "term-zoom-in": { session: ["setFontSize", 15], canvas: ["setFontSize", 15] },
  "term-zoom-level": { session: ["setFontSize", 13], canvas: ["setFontSize", 13] },
  "term-procsbtn": { session: ["setTermProcsOpen", false], canvas: ["setTermProcsOpen", false] },
  "term-landingqbtn": { session: ["setTermLandingQOpen", false], canvas: ["setTermLandingQOpen", false] },
  "term-blockbar": { session: ["setTranscriptBlockbar", false], canvas: ["setTranscriptBlockbar", false] },
  // The data chips (claunch-1ltfz.4): the session screen's press acts on the
  // attached session's reading (no argument, the painter's own state); a
  // tile's acts on a reading of the tile's session, or on its name.
  "term-timer": { session: ["termTimerClick", undefined], canvas: ["termTimerClick", "reading"] },
  "term-timer-skip": { session: ["termTimerSkipClick", undefined], canvas: ["termTimerSkipClick", "reading"] },
  "term-hold": { session: ["toggleHold", undefined], canvas: ["toggleHold", "name"] },
  "term-defupdate": { session: ["DefinitionUpdateUi.apply", undefined], canvas: ["DefinitionUpdateUi.apply", "name"] },
  "term-reparent": { session: ["openReparentModal", "name"], canvas: ["openReparentModal", "name"] },
  // The pane list (claunch-u7mcb.6): its argument is the pressed button; the
  // lookup is checked below.
  "term-panesbtn": { session: ["paneMenuToggle", "btn"], canvas: ["paneMenuToggle", "btn"] },
};
for (const host of ["session", "canvas"]) {
  for (const id of VERBS) {
    calls.length = 0;
    // The pane list needs the pressed button: a tile's copy sits in a
    // `.term-header` root whose controls answer by `data-sh`.
    const root = { querySelector: (q) => ({ id: "tile:" + q }) };
    const btn = id === "term-panesbtn"
      ? { id: "term-panesbtn", closest: (q) => (q === ".term-header" ? root : null) } : null;
    const ran = ctx.runHeaderVerb(id, "s2", host, btn);
    const [fn, arg] = EXPECT[id][host];
    const want = arg === "name" ? "s2" : arg === "reading" ? { reading: "s2" } : arg === "btn" ? "term-panesbtn" : arg;
    check(`${host}: ${id} runs ${fn}(${JSON.stringify(want)})`,
          ran === true && calls.length === 1 && calls[0].fn === fn
            && JSON.stringify(calls[0].args[0]) === JSON.stringify(want),
          calls);
  }
}
// The pane list's lookup is the mount's: the screen's ids on the session
// screen, the tile copy's `data-sh` names on a tile.
for (const [host, want] of [["session", "screen:term-pane-src"],
  ["canvas", 'tile:[data-sh="term-pane-src"]']]) {
  calls.length = 0;
  const root = { querySelector: (q) => ({ id: "tile:" + q }) };
  ctx.runHeaderVerb("term-panesbtn", "s2", host,
    { id: "term-panesbtn", closest: (q) => (q === ".term-header" ? root : null) });
  const find = calls[0] && calls[0].args[1];
  check(`${host}: the pane list reads its sources through the mount's lookup`,
        typeof find === "function" && find("term-pane-src").id === want, calls);
}
calls.length = 0;
check("a press with no session runs nothing",
      ctx.runHeaderVerb("term-kill", "", "session") === false && calls.length === 0, calls);

// The session screen's listeners pass the attached session through the table.
// The text size needs no session, so its three buttons call the table's
// entries straight (runHeaderVerb ignores a press with no session).
for (const id of ["term-zoom-out", "term-zoom-in", "term-zoom-level"]) {
  const re = new RegExp('\\$\\("' + id + '"\\)\\.addEventListener\\("click", \\(\\) => HEADER_VERBS\\["' + id + '"\\]\\(\\)\\)');
  check(`session screen: ${id} runs its HEADER_VERBS entry`, re.test(src));
}
// The four data chips are wired by their own painters on the session screen
// (paintTermTimer, paintTermTimerSkip, renderHoldChip, cflow2def.js bind) and
// keep acting on the attached session's reading there.
const PAINTER_WIRED = ["term-timer", "term-timer-skip", "term-hold", "term-defupdate"];
for (const id of VERBS.filter((v) => !v.startsWith("term-zoom-") && !PAINTER_WIRED.includes(v))) {
  const re = new RegExp('\\$\\("' + id + '"\\)\\??\\.addEventListener\\("click", \\(\\) =>\\s*(\\{\\s*if \\(!)?runHeaderVerb\\("' + id + '", currentName');
  check(`session screen: ${id} goes through runHeaderVerb with currentName`, re.test(src));
}
// The tile routes the same fifteen ids to hooks.verb.
const set = /const TILE_VERBS = new Set\(\[([\s\S]*?)\]\);/.exec(canvas);
const tileIds = set ? set[1].match(/"term-[a-z-]+"/g).map((s) => s.slice(1, -1)).sort() : [];
check("canvas tile: TILE_VERBS is the same ids as VERBS",
      JSON.stringify(tileIds) === JSON.stringify(VERBS.slice().sort()), tileIds);
check("canvas tile: a verb press calls hooks.verb with the tile's session",
      /hooks\.verb\(name, sessionName, el\)/.test(canvas));

/* The pane buttons (claunch-1ltfz.2): sixteen controls, one table. On the
   session screen a press toggles that pane of the attached session
   (toggleSplitPane reads the screen's own session; the briefing button keeps
   its strip, toggleBriefTop); on a canvas tile it toggles a canvas window of
   the tile's session (CanvasPage.togglePanel). */
const PANES = {
  "term-splitbtn": "run", "term-simsbtn": "sims", "term-categorybtn": "category",
  "term-chartbtn": "chart", "term-rebrief": "packs", "term-subprocbtn": "subprocs",
  "term-clibtn": "cli", "term-vmbtn": "vm", "term-wrapupbtn": "wrapup",
  "term-planbtn": "plan", "term-chatbtn": "chat", "term-qabtn": "qa",
  "term-threadsbtn": "threads", "term-workbtn": "work",
  "term-beadstreebtn": "beadstree",
  "term-fleetbtn": "fleet", "term-brief": "briefing",
};
const pa = src.indexOf("const HEADER_PANES = {");
const pb = pa < 0 ? -1 : src.indexOf("\n}\n", src.indexOf("function openHeaderPane(")) + 2;
check("app.js declares HEADER_PANES and openHeaderPane", pa >= 0 && pb > pa);
const pcalls = [];
const prec = (fn) => (...args) => { pcalls.push({ fn, args }); };
const pstubs = {
  toggleSplitPane: prec("toggleSplitPane"), toggleBriefTop: prec("toggleBriefTop"),
  globalThis: { CanvasPage: { togglePanel: prec("togglePanel") } },
};
let pctx = { HEADER_PANES: {}, openHeaderPane: () => false };
if (pa >= 0 && pb > pa) {
  try {
    pctx = new Function(...Object.keys(pstubs), src.slice(pa, pb) + "\nreturn { HEADER_PANES, openHeaderPane };")(
      ...Object.values(pstubs));
  } catch (err) {
    check("the pane table evaluates", false, String(err));
  }
}
check("the pane table holds exactly the sixteen pane buttons",
      JSON.stringify(pctx.HEADER_PANES) === JSON.stringify(PANES), pctx.HEADER_PANES);
for (const [id, kind] of Object.entries(PANES)) {
  pcalls.length = 0;
  const ran = pctx.openHeaderPane(id, "s2", "session");
  const sfn = id === "term-brief" ? "toggleBriefTop" : "toggleSplitPane";
  check(`session: ${id} runs ${sfn}`,
        ran === true && pcalls.length === 1 && pcalls[0].fn === sfn
          && (sfn === "toggleBriefTop" || pcalls[0].args[0] === kind), pcalls);
  pcalls.length = 0;
  const cran = pctx.openHeaderPane(id, "s2", "canvas");
  check(`canvas: ${id} opens the ${kind} window of the tile's session`,
        cran === true && pcalls.length === 1 && pcalls[0].fn === "togglePanel"
          && pcalls[0].args[0] === "s2" && pcalls[0].args[1] === kind, pcalls);
  const re = new RegExp('\\$\\("' + id + '"\\)\\.addEventListener\\("click", \\(\\) => openHeaderPane\\("' + id + '", currentName\\)\\)');
  check(`session screen: ${id} goes through openHeaderPane`, re.test(src));
}
pcalls.length = 0;
check("a canvas press with no session opens nothing",
      pctx.openHeaderPane("term-planbtn", "", "canvas") === false && pcalls.length === 0, pcalls);
// The tile has no pane table of its own: it asks the page's (hooks.panes)
// and opens through the page's openHeaderPane (hooks.openPane).
check("canvas tile: no TILE_PANES table of its own", !/const TILE_PANES\b/.test(canvas));
check("canvas tile: a pane press opens through hooks.openPane with the tile's session",
      /hooks\.openPane\(name, sessionName\)/.test(canvas));
// The pane kinds a tile can draw include the two the tile used to forward.
const kinds = /function paneInstanceKinds\(\) \{\s*return \[([^\]]*)\]/.exec(src);
check("fleet and briefing are drawable as canvas windows",
      !!kinds && /"fleet"/.test(kinds[1]) && /"briefing"/.test(kinds[1]), kinds && kinds[1]);

/* The viewer's controls on a tile (claunch-1ltfz.3, plan rev 236). Per
   control, what the tile's copy does:
     zoom −/px/+   the page's size, in place      (verbs above)
     procs, landing the tile session's own lines   (verbs above + below)
     take size, link the tile's own grid / channel (TILE_OWN, paintTileLink)
     conn          the tile's channel: its grade, and the page's one panel
                   about that channel             (TILE_OWN, paintConnChip)
     CLI/HTML      the tile's body: terminal or its own HTML view
                   (the copy's change listener, setTileMode, paintTileViewSwitch)
     blockbar      the HTML view row's one fold, up over a tile's HTML view
   conn and CLI/HTML·blockbar are the user's choices (plan c3-conn, c3-view,
   2026-11-26). None of them is forwarded to the session screen any more. */
const own = /const TILE_OWN = \{([\s\S]*?)\n  \};/.exec(canvas);
const ownIds = own ? (own[1].match(/^\s*"term-[a-z-]+":/gm) || []).map((s) => s.trim().slice(1, -2)).sort() : [];
check("canvas tile: take size, link and conn act on the tile's own grid and channel",
      JSON.stringify(ownIds) === JSON.stringify(["term-conn", "term-link", "term-size"]), ownIds);
check("canvas tile: conn opens the page's panel about the tile's own link",
      !!own && /"term-conn": \(t\) => \{\s*if \(t && hooks\.connPanel\) hooks\.connPanel\(t\.session, \(\) => t\.link \|\| null\);\s*\}/.test(own[1]));
check("canvas tile: link attaches the tile's channel again",
      !!own && /"term-link": \(t\) => \{ if \(t && !t\.link\) attachTile\(t, \{ focused: true, wake: true \}\); \}/.test(own[1]));

// paintHeaderViewer, sliced with the real syncZoomControls; the two line
// painters and the tile's procs read are recorded (termprocs_check and
// termlandingq_check measure the painters themselves).
function sliceFn(text, head) {
  const i = text.indexOf(head);
  if (i < 0) return "";
  return text.slice(i, text.indexOf("\n}\n", i) + 3);
}
const viewerSrc = [
  sliceFn(src, "function paintHeaderViewer("), sliceFn(src, "function paintTileViewSwitch("),
  sliceFn(src, "function channelLinkGrade("), sliceFn(src, "function paintConnChip("),
].join("");
const zoomSrc = sliceFn(src, "function syncZoomControls(");
check("app.js declares paintHeaderViewer and syncZoomControls(find)",
      !!zoomSrc && viewerSrc.includes("function paintHeaderViewer(")
        && viewerSrc.includes("function paintTileViewSwitch(")
        && viewerSrc.includes("function channelLinkGrade(") && viewerSrc.includes("function paintConnChip("));
check("app.js no longer hides conn, CLI/HTML and blockbar on a tile", !/TILE_HIDDEN_VIEWER/.test(src));
const vcalls = [];
function bar() {
  const els = {};
  const mk = (id) => ({
    id, textContent: "", title: "", disabled: false, cls: new Set(), attrs: {},
    classList: {
      add: (c) => els[id].cls.add(c),
      remove: (c) => els[id].cls.delete(c),
      toggle: (c, on) => (on ? els[id].cls.add(c) : els[id].cls.delete(c)),
      contains: (c) => els[id].cls.has(c),
    },
    setAttribute: (k, v) => { els[id].attrs[k] = String(v); },
    getAttribute: (k) => (k in els[id].attrs ? els[id].attrs[k] : null),
    // the CLI|HTML pair's two radios, on the fieldset only
    radios: id === "term-view" ? [{ value: "cli", checked: true }, { value: "html", checked: false }] : [],
    querySelectorAll: () => els[id].radios,
  });
  for (const id of ["term-zoom-out", "term-zoom-in", "term-zoom-level", "term-conn",
                    "term-view", "term-blockbar", "term-procsbtn", "term-landingqbtn",
                    "term-landingq", "term-procs", "m-zoom-out", "m-zoom-in",
                    "term-timer", "term-timer-skip", "term-hold", "term-defupdate"]) els[id] = mk(id);
  // the template's blockbar starts hidden (index.html)
  els["term-blockbar"].cls.add("hidden");
  return els;
}
// The page state the conn chip and the view switch read: the connection
// panel's source and whether it is open, the control socket, the fold.
const page = { linkPanelOpen: false, linkPanelSource: null, control: true, transcriptBlockbar: true };
const WS = { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 };
let viewer = null;
const screen = bar();
const $ = (id) => screen[id] || null;
try {
  viewer = new Function("$", "fontSize", "FONT_MIN", "FONT_MAX", "paintProcsLine",
    "paintLandingQLine", "tileProcsFor", "readTermLandingQ",
    "paintTimerChip", "readTermTimer", "paintHoldChip", "tileFetched", "tileQueued",
    "termTimerBusy", "termTimerSkipBusy", "holdBusy", "globalThis",
    "page", "WebSocket",
    "const controlUp = () => page.control;\n"
      + zoomSrc
      + viewerSrc.replace(/\blinkPanelOpen\b/g, "page.linkPanelOpen")
          .replace(/\blinkPanelSource\b/g, "page.linkPanelSource")
          .replace(/\btranscriptBlockbar\b/g, "page.transcriptBlockbar")
      + "\nreturn { paintHeaderViewer, channelLinkGrade };")(
    $, 14, 8, 28,
    (v, at) => { vcalls.push(["procs", v, at.name, at.live, at.box && at.box.id, at.button && at.button.id]); return true; },
    (v, at) => { vcalls.push(["landing", v, at.live, at.box && at.box.id, at.button && at.button.id]); return { changed: false }; },
    (name, read) => { vcalls.push(["read", name, read]); return { session: name, procs: [] }; },
    (name) => ({ count: 1, of: name }),
    // the data chips (claunch-1ltfz.4): recorded with what they were handed
    (box, skip, read, live) => vcalls.push(["timer", box && box.id, skip && skip.id, read, live]),
    (name) => ({ reading: name }),
    (chip, q) => vcalls.push(["hold", chip && chip.id, q]),
    (cache, name, read, route) => { vcalls.push(["fetch", cache === "QUEUED", name, read, route]); return { queued: name }; },
    "QUEUED", false, false, false,
    { DefinitionUpdateUi: { paint: (chip, name) => vcalls.push(["defupdate", chip && chip.id, name]) } },
    page, WS);
} catch (err) {
  check("paintHeaderViewer evaluates", false, String(err));
}
if (viewer) {
  vcalls.length = 0;
  const before = JSON.stringify(Object.values(screen).map((e) => [e.id, e.textContent, [...e.cls]]));
  const r = viewer.paintHeaderViewer("s2", "session", $, null);
  check("session screen: paintHeaderViewer leaves the screen's own bar to its painters",
        r === false && vcalls.length === 0
          && JSON.stringify(Object.values(screen).map((e) => [e.id, e.textContent, [...e.cls]])) === before);
  const tile = bar();
  const find = (id) => tile[id] || null;
  vcalls.length = 0;
  const resized = viewer.paintHeaderViewer("s2", "canvas", find, { focused: true });
  check("canvas tile: the zoom pill shows the page's size", tile["term-zoom-level"].textContent === "14px",
        tile["term-zoom-level"].textContent);
  check("canvas tile: the zoom pill leaves the phone's mirrors alone", screen["m-zoom-out"].disabled === false);
  // conn (plan c3-conn): shown, graded by the tile's own channel.
  check("canvas tile: the conn chip is shown", !tile["term-conn"].cls.has("hidden"), [...tile["term-conn"].cls]);
  check("canvas tile: a tile with no channel grades warn",
        tile["term-conn"].cls.has("warn") && !tile["term-conn"].cls.has("ok"), [...tile["term-conn"].cls]);
  // CLI/HTML (plan c3-view): the pair says the tile's body; terminal by default.
  check("canvas tile: the CLI|HTML pair is shown", !tile["term-view"].cls.has("hidden"));
  check("canvas tile: a terminal tile's pair is on CLI",
        tile["term-view"].radios[0].checked === true && tile["term-view"].radios[1].checked === false);
  check("canvas tile: the blockbar stays hidden over the terminal", tile["term-blockbar"].cls.has("hidden"));
  check("canvas tile: the focused tile reads its own session's procs",
        JSON.stringify(vcalls.find((c) => c[0] === "read")) === JSON.stringify(["read", "s2", true]), vcalls);
  check("canvas tile: the procs line is the tile session's, in the tile's box",
        JSON.stringify(vcalls.find((c) => c[0] === "procs"))
          === JSON.stringify(["procs", { session: "s2", procs: [] }, "s2", true, "term-procs", "term-procsbtn"]), vcalls);
  check("canvas tile: the landing line is the tile session's, in the copy's box",
        JSON.stringify(vcalls.find((c) => c[0] === "landing"))
          === JSON.stringify(["landing", { count: 1, of: "s2" }, true, "term-landingq", "term-landingqbtn"]), vcalls);
  check("canvas tile: a redrawn line asks the tile to refit", resized === true);
  // The four data chips, each from the tile's own session (claunch-1ltfz.4).
  const one = (k) => JSON.stringify(vcalls.find((c) => c[0] === k));
  check("canvas tile: the clock chip and its skip draw a reading of the tile's session",
        one("timer") === JSON.stringify(["timer", "term-timer", "term-timer-skip", { reading: "s2" }, true]),
        vcalls);
  check("canvas tile: the focused tile reads its own session's queued",
        one("fetch") === JSON.stringify(["fetch", true, "s2", true, "queued"]), vcalls);
  check("canvas tile: the hold chip draws that answer",
        one("hold") === JSON.stringify(["hold", "term-hold", { queued: "s2" }]), vcalls);
  check("canvas tile: the definition chip draws the tile session's rail row",
        one("defupdate") === JSON.stringify(["defupdate", "term-defupdate", "s2"]), vcalls);
  // Per tile: two tiles, one on HTML with an open channel, one on CLI with a
  // closed one, painted with the panel open on the first.
  page.linkPanelOpen = true;
  page.linkPanelSource = { name: "s4", link: () => null };
  const t4 = bar(), t5 = bar();
  viewer.paintHeaderViewer("s4", "canvas", (id) => t4[id] || null,
                           { focused: true, mode: "html", link: { readyState: WS.OPEN } });
  viewer.paintHeaderViewer("s5", "canvas", (id) => t5[id] || null,
                           { focused: false, mode: "cli", link: { readyState: WS.CLOSED } });
  check("conn: an open channel on a live control socket grades ok",
        t4["term-conn"].cls.has("ok") && !t4["term-conn"].cls.has("warn"), [...t4["term-conn"].cls]);
  check("conn: a closed channel grades down", t5["term-conn"].cls.has("down"), [...t5["term-conn"].cls]);
  check("conn: the chip of the tile the panel reads is open, the other is not",
        t4["term-conn"].cls.has("open") && t4["term-conn"].attrs["aria-expanded"] === "true"
          && !t5["term-conn"].cls.has("open") && t5["term-conn"].attrs["aria-expanded"] === "false");
  check("conn: the tile chips leave the session screen's chip alone",
        screen["term-conn"].cls.size === 0, [...screen["term-conn"].cls]);
  check("view: an HTML tile's pair is on HTML",
        t4["term-view"].radios[1].checked === true && t4["term-view"].radios[0].checked === false);
  check("view: the blockbar is up over an HTML tile, pressed while its row shows",
        !t4["term-blockbar"].cls.has("hidden") && t4["term-blockbar"].attrs["aria-pressed"] === "true");
  check("view: the other tile keeps its CLI pair and hidden blockbar",
        t5["term-view"].radios[0].checked === true && t5["term-blockbar"].cls.has("hidden"));
  page.transcriptBlockbar = false;
  viewer.paintHeaderViewer("s4", "canvas", (id) => t4[id] || null,
                           { focused: true, mode: "html", link: { readyState: WS.OPEN } });
  check("view: a folded row unpresses the tile's blockbar", t4["term-blockbar"].attrs["aria-pressed"] === "false");
  page.control = false;
  check("conn: an open channel with the control socket down grades warn",
        viewer.channelLinkGrade({ readyState: WS.OPEN }, 0).grade === "warn");
  check("conn: a channel still attaching grades warn",
        (page.control = true, viewer.channelLinkGrade({ readyState: WS.CONNECTING }, 0).grade) === "warn");
  page.linkPanelOpen = false; page.linkPanelSource = null; page.transcriptBlockbar = true;
  vcalls.length = 0;
  viewer.paintHeaderViewer("s3", "canvas", (id) => bar()[id], { focused: false });
  check("canvas tile: a tile not being read draws the last answer without a request",
        JSON.stringify(vcalls.find((c) => c[0] === "read")) === JSON.stringify(["read", "s3", false]), vcalls);
}
// The tile's bar is painted with host "canvas", its own lookup (which hands
// over the tile's procs box) and whether it is the one being read.
check("app.js hands a tile's bar to paintHeaderState as the canvas host",
      src.includes('header: (name, status, find, opts) => paintHeaderState(name, status, find, "canvas", opts),'));
check("canvas tile: the bar is painted through tileFind with the tile's focus, link and body",
      /hooks\.header\(t\.session, status, tileFind\(t\), \{\s*focused: focused === t\.session,[\s\S]*?link: t\.link \|\| null,\s*mode: t\.mode === "html" \? "html" : "cli",\s*\}\)/.test(canvas)
        && canvas.includes('(id) => (id === "term-procs" ? t.procs || null : t.header.find(id))'));

// paintTileLink, sliced from canvas-page.js: up only while the tile has a
// grid and no channel and a press can give it one.
const linkSrc = (() => {
  const i = canvas.indexOf("  function paintTileLink(t) {");
  return i < 0 ? "" : canvas.slice(i, canvas.indexOf("\n  }\n", i) + 4);
})();
check("canvas-page.js declares paintTileLink", !!linkSrc);
if (linkSrc) {
  const chip = () => ({ textContent: "", cls: new Set(["hidden"]),
    classList: { toggle(c, on) { on ? this.o.cls.add(c) : this.o.cls.delete(c); } } });
  const run = (t, opts) => {
    const c = chip(); c.classList.o = c;
    t.header = { find: (id) => (id === "term-link" ? c : null) };
    new Function("active", "pool", linkSrc + "\npaintTileLink(arguments[2]);")(
      opts.active !== false, { isSuspended: () => !!opts.suspended }, t);
    return c;
  };
  const down = run({ session: "s2", link: null, term: {}, attachError: "" }, {});
  check("link: a tile whose channel dropped shows the chip",
        !down.cls.has("hidden") && down.textContent === "disconnected ⟳", [...down.cls]);
  check("link: an attached tile hides it", run({ session: "s2", link: {}, term: {} }, {}).cls.has("hidden"));
  check("link: an ended session's tile hides it",
        run({ session: "s2", link: null, term: {}, attachError: "missing" }, {}).cls.has("hidden"));
  check("link: a held session's tile hides it",
        run({ session: "s2", link: null, term: {}, attachError: "held" }, {}).cls.has("hidden"));
  check("link: a tile the budget paused hides it",
        run({ session: "s2", link: null, term: {} }, { suspended: true }).cls.has("hidden"));
  check("link: a canvas off screen hides it",
        run({ session: "s2", link: null, term: {} }, { active: false }).cls.has("hidden"));
}
// Nothing is carried to the session screen any more (claunch-1ltfz.4).
check("forwardHeaderPress is gone from app.js", !/forwardHeaderPress/.test(src));
check("canvas tile: no press is forwarded (no hooks.forward)", !/hooks\.forward\b/.test(canvas));
check("defupdate: the chip paints and applies for a named session",
      /paint: \(chip, name\) => paint\(chip, row\(name\)\)/.test(cflow2def)
        && /async function apply\(name, btn\)/.test(cflow2def));
// Every control of the header template is named by one of the tile's
// tables, hidden on a tile, or painted per mount by its own module.
{
  const html = fs.readFileSync(path.join(static_, "index.html"), "utf8");
  const head = html.indexOf('<template id="term-header-template">');
  const ids = [...html.slice(head, html.indexOf("</template>", head)).matchAll(/<(?:button|summary|details|fieldset|select)[^>]*id="(term-[a-z0-9-]+)"/g)]
    .map((m) => m[1]).filter((id, i, all) => all.indexOf(id) === i);
  const paneIds = Object.keys(PANES);
  // Painted and pressed per mount by their own modules: landing-wait.js
  // (term-landing) and subprocs.js (term-subproc, its row in the tile's head).
  // The keep-warm select (claunch-uz50d) answers a change, not a press: the
  // tile's change listener hands it to hooks.keepwarm.
  const own2 = ["term-landing", "term-subproc", "term-keepwarm"];
  check("canvas tile: the keep-warm select starts a timer on the tile's session",
        /dataset\.sh === "term-keepwarm"/.test(canvas) && /hooks\.keepwarm\(sessionName/.test(canvas));
  const loose = ids.filter((id) => !tileIds.includes(id) && !ownIds.includes(id)
    && !paneIds.includes(id) && !["term-view"].includes(id)
    && !own2.includes(id));
  check("every header control is handled on a tile", loose.length === 0 && ids.length > 40,
        { loose, count: ids.length });
}
// The CLI|HTML pair is a pair of radios: the tile acts on its change.
check("canvas tile: the CLI|HTML pair's change sets the tile's body",
      /root\.addEventListener\("change", \(ev\) => \{[\s\S]*?closest\('\[data-sh="term-view"\]'\)[\s\S]*?setTileMode\(tiles\.get\(sessionName\), input\.value === "html" \? "html" : "cli"\);/.test(canvas));
// The viewer controls a tile shows are verbs or the tile's own.
for (const id of ["term-zoom-out", "term-zoom-level", "term-zoom-in", "term-size", "term-link",
                  "term-procsbtn", "term-landingqbtn", "term-conn", "term-blockbar"]) {
  check(`canvas tile: ${id} is handled on the canvas`, tileIds.includes(id) || ownIds.includes(id));
}

if (failures) { console.log(failures + " failure(s)"); process.exit(1); }
console.log("headerverbs_check: ok");
