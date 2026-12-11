/* The session line's "session ended" notice, against the session it names.

   The notice is the field's placeholder (claunch-tww0b), and it used to be
   painted straight from `sessionEnded` — the socket's word for the child it
   was bound to. Only a reattach clears that flag, and the poll reattaches
   only while the terminal is on screen; the line is up on other pages too.
   So a session that exited and was resumed while the reader was elsewhere
   kept "session ended — a line sent now is queued ..." over a running
   session (claunch-4lzc5). termInputEnded lets the rail's record overrule
   the flag once it shows a different, running child, and the poll repaints
   the field from it.

   The real functions are sliced out of the shipped app.js and driven
   against a stub field. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  process.env.TERMINPUTENDED_APP_JS || path.join(
    __dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);

/* The frame rules moved to term-view.js (contract `claunch-canvas-view-mode-e6w1s`
   3절 0b): the init/exit ordering this file pins is read off that module, and
   the page's wiring of the two endings is read off app.js. */
const termViewSrc = fs.readFileSync(
  process.env.TERMINPUTENDED_TERM_VIEW_JS || path.join(
    __dirname, "..", "..", "src", "claude_launcher", "web", "static", "term-view.js"),
  "utf8"
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function sliceIn(text, name, where) {
  const start = text.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in ${where}`);
  let depth = 0;
  for (let j = text.indexOf("{", start); j < text.length; j++) {
    if (text[j] === "{") depth++;
    else if (text[j] === "}") { depth--; if (!depth) return text.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}
function slice(name) { return sliceIn(src, name, "app.js"); }
function viewSlice(name) { return sliceIn(termViewSrc, name, "term-view.js"); }

const classes = new Set();
const FIELD = {
  placeholder: "", title: "", dataset: {},
  classList: {
    toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
    contains: (c) => classes.has(c),
  },
};
const $ = (id) => (id === "term-input-field" ? FIELD : null);

const ctx = {};
const logged = [];
/* A source without reviveSession (the commit this check was written against)
   still has to reach the checks below and fail them on their own merits: a
   slice list that throws here reports a missing function, not the behaviour
   that was wrong. A no-op stands in for it. */
const HAVE_REVIVE = src.indexOf("function reviveSession(") >= 0;
new Function(
  "exports", "$", "logged",
  `let currentName = null, sessionEnded = false, snapshotName = null;
let sessionEndedBy = null, sessionEndedAt = null;
let attachedPid = null, attachedBoot = null;
let sessionsCache = [];
let sessionsPollPartial = false, sessionsBootPhase = "";
let lineSync = { session: null, mode: "local" };
let termInputVerdictKey = null;
function linkLog(kind, detail) { logged.push({ k: kind, ...(detail || {}) }); }
function renderSizeChip() {}
function refreshTermInput() { renderTermInputState(); }
` + ["lineSyncShared", "termInputQueueNote", "sessionsRestoringNow", "termInputEnded",
     "termInputEndedWhy", "termInputLogVerdict", "noteSessionEnded"].map(slice).join("\n") + "\n"
  + (HAVE_REVIVE ? slice("reviveSession") : "function reviveSession(by, detail) {}\n")
  + ["shimEnded",
     "renderTermInputField", "renderTermInputState"].map(slice).join("\n") + `
Object.assign(exports, {
  termInputEnded, renderTermInputState, noteSessionEnded, reviveSession, shimEnded,
  ended: () => sessionEnded,
  origin: () => ({ by: sessionEndedBy, at: sessionEndedAt }),
  set: (o) => {
    if ("name" in o) currentName = o.name;
    if ("ended" in o) sessionEnded = o.ended;
    if ("snapshot" in o) snapshotName = o.snapshot;
    if ("pid" in o) attachedPid = o.pid;
    if ("rows" in o) sessionsCache = o.rows;
    if ("shared" in o) lineSync = { session: currentName, mode: o.shared ? "remote" : "local" };
    if ("restoring" in o) {
      sessionsBootPhase = o.restoring ? "restoring" : "ready";
      sessionsPollPartial = false;
    }
  },
});`
)(ctx, $, logged);

const ENDED = /^session ended/;
function paint(state) {
  ctx.set(state);
  ctx.renderTermInputState();
  return FIELD.placeholder;
}

/* --- a live socket: the plain line, whatever the record says ------------ */
check("a live socket shows the plain line",
      /^type for this session/.test(paint({
        name: "s1", ended: false, snapshot: null, pid: 100,
        rows: [{ name: "s1", status: "busy", pid: 100 }], shared: false })),
      FIELD.placeholder);
check("and no queued border", !classes.has("queued"));

/* --- ended, and the record agrees --------------------------------------- */
check("ended with an exited record says ended",
      ENDED.test(paint({ ended: true, rows: [{ name: "s1", status: "exited", pid: 100 }] })),
      FIELD.placeholder);
check("with the queued border", classes.has("queued"));

/* The exit frame arrives seconds before the next poll: the record still
   reads running for the very child that just ended. That is not a resume. */
check("ended with a stale running record for the same pid stays ended",
      ENDED.test(paint({ ended: true, rows: [{ name: "s1", status: "busy", pid: 100 }] })),
      FIELD.placeholder);
check("ended with a running record that has no pid stays ended",
      ENDED.test(paint({ ended: true, rows: [{ name: "s1", status: "idle" }] })),
      FIELD.placeholder);
check("ended with no record at all stays ended",
      ENDED.test(paint({ ended: true, rows: [] })), FIELD.placeholder);

/* --- the reported bug: resumed while the terminal was off screen ------- */
check("a resumed session (running record, new pid) shows the plain line",
      /^type for this session/.test(paint({
        ended: true, pid: 100, rows: [{ name: "s1", status: "busy", pid: 200 }] })),
      FIELD.placeholder);
check("and drops the queued border", !classes.has("queued"));
check("the starting status of a resume counts as running",
      !ENDED.test(paint({ ended: true, pid: 100,
                          rows: [{ name: "s1", status: "starting", pid: 201 }] })),
      FIELD.placeholder);
check("a shared line resumed shows the shared notice",
      /^shared with every browser/.test(paint({ ended: true, pid: 100, shared: true,
        rows: [{ name: "s1", status: "idle", pid: 200 }] })),
      FIELD.placeholder);
ctx.set({ shared: false });

/* A snapshot is drawn when the record said exited at attach time; it has no
   socket and no pid, so any running record behind it is a resume. */
check("a snapshot whose session came back shows the plain line",
      /^type for this session/.test(paint({
        ended: true, snapshot: "s1", pid: null,
        rows: [{ name: "s1", status: "busy", pid: 300 }] })),
      FIELD.placeholder);
check("a snapshot of a session still exited says ended",
      ENDED.test(paint({ ended: true, snapshot: "s1", pid: null,
                         rows: [{ name: "s1", status: "exited", pid: 300 }] })),
      FIELD.placeholder);
ctx.set({ snapshot: null });

/* Another session's record must not speak for this one. */
check("only the current session's record counts",
      ENDED.test(paint({ ended: true, pid: 100, rows: [
        { name: "s2", status: "busy", pid: 999 },
        { name: "s1", status: "exited", pid: 100 }] })),
      FIELD.placeholder);

/* --- an ended record the boot still owes a relaunch is not an ending ---
   (claunch-fa83c.3, found by the review of s7531-a) A delayed record reads
   exited like any other, and comingBack used to be set only by the missing
   record branch -- so a session the restore queue was about to start kept
   "session ended" on its line. The daemon's axis says the boot still owes
   it a relaunch (claunch-fa83c.1). */
for (const [state, label] of [["queued", "a delayed record in the restore queue"],
                              ["draining", "a record the drain left for the next boot"],
                              ["waking", "a queued relaunch in flight"]]) {
  const text = paint({ name: "s1", ended: true, pid: 100, snapshot: null, restoring: true,
    rows: [{ name: "s1", status: "exited", pid: 100, restart: { state, restarting: true } }] });
  check(`${label} says coming back`, /^session is coming back/.test(text) && !/ended/.test(text),
        text);
  check(`...with the queued border (${state})`, classes.has("queued"));
}
/* ...and a failed relaunch IS an ending: that is what failed means. */
check("a failed relaunch keeps the ended line",
      ENDED.test(paint({ name: "s1", ended: true, pid: 100, snapshot: null, restoring: false,
        rows: [{ name: "s1", status: "exited", pid: 100,
                 restart: { state: "failed", restarting: true } }] })),
      FIELD.placeholder);
/* A record off the axis keeps the old reading, ready boot or restoring:
   the record exists and says exited, so only the daemon's axis can turn
   that into "coming back". A kill, a hold or a crash during a restore must
   not be dressed up as a return (review of s7531-a, claunch-fa83c.3). */
for (const [record, label] of [
  [{ name: "s1", status: "exited", pid: 100 }, "a plain ended record"],
  [{ name: "s1", status: "exited", pid: 100, held_at: "t" }, "a person's hold"],
  [{ name: "s1", status: "exited", pid: 100, ended_by: { kind: "user" } }, "a kill"],
  [{ name: "s1", status: "exited", pid: 100, failed_at: "t" }, "an ordinary crash"],
  [{ name: "s1", status: "exited", pid: 100, archived_at: "t" }, "an archived record"],
]) {
  for (const restoring of [false, true]) {
    const text = paint({ name: "s1", ended: true, pid: 100, snapshot: null, restoring,
                         rows: [record] });
    check(`${label} off the axis says ended (restoring=${restoring})`,
          ENDED.test(text), text);
  }
}
ctx.set({ restoring: false });

/* --- a record the boot has not adopted yet is not an ending ------------
   (claunch-fa83c.2) A successor binds its port before it restores its fleet,
   so for a while after every restart `/api/sessions` answers without a row
   for a session that is still coming back. The socket is bound to the
   previous incarnation, so `sessionEnded` is true and there is no record:
   the page used to draw "session ended" over a session that had not ended.
   The roster's own word (`boot.phase`, or its `partial` flag) makes that
   window "not known yet", which the line says as "coming back". */
logged.length = 0;
const comingBack = paint({ name: "s1", ended: true, pid: 100, snapshot: null,
                            rows: [], restoring: true });
check("a record not read yet while the boot restores says coming back",
      /^session is coming back/.test(comingBack) && !/ended/.test(comingBack),
      comingBack);
check("...with the queued border", classes.has("queued"));
check("...and the title says the session is not ended",
      /not ended/.test(FIELD.title), FIELD.title);
check("...and the verdict is logged as the restoring branch",
      logged.some((e) => e.k === "input.verdict"
        && e.why === "record not read yet (the daemon is restoring)"
        && e.ended === false),
      logged.filter((e) => e.k === "input.verdict"));
/* The same answer without the boot's word is the old reading: no record
   under a ready boot is an ended session. */
check("the same answer with a ready boot still says ended",
      ENDED.test(paint({ restoring: false })), FIELD.placeholder);
check("...and the verdict is back to the no-record branch",
      logged.some((e) => e.k === "input.verdict" && e.why === "no record"
        && e.ended === true),
      logged.filter((e) => e.k === "input.verdict"));
ctx.set({ restoring: false });

/* --- the link log says which branch held the notice (claunch-ink90.1) --- */
/* The reports this answers are "session ended over a running session" after
   the fact: the log, not the screen, has to say which telling set the flag
   and which branch of termInputEnded kept the notice up. */
const verdicts = () => logged.filter((e) => e.k === "input.verdict");
logged.length = 0;
ctx.set({ name: "s9", ended: true, pid: 500, snapshot: null,
          rows: [{ name: "s9", status: "busy", pid: 500 }] });
ctx.renderTermInputState();
ctx.renderTermInputState();
ctx.renderTermInputState();
check("a held notice is logged with the branch that held it",
      verdicts().length === 1 && verdicts()[0].why === "record running, same pid"
        && verdicts()[0].ended === true && verdicts()[0].pid === 500
        && verdicts()[0].attached === 500 && verdicts()[0].status === "busy",
      verdicts());
ctx.set({ rows: [{ name: "s9", status: "idle" }] });
ctx.renderTermInputState();
check("a record without a pid is its own branch",
      verdicts().length === 2 && verdicts()[1].why === "record running, no pid", verdicts());
ctx.set({ rows: [{ name: "s9", status: "busy", pid: 501 }] });
ctx.renderTermInputState();
check("the release is logged too, with the record's new pid",
      verdicts().length === 3 && verdicts()[2].ended === false
        && verdicts()[2].why === "record running, new pid" && verdicts()[2].pid === 501,
      verdicts());
ctx.set({ rows: [] });
ctx.renderTermInputState();
check("no record is its own branch",
      verdicts().length === 4 && verdicts()[3].why === "no record", verdicts());
ctx.set({ ended: false, rows: [{ name: "s9", status: "busy", pid: 501 }] });
const before4 = verdicts().length;
ctx.renderTermInputState();
ctx.renderTermInputState();
check("a live socket writes no verdict", verdicts().length === before4, verdicts());

/* The telling that set the flag, and a repeat that does not move it. */
logged.length = 0;
ctx.set({ ended: false, pid: 600 });
ctx.noteSessionEnded("init", { status: "exited", code: 0 });
check("the first telling records its origin", ctx.origin().by === "init"
      && Number.isFinite(ctx.origin().at), ctx.origin());
check("and logs it with the socket's pid",
      logged.length === 1 && logged[0].k === "term.ended" && logged[0].by === "init"
        && logged[0].pid === 600 && logged[0].session === "s9" && logged[0].status === "exited",
      logged);
ctx.set({ ended: true });
ctx.noteSessionEnded("exit", { code: 0, again: true });
check("a repeated telling is logged but keeps the first origin",
      ctx.origin().by === "init" && logged.length === 2 && logged[1].by === "exit"
        && logged[1].again === true, [ctx.origin(), logged]);

/* A parked terminal keeps the origin on its own state for restoreTerminal. */
logged.length = 0;
const parked = { name: "s8", pid: 700, boot: "b1", exited: false };
ctx.shimEnded(parked, "exit", { code: 1 });
ctx.shimEnded(parked, "init", { status: "exited" });
check("a parked terminal records the first origin",
      parked.exited === true && parked.endedBy === "exit" && Number.isFinite(parked.endedAt),
      parked);
check("and logs every telling as parked",
      logged.length === 2 && logged.every((e) => e.k === "term.ended" && e.parked === true
        && e.session === "s8" && e.pid === 700), logged);

/* --- the reported bug (claunch-8d9fg): a live init never lifted it ------
   A snapshot of an ended session sets the flag, and the poll then replaces
   the snapshot with a live terminal once the record shows a running session
   — a fresh socket whose `init` says `exited: false`. The record still
   carries the same pid, so termInputEnded's "the poll lagging an exit frame"
   branch held the notice up over a running session for as long as the reader
   stayed on it. The link log from the report shows exactly that pair:

     term.init session="s1892" pid=2485880 status="busy" exited=false same=false
     input.verdict session="s1892" ended=true why="record running, same pid" by="snapshot"

   The daemon's own word for the child this socket is on has to lift it. */
logged.length = 0;
ctx.set({ name: "s1", ended: true, snapshot: null, pid: 2485880, shared: false,
          rows: [{ name: "s1", status: "busy", pid: 2485880 }] });
check("a snapshot's ended flag holds the notice over a same-pid running record",
      ENDED.test(paint({})), FIELD.placeholder);
ctx.reviveSession("init", { status: "busy" });
check("a live init lifts the ended flag", ctx.ended() === false, ctx.ended());
check("...and the line goes back to the plain placeholder",
      /^type for this session/.test(FIELD.placeholder) && !classes.has("queued"),
      [FIELD.placeholder, classes.has("queued")]);
check("...and the lift is logged with the telling it came from",
      logged.filter((e) => e.k === "term.revived").length === 1
        && logged.find((e) => e.k === "term.revived").by === "init"
        && logged.find((e) => e.k === "term.revived").session === "s1"
        && logged.find((e) => e.k === "term.revived").status === "busy",
      logged);
logged.length = 0;
ctx.reviveSession("init", { status: "busy" });
check("a live terminal is not logged again — there is nothing to lift",
      logged.length === 0, logged);
ctx.set({ ended: true, pid: 2485880,
          rows: [{ name: "s1", status: "idle", pid: 2485880 }] });
ctx.reviveSession("init", { status: "idle" });
check("a snapshot that ends again before an init is still lifted by the next one",
      ctx.ended() === false && /^type for this session/.test(FIELD.placeholder),
      FIELD.placeholder);
ctx.set({ ended: false, rows: [] });

/* The frame wiring: an `init` that says exited ends it, one that does not
   lifts it. Both are read off the shipped handler, which now lives in
   term-view.js; the page maps its two endings onto endSession/reviveSession. */
const viewHandler = viewSlice("handleFrame");
check("a live init revives the session line",
      /else onRevive\("init"/.test(viewHandler));
check("an exited init still ends it first",
      viewHandler.indexOf('ended("init"') < viewHandler.indexOf('onRevive("init"'));
check("...and the page hands those two endings to endSession and reviveSession",
      /onExit: \(by, detail\) => endSession\(by, detail\)/.test(src)
        && /onRevive: \(by, detail\) => reviveSession\(by, detail\)/.test(src));

/* Every place that sets the flag names its origin. */
for (const [fn, re] of [
  ["endSession", /noteSessionEnded\(by,/],
  ["snapshotAttach", /noteSessionEnded\("snapshot"\)/],
  ["restoreTerminal", /sessionEndedBy = b\.exited/],
  ["shimFrame", /shimEnded\(b, "init"[\s\S]*shimEnded\(b, "exit"/],
]) {
  check(`${fn} records what ended the session`, re.test(slice(fn)));
}
check("the init frame is logged with pid, boot and exited",
      /linkLog\("term\.init", \{[^}]*pid: pid\.get\(\)[^}]*exited: !!msg\.exited/.test(viewHandler)
        && /linkLog: \(kind, detail\) => \{[\s\S]{0,120}linkLog\(kind, detail\)/.test(src));
check("an init that says exited ends the session as \"init\"",
      /if \(msg\.exited\) ended\("init"/.test(viewHandler));
check("an exit frame ends the session as \"exit\"", /ended\("exit"/.test(viewHandler));

/* --- the poll repaints the line, on screen or not ----------------------- */
/* refreshSessions is too wide to slice into a stub world (its rail rebuild
   is railhold_check's subject); what this pins is that the repaint sits
   outside the on-screen-only reattach branches. */
const refresh = slice("refreshSessions");
const at = refresh.indexOf("renderTermInputState()");
check("refreshSessions repaints the session line", at >= 0);
const before = refresh.slice(0, at);
const opens = (before.match(/\{/g) || []).length;
const closes = (before.match(/\}/g) || []).length;
check("at the function's own level, not inside a reattach branch",
      opens - closes === 1, opens - closes);

/* --- every painter reads the reconciled state ---------------------------- */
for (const fn of ["refreshTermInput", "renderLineSync"]) {
  const body = slice(fn);
  check(`${fn} paints from termInputEnded`,
        /renderTermInputField\([\s\S]*termInputEnded\(\)\)/.test(body));
  check(`${fn} does not paint from the raw socket flag`,
        !/renderTermInputField\([^;]*sessionEnded\)/.test(body));
}

if (failures) {
  console.log(`${failures} session-line ended check(s) failed`);
  process.exit(1);
}
console.log("all session-line ended checks passed");
