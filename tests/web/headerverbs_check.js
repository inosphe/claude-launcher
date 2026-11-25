/* Header verbs on both hosts (claunch-1ltfz.1).

   The session screen (#/s/<name>) and a canvas tile's header run the same
   fifteen verbs through app.js HEADER_VERBS. This check slices the table and
   runHeaderVerb out of app.js, stubs the functions each verb lands on, and
   presses every verb on both hosts: it records which function ran and with
   which session name. It also reads each session-screen listener and checks
   that it passes the attached session (currentName) through runHeaderVerb,
   and that canvas-page.js routes the same fifteen ids to hooks.verb. */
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

if (failures) { console.log(failures + " failure(s)"); process.exit(1); }
console.log("headerverbs_check: ok");
