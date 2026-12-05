/* The sidebar's tree ordering, run against the real byLineage from app.js.

   The rail is where a fleet is read, and the ordering is what makes it
   readable: parent before child, child indented under it. The interesting
   cases are the broken ones — a parent that was cleared away, a cycle from a
   hand-edited sessions.json — where the rule is that nothing may vanish. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

const a = src.indexOf("function byLineage(");
const b = src.indexOf("async function refreshSessions(");
if (a < 0 || b <= a) throw new Error("cannot locate byLineage in app.js");
const ctx = {};
// The slice runs the page's top-level calls too, and one of them reads the
// chip row by id: no row here, which that call treats as nothing to do.
new Function("exports", "BASE", "localStorage", "$",
  src.slice(a, b) + "\nexports.byLineage = byLineage;")(
    ctx, "/", { getItem: () => null, setItem() {} }, () => null
  );
const { byLineage } = ctx;

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got);
  const w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

const shape = (rows) => rows.map(([s, d]) => `${"  ".repeat(d)}${s.name}`);
const sessions = (...defs) =>
  defs.map((d) => (typeof d === "string" ? { name: d } : d));

/* the ordinary case: a lead, its workers, and a worker of its own */
check(
  "a subtree is indented under the session that spawned it",
  shape(byLineage(sessions(
    "lead",
    { name: "w1", parent: "lead" },
    { name: "w1a", parent: "w1" },
    { name: "w2", parent: "lead" },
    "solo",
  ))),
  ["lead", "  w1", "    w1a", "  w2", "solo"]
);

/* roots keep the order the API sent (name order), and so do siblings */
check(
  "children follow their parent, not the flat ordering",
  shape(byLineage(sessions(
    { name: "aaa", parent: "zzz" },
    "mmm",
    "zzz",
  ))),
  ["mmm", "zzz", "  aaa"]
);

/* a parent that is not in the list at all — its record was cleared, or the
   definition was hand-edited. The child is a root, never a dropped row. */
check(
  "a dangling parent makes its child a root",
  shape(byLineage(sessions("keep", { name: "orphan", parent: "gone" }))),
  ["keep", "orphan"]
);

/* The current rail hides archived records. A live child of an archived
   parent must be laid out against the visible tree, or it appears nested
   under whichever visible row happens to precede it — and the hidden parent
   is climbed THROUGH to the nearest visible ancestor, not cut loose
   (claunch-s8kwn). */
check(
  "a hidden parent is climbed through to its visible ancestor",
  shape(byLineage(
    sessions("lead", { name: "archived", parent: "lead", archived_at: "now" },
      { name: "child", parent: "archived" }),
    sessions("lead", { name: "child", parent: "archived" }),
  )),
  // Every record is still listed (the rail filters at draw time); what
  // matters is that `child` is indented under the visible ancestor.
  ["lead", "  child", "archived"]
);

/* The reported case (claunch-s8kwn): s7388-b-1 is the grandchild of s7388
   through s7388-b. With a state filter that hides s7388-b, the grandchild
   used to be promoted to a ROOT and drawn beside its grandparent; it must
   hang under the nearest visible ancestor instead, and the cut chain must be
   recorded so the row can say why it is shallower than its record. */
{
  const anchors = new Map();
  const resolved = new Map();
  const fleet = sessions(
    { name: "s7388" },
    { name: "s7388-b", parent: "s7388", status: "exited" },
    { name: "s7388-b-1", parent: "s7388-b" },
    { name: "s7388-s", parent: "s7388" },
  );
  const visible = fleet.filter((s) => s.status !== "exited");
  const got = byLineage(fleet, visible, anchors, resolved);
  check(
    "a grandchild of a filtered-out parent hangs under its grandparent",
    shape(got),
    ["s7388", "  s7388-b-1", "  s7388-s", "s7388-b"]
  );
  check(
    "the cut chain is recorded for the promoted row",
    anchors.get("s7388-b-1"),
    { parent: "s7388-b", anchor: "s7388" }
  );
  check(
    "an uncut row records no anchor",
    anchors.has("s7388-s"),
    false
  );
  check(
    "the effective edge travels for the per-bucket recount",
    resolved.get("s7388-b-1"),
    "s7388"
  );
}

/* Several hidden middles in a row: the climb crosses all of them. */
check(
  "the climb crosses more than one hidden parent",
  shape(byLineage(
    sessions(
      { name: "top" },
      { name: "mid1", parent: "top", status: "exited" },
      { name: "mid2", parent: "mid1", status: "exited" },
      { name: "leaf", parent: "mid2" },
    ),
    sessions({ name: "top" }, { name: "leaf", parent: "mid2" }),
  )),
  ["top", "  leaf", "mid1", "mid2"]
);

/* No visible ancestor at all: the row is a root, exactly as before — there
   is nothing to climb to, and the daemon's orphan marks describe it. */
check(
  "a chain with no visible ancestor stays a root",
  shape(byLineage(
    sessions(
      { name: "gone1", status: "exited" },
      { name: "gone2", parent: "gone1", status: "exited" },
      { name: "leaf", parent: "gone2" },
    ),
    sessions({ name: "leaf", parent: "gone2" }),
  )),
  ["gone1", "gone2", "leaf"]
);

/* A hidden record that names a cycle must not hang the climb. */
check(
  "a cycle among hidden parents still terminates",
  shape(byLineage(
    sessions(
      { name: "a", parent: "b", status: "exited" },
      { name: "b", parent: "a", status: "exited" },
      { name: "leaf", parent: "a" },
    ),
    sessions({ name: "leaf", parent: "a" }),
  )),
  ["a", "b", "leaf"]
);

/* self-parenthood and cycles: only sessions.json can produce these, and the
   listing still has to account for every session it was given */
check(
  "a session that is its own parent is a root",
  shape(byLineage(sessions({ name: "loop", parent: "loop" }))),
  ["loop"]
);
/* Nobody in a cycle is a root, so the walk never reaches them; the sweep
   afterwards lists each at depth 0. Flat is the honest answer here — there is
   no top to indent from — and it is what the CLI's _by_lineage prints too. */
check(
  "every session in a cycle is still listed",
  shape(byLineage(sessions(
    { name: "a", parent: "b" },
    { name: "b", parent: "a" },
    "c",
  ))),
  ["c", "a", "b"]
);

check("an empty list stays empty", byLineage([]), []);

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("lineage_check: ok");
