/* The rail draws in one order, and the cache is written in it (claunch-ngj1f),
   run against the real helpers in app.js.

   The order is the creation order: `created_at` ascending, the name when two
   sessions were born in the same instant. Ended rows take their place under
   that same key -- an exited session is not moved below the ones still
   running, which is how the rail drew before claunch-cnml9 gave the exit
   state an axis of its own. The poll concatenates the live answer, the ended
   page and the stale rows neither answered, so the cache's insertion order
   is three orders chained plus a tail with no key at all; `refreshSessions`
   sorts it at the assignment (claunch-ngj1f), so every consumer of the cache
   -- the rail, the grid, the workspace rule form -- reads the same order.

   The poll half below is extracted from the real `refreshSessions` body and
   run with the cache write intact, not re-implemented here: a poll that stops
   sorting, or sorts something else, fails it.

   Under a project pick the rail also pulls in lineage kin. That reordering
   must not undo the key: a family stands where its best-ranked member stands,
   so a live session is not dragged down to an ended ancestor's place. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

const ctx = {};
new Function("exports", [
  "let currentProject = '';",
  slice("recordProject"), slice("sessionInCurrentProject"),
  slice("lineageDescendants"), slice("lineageAncestors"),
  slice("railOrderKey"), slice("railSortByOrder"), slice("railSessions"),
  "exports.pick = (p) => { currentProject = p; };",
  "exports.railSessions = railSessions;",
  "exports.railOrderKey = railOrderKey;",
  "exports.railSortByOrder = railSortByOrder;",
].join("\n"))(ctx);
const { railSessions, railOrderKey, railSortByOrder } = ctx;

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}
const names = (list) => list.map((s) => s.name);

/* ---- the key: creation order, ended rows in place --------------------- */
/* The three sources of the cache, in the order the poll assembles them: the
   live answer (what the daemon lists), the ended page (its own cursor walk)
   and rows no poll answers any more. Creation order is not either answer's
   order: the ended page is newest-output-first, and the stale tail is
   whatever order those rows entered the cache in. */
const LIVE_OLD = { name: "s-old-run", status: "running",
                   created_at: "2026-12-01T01:00:00Z",
                   last_output_at: "2026-12-01T06:20:00Z" };
const LIVE_NEW = { name: "s-new-run", status: "running",
                   created_at: "2026-12-01T06:20:00Z",
                   last_output_at: "2026-12-01T06:21:00Z" };
const ENDED_MID = { name: "s-e1", status: "exited",
                    created_at: "2026-12-01T03:00:00Z",
                    last_output_at: "2026-12-01T06:26:41Z" };
const ENDED_FIRST = { name: "s-e2", status: "exited",
                      created_at: "2026-11-30T22:18:00Z",
                      last_output_at: "2026-11-30T22:18:00Z" };
/* The stale row: born between the two live rows, kept at the tail of the
   assembly because neither answer carries it any more. */
const STALE = { name: "s-stale", status: "exited",
                created_at: "2026-12-01T02:00:00Z",
                last_output_at: "2026-12-01T06:25:00Z" };
const ASSEMBLY = [LIVE_NEW, LIVE_OLD, ENDED_MID, ENDED_FIRST, STALE];

check("creation order, oldest first",
  names(railSessions(ASSEMBLY)),
  ["s-e2", "s-old-run", "s-stale", "s-e1", "s-new-run"]);
check("an ended row keeps its place among the live ones",
  names(railSessions([ENDED_FIRST, LIVE_OLD, LIVE_NEW])),
  ["s-e2", "s-old-run", "s-new-run"]);
check("a stale row ranks by its creation, not by its insertion place",
  names(railSessions([STALE, LIVE_OLD])), ["s-old-run", "s-stale"]);
check("output on the row does not move it",
  names(railSessions([
    { name: "z-busy", status: "running", created_at: "2026-12-01T05:00:00Z",
      last_output_at: "2026-12-01T06:59:00Z" },
    { name: "a-quiet", status: "running", created_at: "2026-12-01T04:00:00Z" },
  ])), ["a-quiet", "z-busy"]);
check("the exit state on the row does not move it",
  names(railSessions([
    { name: "b-live", status: "running", created_at: "2026-12-01T05:00:00Z" },
    { name: "a-ended", status: "exited", created_at: "2026-12-01T04:00:00Z" },
  ])), ["a-ended", "b-live"]);
check("rows born in the same instant fall back to the name",
  names(railSessions([
    { name: "b", status: "running", created_at: "2026-12-01T06:00:00Z" },
    { name: "a", status: "running", created_at: "2026-12-01T06:00:00Z" },
  ])), ["a", "b"]);
check("a row with no readable birth ranks after the ones that have one",
  names(railSessions([
    { name: "no-birth", status: "exited" },
    { name: "born", status: "running", created_at: "2026-12-01T06:00:00Z" },
  ])), ["born", "no-birth"]);
{
  const drawn = railSessions(ASSEMBLY);
  let monotone = true;
  for (let i = 1; i < drawn.length; i++) {
    const a = railOrderKey(drawn[i - 1]), b = railOrderKey(drawn[i]);
    const cmp = a[0] !== b[0] ? (a[0] < b[0] ? -1 : 1)
      : (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0);
    if (cmp > 0) monotone = false;
  }
  check("adjacent rows never go backwards under the key", monotone, true);
}

/* ---- the poll writes the cache in that order -------------------------- */
/* The cache write, taken out of the real poll body and run as it stands:
   the two answers, the stale rows this read does not own, then the sort.
   Anchors are the words the poll uses -- the bounds and the assignment. */
let pollOk = false, pollWhy = "";
{
  const start = src.indexOf("async function refreshSessions(");
  let body = "";
  if (start >= 0) {
    let depth = 0;
    for (let j = src.indexOf("{", start); j < src.length; j++) {
      if (src[j] === "{") depth++;
      else if (src[j] === "}") { depth--; if (!depth) { body = src.slice(start, j + 1); break; } }
    }
  }
  const from = body.indexOf("const incomingNames = new Set(incoming.map");
  const to = body.indexOf("cacheRows;", from);
  if (start < 0) pollWhy = "no refreshSessions";
  else if (from < 0) pollWhy = "no incomingNames in the poll";
  else if (to < 0) pollWhy = "no cacheRows write in the poll";
  else {
    const build = body.slice(from, to + "cacheRows;".length);
    /* `partial` is the roster's "not the whole fleet yet" flag
       (claunch-fa83c.2): a partial answer keeps every row it does not list.
       This harness is about the order, so it runs the whole-answer branch. */
    const run = new Function(
      "incoming", "ended", "sessionsCache", "matchesPollState",
      "railSortByOrder", "partial",
      `${build}\nreturn sessionsCache;`
    );
    /* A cached archived row the poll does not own, and one that does (it
       came back inside this read) with the same shape as the answers. The
       poll keeps what its category does not cover and drops the rest
       (`matchesPollState`), which is the stub below. */
    const archived = { name: "s-archived", status: "exited", archived_at: "x",
                       created_at: "2026-12-01T02:00:00Z" };
    const owned = { name: "s-old-run", status: "running", created_at: "2026-12-01T09:00:00Z" };
    const rows = run(
      [LIVE_NEW, LIVE_OLD], [ENDED_MID],
      [archived, owned], (s) => !s.archived_at,
      railSortByOrder, false
    );
    check("the poll writes the cache in creation order, ended rows mixed in",
      names(rows),
      names(railSortByOrder(rows)));
    check("...with a stale row interleaved, not appended",
      names(rows), ["s-old-run", "s-archived", "s-e1", "s-new-run"]);
    check("...and the owned cached row replaced by the answer's row",
      rows.filter((s) => s.name === "s-old-run").length, 1);
    pollOk = true;
  }
}
if (!pollOk) {
  console.error(`FAIL the poll's cache write\n  ${pollWhy}`);
  failures++;
}

/* ---- a project pick keeps the key through lineage --------------------- */
/* An ended ancestor filed under another project, and a live claunch child
   born after it. Ordering by the root's place would put the family at the
   very bottom -- the bug this harness pins. */
const ANCESTOR = { name: "s-deep", project: "default", status: "exited",
                   created_at: "2026-11-19T17:00:00Z" };
const CHILD = { name: "s-child", parent: "s-deep", project: "claunch",
                status: "running", created_at: "2026-11-21T10:00:00Z" };
const BUSY = { name: "s-busy", project: "claunch", status: "running",
               created_at: "2026-11-20T09:00:00Z" };
const ENDED = { name: "s-ended", project: "claunch", status: "exited",
                created_at: "2026-11-18T09:00:00Z" };
ctx.pick("claunch");
check("the live child places the family, not the ended ancestor",
  names(railSessions([BUSY, ANCESTOR, ENDED, CHILD])),
  ["s-ended", "s-deep", "s-child", "s-busy"]);
ctx.pick("");

/* A cycle in parent links must still draw (and not loop). */
const CYCLE = [
  { name: "loop-a", parent: "loop-b", status: "running",
    created_at: "2026-12-01T01:00:00Z" },
  { name: "loop-b", parent: "loop-a", status: "running",
    created_at: "2026-12-01T02:00:00Z" },
];
check("a parent cycle draws both rows", names(railSessions(CYCLE)),
  ["loop-a", "loop-b"]);
ctx.pick("default");
check("...also under a project pick", names(railSessions(CYCLE)),
  ["loop-a", "loop-b"]);
ctx.pick("");

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("railsort checks passed");
