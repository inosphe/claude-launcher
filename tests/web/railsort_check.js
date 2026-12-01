/* The rail draws in one order (claunch-cnml9), run against the real helpers
   in app.js.

   The poll concatenates the live answer (creation order), the ended page
   (newest output first) and the stale rows neither answer carries (whatever
   order they entered the cache in), so the cache's order is two orders
   chained plus a tail with no key at all. The rail must not draw that: it
   draws live rows above ended rows, then each by its newest output, then by
   name (railOrderKey). A row none of the polls answered is not special -- it
   ranks by its own `last_output_at`, not by where it was inserted.

   Under a project pick the rail also pulls in lineage kin. That reordering
   must not undo the key: a family stands where its best-ranked member
   stands, so a live session is not dragged down to an ended ancestor's
   place. */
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
].join("\n"))(ctx);
const { railSessions, railOrderKey } = ctx;

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}
const names = (list) => list.map((s) => s.name);

/* The three sources of the cache, in the order the poll assembles them:
   the live answer, the ended page, and rows no poll answers any more. */
const LIVE_A = { name: "s-new-run", status: "running",
                 last_output_at: "2026-12-01T06:20:00Z" };
const LIVE_B = { name: "s-old-run", status: "running",
                 last_output_at: "2026-12-01T01:00:00Z" };
const LIVE_C = { name: "s-noout", status: "running" };
const ENDED_A = { name: "s-e1", status: "exited",
                  last_output_at: "2026-12-01T06:26:41Z" };
const ENDED_B = { name: "s-e2", status: "exited",
                  last_output_at: "2026-11-30T22:18:00Z" };
/* The stale row: its own output is recent, its insertion place is third. */
const STALE = { name: "s-stale", status: "exited",
                last_output_at: "2026-12-01T06:25:00Z" };
const CACHE = [LIVE_A, LIVE_B, LIVE_C, ENDED_A, ENDED_B, STALE];

/* ---- no project pick: one key over every row ------------------------- */
check("live rows first, by newest output; a row with no output after them",
  names(railSessions(CACHE)),
  ["s-new-run", "s-old-run", "s-noout", "s-e1", "s-stale", "s-e2"]);
check("a stale row ranks by its own output, not by its insertion place",
  names(railSessions([LIVE_A, LIVE_B, LIVE_C, ENDED_A, ENDED_B, STALE]))
    .indexOf("s-stale") < names(railSessions(CACHE)).indexOf("s-e2"), true);
{
  const drawn = railSessions(CACHE);
  let monotone = true;
  for (let i = 1; i < drawn.length; i++) {
    const a = railOrderKey(drawn[i - 1]), b = railOrderKey(drawn[i]);
    const cmp = a[0] !== b[0] ? a[0] - b[0]
      : a[1] !== b[1] ? (a[1] < b[1] ? -1 : 1)
        : (a[2] < b[2] ? -1 : a[2] > b[2] ? 1 : 0);
    if (cmp > 0) monotone = false;
  }
  check("adjacent rows never go backwards under the key", monotone, true);
}
check("rows with equal keys fall back to the name",
  names(railSessions([
    { name: "b", status: "running", last_output_at: "2026-12-01T06:00:00Z" },
    { name: "a", status: "running", last_output_at: "2026-12-01T06:00:00Z" },
  ])), ["a", "b"]);
check("the session's name is the last tiebreak even without output",
  names(railSessions([
    { name: "y", status: "running" }, { name: "x", status: "running" },
  ])), ["x", "y"]);

/* ---- a project pick keeps the key through lineage --------------------- */
/* An ended ancestor filed under another project, and a live claunch child
   whose output is the newest on the rail. Ordering by the root's place would
   put the family at the very bottom -- the bug this harness pins. */
const ANCESTOR = { name: "s-deep", project: "default", status: "exited",
                   last_output_at: "2026-11-19T17:00:00Z" };
const CHILD = { name: "s-child", parent: "s-deep", project: "claunch",
                status: "running", last_output_at: "2026-12-01T06:30:00Z" };
const BUSY = { name: "s-busy", project: "claunch", status: "running",
               last_output_at: "2026-12-01T06:00:00Z" };
const ENDED = { name: "s-ended", project: "claunch", status: "exited",
                last_output_at: "2026-12-01T06:10:00Z" };
ctx.pick("claunch");
check("the live child places the family, not the ended ancestor",
  names(railSessions([BUSY, ANCESTOR, ENDED, CHILD])),
  ["s-child", "s-deep", "s-busy", "s-ended"]);
check("the live child is above every ended row it should outrank",
  names(railSessions([BUSY, ANCESTOR, ENDED, CHILD])).indexOf("s-child") <
    names(railSessions([BUSY, ANCESTOR, ENDED, CHILD])).indexOf("s-ended"),
  true);
ctx.pick("");

/* A cycle in parent links must still draw (and not loop). */
const CYCLE = [
  { name: "loop-a", parent: "loop-b", status: "running" },
  { name: "loop-b", parent: "loop-a", status: "running" },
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
