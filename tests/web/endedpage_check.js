/* The rail's ended rows come from a cursor page of their own (claunch-9d4ll).

   The live poll (`view=rail&state=current`) no longer carries exited rows:
   they are the hundreds of rows whose built readings were most of the
   list's cost, and the daemon stopped answering them on the five-second
   poll. The rail still draws them, so `refreshSessions` asks for one page of
   `state=ended` per poll, walks the cursor across polls, and keeps what it
   already read until a later page replaces it.

   Three things here fail silently and separately:

   - the page's path. It has to name `state=ended` in the literal (every
     in-tree list read names its set: tests/test_session_list_state_calls.py)
     and carry the cursor only when one exists.
   - the throttle. Once the last page is read, the walk restarts after
     ENDED_REFRESH_MS; asking every poll instead would pay for the whole
     ended set five times a minute, which is the cost this change removes.
   - the merge into `sessionsCache`. The poll's filter keeps every cached
     record outside its own category -- and the ended rows are outside it by
     definition now, which is exactly why they survive between polls. A
     filter that dropped them would empty the rail's ended rows one poll
     after they arrived, with nothing failing.

   The merge is read out of the shipped source and evaluated here, so a
   change to it moves this harness with it. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name}`);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* The three constants and the two globals the page keeps beside the page
   reader, as the page declares them. */
function decl(pattern) {
  const m = src.match(new RegExp(pattern, "m"));
  if (!m) throw new Error(`cannot locate ${pattern}`);
  return m[0] + "\n";
}

/* The cache merge, sliced out of refreshSessions: the rows a poll writes,
   whose whole subject is which cached records survive it. Since
   claunch-ngj1f the rows are built into `cacheRows` and then handed to
   railSortByOrder; the ordering is railsort_check.js's subject, so this
   harness runs the block with the identity sort and reads membership. */
function mergeBlock() {
  const anchor = src.indexOf("!incomingNames.has(s.name)");
  if (anchor < 0) throw new Error("cannot locate the sessionsCache merge");
  const a = src.lastIndexOf("const cacheRows = [", anchor);
  if (a < 0) throw new Error("cannot locate the sessionsCache merge");
  const b = src.indexOf("cacheRows;", anchor);
  if (b < 0) throw new Error("unbalanced sessionsCache merge");
  return src.slice(a, b + "cacheRows;".length);
}

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

/* ---- the page reader ---------------------------------------------------- */
const calls = [];
let nowMs = 1_000_000;
const realNow = Date.now;
Date.now = () => nowMs;

function makeReader(answers) {
  const ctx = { endedCursor: null, endedRestartAt: 0 };
  const api = async (url) => {
    calls.push(url);
    const answer = answers.shift();
    if (answer === "error") throw new Error("boom");
    return { ok: answer !== "bad", json: async () => answer || {} };
  };
  new Function(
    "exports", "api", "endedCursorInit",
    decl("const ENDED_PAGE_SIZE = \\d+;")
    + decl("const ENDED_REFRESH_MS = [^;]+;")
    + decl("let endedCursor = [^;]+;")
    + decl("let endedRestartAt = [^;]+;")
    + slice("railEndedPage")
    + `
Object.assign(exports, {
  run: railEndedPage,
  cursor: () => endedCursor,
  restartAt: () => endedRestartAt,
});`
  )(ctx, api, null);
  return ctx;
}

async function main() {
  /* ---- the path and the cursor ---------------------------------------- */
  calls.length = 0;
  const reader = makeReader([
    { sessions: [{ name: "e1" }, { name: "e2" }], next_cursor: "c1" },
    { sessions: [{ name: "e3" }], next_cursor: null },
  ]);
  const size = Number(src.match(/const ENDED_PAGE_SIZE = (\d+);/)[1]);
  const first = await reader.run();
  check("first page asks state=ended with the page size",
        calls[0], `/api/sessions?view=rail&state=ended&limit=${size}`);
  check("first page is what the daemon answered",
        first.map((s) => s.name), ["e1", "e2"]);
  check("the cursor is kept", reader.cursor(), "c1");

  const second = await reader.run();
  check("the walk carries the cursor",
        calls[1], `/api/sessions?view=rail&state=ended&limit=${size}&cursor=c1`);
  check("the last page clears the cursor", reader.cursor(), null);

  /* ---- the restart throttle ------------------------------------------- */
  const afterLast = await reader.run();
  check("no request inside the rest window", calls.length, 2);
  check("an empty page inside the window", afterLast, []);
  nowMs += 60 * 1000;
  const reader2 = makeReader([{ sessions: [{ name: "late" }], next_cursor: null }]);
  await reader2.run();
  check("the walk restarts after ENDED_REFRESH_MS",
        calls.length, 3);
  check("the restarted walk starts from the first page",
        calls[2], `/api/sessions?view=rail&state=ended&limit=${size}`);

  /* ---- an answer that is not a page ----------------------------------- */
  const reader3 = makeReader(["bad", "error"]);
  check("a refused page answers with no rows", await reader3.run(), []);
  check("a throw answers with no rows", await reader3.run(), []);

  /* ---- the merge into the cache --------------------------------------- */
  const matchesPollState = (s) =>
    !s.archived_at && s.status !== "exited";
  /* `partial` is the roster's "not the whole fleet yet" flag
     (claunch-fa83c.2): a partial answer keeps every row it does not list,
     which partialpoll_check.js holds. Here it is false -- this file is about
     what a whole answer does with the pages. */
  const merge = new Function(
    "incoming", "ended", "sessionsCache", "matchesPollState",
    "incomingNames", "endedNames", "railSortByOrder", "partial",
    mergeBlock() + "\nreturn sessionsCache;"
  );
  const cached = [
    { name: "live-old", status: "running" },      // replaced by incoming
    { name: "gone", status: "exited" },           // kept: not on any page
    { name: "e1-old", status: "exited" },         // replaced by the new page
    { name: "arch", status: "exited", archived_at: "x" },  // kept for its tab
  ];
  const incoming = [{ name: "live-old", status: "running" },
                    { name: "live-new", status: "running" }];
  const ended = [{ name: "e1-old", status: "exited", note: "fresh" },
                 { name: "e2", status: "exited" }];
  const names = (rows) => rows.map((r) => r.name);
  const merged = merge(incoming, ended, cached, matchesPollState,
                       new Set(names(incoming)), new Set(names(ended)),
                       (rows) => rows, false);
  check("every answered row and the off-page survivors share one cache",
        [...names(merged)].sort(),
        ["arch", "e1-old", "e2", "gone", "live-new", "live-old"]);
  check("the page's copy of a row replaces the cached one",
        merged.find((r) => r.name === "e1-old").note, "fresh");
  check("cached ended rows off this page survive",
        names(merged).includes("gone"), true);
  check("an archived record opened in a tab survives",
        names(merged).includes("arch"), true);

  Date.now = realNow;
  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("endedpage_check ok");
}

main().catch((err) => {
  console.error(err && err.stack || err);
  process.exit(1);
});
