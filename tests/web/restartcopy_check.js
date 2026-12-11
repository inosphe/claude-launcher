/* A restarting session is not an ended one — the rail copy (claunch-fa83c.3).

   The rail drew two lines for the same session during a restart: the row's
   meta line said "held by daemon [restart] · queued 48/84 · …" — an ending
   and a return in one sentence — and the terminal's input line said "session
   ended" over a session the next boot was about to start. Both are pinned
   here against the shipped functions, sliced out of app.js.

   The daemon's side of this contract is `restart` on the row
   (claunch-fa83c.1, tests/test_restart_axis.py). This file pins what the
   page makes of it, and that a row without it reads exactly as it did. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  process.env.RESTARTCOPY_APP_JS || path.join(
    __dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

const ctx = {};
new Function(
  "exports",
  ["actorWho", "restartLabel", "railEndedText", "railCreatedText", "spawnGateSetup",
   "restoreEtaText", "restoreQueueText", "railMetaText", "profileHarnessLabel",
   "termInputQueueNote"]
    .map(slice).join("\n") + `
Object.assign(exports, { restartLabel, railEndedText, railMetaText, termInputQueueNote });
`
)(ctx);

const row = (extra) => Object.assign({
  name: "s1", status: "exited", harness: "claude", profile: "p",
  ended_by: { kind: "daemon", reason: "restart" },
}, extra);

/* --- the rail row ------------------------------------------------------- */
const drain = row({ restart: { state: "draining", restarting: true, will_restore: true } });
const drainText = ctx.railMetaText(drain);
check("a drain does not read as an ending", !/held by|killed by|exit /.test(drainText), drainText);
check("a drain says what it is doing", /restoring/.test(drainText), drainText);
/* The exit code is the drain's own fact (`ended_by` names the daemon's
   restart), and a row that will come back has no business showing it. */
check("...and does not show the drain's exit code", !/exit /.test(drainText), drainText);

const queuedRow = row({
  held_at: "t", delayed_at: "t",
  restore_queue: { rank: 48, total: 84, ahead: 12, eta_seconds: 120 },
  restart: { state: "queued", restarting: true },
});
const queuedText = ctx.railMetaText(queuedRow);
check("a queued row says where it is in line", /queued 48\/84/.test(queuedText), queuedText);
check("and does not read as a hold or a kill",
      !/held|killed|^exit /.test(queuedText), queuedText);
check("and says it once, not twice",
      (queuedText.match(/queued 48\/84/g) || []).length === 1, queuedText);

const failedRow = row({ exit_code: 1, failed_at: "t",
                        restart: { state: "failed", restarting: true } });
const failedText = ctx.railMetaText(failedRow);
check("a failed restore keeps its exit code", /restore failed/.test(failedText)
      && /exit 1/.test(failedText), failedText);

/* A row the daemon does not put on the axis is byte-for-byte what it was:
   the old page's answer for the same two rows, character for character. */
check("an ordinary daemon restart row without the axis is unchanged",
      ctx.railMetaText(row({})) === "killed by daemon · exit ? · p/claude",
      ctx.railMetaText(row({})));
const plainQueued = { name: "s2", status: "exited", harness: "claude",
                      held_at: "t", delayed_at: "t", ended_by: { kind: "daemon" } };
check("an ordinary delayed row without the axis still says held by",
      ctx.railMetaText(plainQueued) === "held by daemon · queued to start · claude",
      ctx.railMetaText(plainQueued));
check("restartLabel is empty off the axis", ctx.restartLabel({})=== "" &&
      ctx.restartLabel({ restart: { state: "none" } }) === "");

/* --- the terminal line -------------------------------------------------- */
check("an ended session still says ended",
      /^session ended/.test(ctx.termInputQueueNote(true)), ctx.termInputQueueNote(true));
check("a session coming back says so",
      /^session is coming back/.test(ctx.termInputQueueNote(true, true)),
      ctx.termInputQueueNote(true, true));
check("and not that it ended",
      !/ended/.test(ctx.termInputQueueNote(true, true)),
      ctx.termInputQueueNote(true, true));
check("a live session has no note", ctx.termInputQueueNote(false) === "");

if (failures) {
  console.log(`${failures} restart-copy check(s) failed`);
  process.exit(1);
}
console.log("all restart-copy checks passed");
