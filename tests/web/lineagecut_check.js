/* A row drawn under its grandparent because the state filter hides the
   session between them (claunch-s8kwn), run against the real helpers in
   app.js.

   The report: `s7388-b-1` is the grandchild of `s7388` through `s7388-b`.
   With a filter that hides `s7388-b` (exited), the grandchild was promoted
   to a ROOT and drawn beside its grandparent, so it read as no descendant
   of `s7388` at all. `byLineage` now climbs through hidden records to the
   nearest VISIBLE ancestor.

   The indent alone is not enough to tell the truth: at the grandparent's
   child depth it claims a direct spawn. So the cut chain travels beside the
   rows (`lineageAnchors`, `lineageParents`) for the row builder to mark.

   Held here: on the rail the row is CLIMBED (not a root), the cut chain is
   recorded for exactly the rows the filter cut, and grouping does not undo
   the climb. This file slices only `byLineage` / `regroupDepths` /
   `sessionGroupRows`, so it holds the MODEL. What the row builder actually
   draws from the anchors -- the `lineage-cut` class, both data attributes,
   the title -- is held by `railfilterdraw_check.js`, which runs the real
   `refreshSessions` over this same family and reads the DOM it produces.
   That file also holds the rowSignature entry for the anchor, with the two
   polls that keep a row at one depth while its chain changes. Neither
   assertion lives here, and deleting either the mark block or that
   signature line reddens only that file. */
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

const rooms = [{ name: "claunch", members: [] }];
const member = (session) =>
  ({ local: true, session, handle: session, role: "worker", roles: ["worker"] });
const inMesh = (...names) => { rooms[0].members = names.map(member); };

const ctx = {};
new Function("exports", "meshCache",
  [
    slice("byLineage"), slice("regroupDepths"), slice("sessionGroupRows"),
    slice("sessionGroupValue"), slice("sessionMeshGroup"),
    slice("sessionWorkspaceGroup"), slice("sessMeshes"),
    "exports.byLineage = byLineage;",
    "exports.regroupDepths = regroupDepths;",
    "exports.sessionGroupRows = sessionGroupRows;",
  ].join("\n"))(ctx, rooms);
const { byLineage, regroupDepths, sessionGroupRows } = ctx;

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

/* The reported family: grandparent, the hidden middle, and the grandchild. */
const family = () => [
  { name: "s7388" },
  { name: "s7388-b", parent: "s7388", status: "exited" },
  { name: "s7388-b-1", parent: "s7388-b" },
  { name: "s7388-s", parent: "s7388" },
];
const liveOnly = (rows) => rows.filter((s) => s.status !== "exited");

/* ---- the reported case ------------------------------------------------ */

{
  const anchors = new Map();
  const resolved = new Map();
  const rows = byLineage(family(), liveOnly(family()), anchors, resolved);
  const at = new Map(rows.map(([s, d]) => [s.name, d]));

  check("the grandchild is not a root", at.get("s7388-b-1"), 1);
  check("...it sits under the visible grandparent, one level in",
        at.get("s7388"), 0);
  check("...beside the grandparent's own visible child, at the same depth",
        at.get("s7388-b-1"), at.get("s7388-s"));
  check("the cut chain names both the hidden parent and the visible anchor",
        anchors.get("s7388-b-1"),
        { parent: "s7388-b", anchor: "s7388" });
  check("a row whose own parent is visible records no cut",
        anchors.has("s7388-s"), false);
  check("the effective edge points at the anchor, not the hidden record",
        resolved.get("s7388-b-1"), "s7388");
  check("the hidden record itself is still listed, at the top",
        at.get("s7388-b"), 0);
}

/* ---- grouping must not undo the climb -------------------------------- */

{
  inMesh("s7388", "s7388-b-1", "s7388-s");
  const anchors = new Map();
  const resolved = new Map();
  const entries = byLineage(family(), liveOnly(family()), anchors, resolved);
  const grouped = sessionGroupRows(entries, ["mesh"], 0, null, [], resolved);
  const depths = new Map(grouped.filter((r) => r.type === "session")
    .map((r) => [r.session.name, r.depth]));
  check("inside its mesh bucket the grandchild keeps the climbed depth",
        depths.get("s7388-b-1"), 1);
  /* The same rows WITHOUT the effective edges are what a caller that forgot
     to pass the map gets: the record's own parent is hidden, so the depth
     falls back to 0 and the climbed indentation is lost. Pinned because a
     silent return to the reported bug looks exactly like this. */
  const regrouped = regroupDepths(entries);
  check("...and without the edge map the climb IS lost (the guard the map exists for)",
        regrouped.find(([s]) => s.name === "s7388-b-1")[1], 0);
}

/* ---- more than one hidden middle ------------------------------------- */

{
  const rows = [
    { name: "top" },
    { name: "mid1", parent: "top", status: "exited" },
    { name: "mid2", parent: "mid1", status: "exited" },
    { name: "leaf", parent: "mid2" },
  ];
  const anchors = new Map();
  const laid = byLineage(rows, rows.filter((s) => s.status !== "exited"),
                         anchors);
  const at = new Map(laid.map(([s, d]) => [s.name, d]));
  check("a two-deep hidden chain is still climbed through", at.get("leaf"), 1);
  check("...and the cut records the direct parent it lost",
        anchors.get("leaf"), { parent: "mid2", anchor: "top" });
}

/* ---- no visible ancestor: a root, as before -------------------------- */

{
  const rows = [
    { name: "gone", status: "exited" },
    { name: "leaf", parent: "gone" },
  ];
  const anchors = new Map();
  const laid = byLineage(rows, rows.filter((s) => s.status !== "exited"),
                         anchors);
  const at = new Map(laid.map(([s, d]) => [s.name, d]));
  check("with nothing visible above it the row stays a root", at.get("leaf"), 0);
  check("...and no cut is recorded for it", anchors.has("leaf"), false);
}

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("lineagecut_check: ok");
