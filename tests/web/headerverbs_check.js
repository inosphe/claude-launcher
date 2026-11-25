/* Header verbs on both hosts (claunch-1ltfz.1).

   The session screen (#/s/<name>) and a canvas tile's header run the same
   fifteen verbs through app.js HEADER_VERBS. This check slices the table and
   runHeaderVerb out of app.js, stubs the functions each verb lands on, and
   presses every verb on both hosts: it records which function ran and with
   which session name. It also reads each session-screen listener and checks
   that it passes the attached session (currentName) through runHeaderVerb,
   and that canvas-page.js routes the same fifteen ids to hooks.verb. The
   sixteen pane buttons go the same way through HEADER_PANES and
   openHeaderPane (claunch-1ltfz.2). */
"use strict";
const fs = require("fs");
const path = require("path");
const static_ = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(static_, "app.js"), "utf8");
const canvas = fs.readFileSync(path.join(static_, "canvas-page.js"), "utf8");

let failures = 0;
function check(label, ok, detail) {
  if (ok) console.log("ok   " + label);
  else { failures++; console.log("FAIL " + label + (detail === undefined ? "" : " -- " + JSON.stringify(detail))); }
}

const VERBS = [
  "term-kill", "term-idle-hold", "term-pause", "term-archive", "term-resume",
  "term-pin", "term-title", "term-details", "term-goto", "term-fork",
  "term-merge", "term-reviewreq", "term-retro", "term-observer", "term-webdebug",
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
  toggleSessionPin: rec("toggleSessionPin"), copyTermTitle: rec("copyTermTitle"),
  openDetail: rec("openDetail"), gotoSessionCardFromHeader: rec("gotoSessionCardFromHeader"),
  openQuickForkModal: rec("openQuickForkModal"), requestHandoff: rec("requestHandoff"),
  requestSessionReview: rec("requestSessionReview"), sendRetrospective: rec("sendRetrospective"),
  go: rec("go"), url: (p) => "/" + p,
  window: { open: rec("window.open") },
};
const names = Object.keys(stubs);
let ctx = { HEADER_VERBS: {}, runHeaderVerb: () => false };
try {
  ctx = new Function(...names, table + "\nreturn { HEADER_VERBS, runHeaderVerb };")(
    ...names.map((n) => stubs[n]));
} catch (err) {
  check("the table evaluates", false, String(err));
}

check("the table holds exactly the fifteen header verbs",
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
  "term-title": { session: ["copyTermTitle", undefined], canvas: ["copyTermTitle", "name"] },
  "term-details": { session: ["openDetail", "name"], canvas: ["openDetail", "name"] },
  "term-goto": { session: ["gotoSessionCardFromHeader", undefined], canvas: ["gotoSessionCardFromHeader", "name"] },
  "term-fork": { session: ["openQuickForkModal", "name"], canvas: ["openQuickForkModal", "name"] },
  "term-merge": { session: ["requestHandoff", "name"], canvas: ["requestHandoff", "name"] },
  "term-reviewreq": { session: ["requestSessionReview", "name"], canvas: ["requestSessionReview", "name"] },
  "term-retro": { session: ["sendRetrospective", "name"], canvas: ["sendRetrospective", "name"] },
  "term-observer": { session: ["go", "#/observer/session/s2"], canvas: ["go", "#/observer/session/s2"] },
  "term-webdebug": { session: ["window.open", "/webdebug?session=s2"], canvas: ["window.open", "/webdebug?session=s2"] },
};
for (const host of ["session", "canvas"]) {
  for (const id of VERBS) {
    calls.length = 0;
    const ran = ctx.runHeaderVerb(id, "s2", host, null);
    const [fn, arg] = EXPECT[id][host];
    const want = arg === "name" ? "s2" : arg;
    check(`${host}: ${id} runs ${fn}(${JSON.stringify(want)})`,
          ran === true && calls.length === 1 && calls[0].fn === fn && calls[0].args[0] === want,
          calls);
  }
}
calls.length = 0;
check("a press with no session runs nothing",
      ctx.runHeaderVerb("term-kill", "", "session") === false && calls.length === 0, calls);

// The session screen's listeners pass the attached session through the table.
for (const id of VERBS) {
  const re = new RegExp('\\$\\("' + id + '"\\)\\??\\.addEventListener\\("click", \\(\\) =>\\s*(\\{\\s*if \\(!)?runHeaderVerb\\("' + id + '", currentName');
  check(`session screen: ${id} goes through runHeaderVerb with currentName`, re.test(src));
}
// The tile routes the same fifteen ids to hooks.verb.
const set = /const TILE_VERBS = new Set\(\[([\s\S]*?)\]\);/.exec(canvas);
const tileIds = set ? set[1].match(/"term-[a-z-]+"/g).map((s) => s.slice(1, -1)).sort() : [];
check("canvas tile: TILE_VERBS is the same fifteen ids",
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
  "term-threadsbtn": "threads", "term-beadstreebtn": "beadstree",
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

if (failures) { console.log(failures + " failure(s)"); process.exit(1); }
console.log("headerverbs_check: ok");
