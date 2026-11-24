/* The orphan decision of a top-level rail row, without a browser
   (claunch-1u6u6.1 sample; the browser harness is railorphan_browser.cjs).

   railOrphanOf reads the daemon's marks (claunch-ikiys, claunch-pxir7.2):
   `orphan_of` is a parent whose record was removed; `parent_not_listed` with
   `parent_state` is a parent outside the read's scope and why. The same
   session rows as the browser harness, and the same tag titles it asserts.

   What this does not cover, and the browser harness still does: that the
   row builder in refreshSessions puts the `orphan` class, `data-orphan-of`
   and the "고아" tag on the row; that the rail filter drops a held parent;
   that a child of a dropped parent is drawn at the top level untagged. Those
   are the page's composition, not a function this file can call. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const src = fs.readFileSync(
  path.join(__dirname, "../../src/claude_launcher/web/static/app.js"), "utf8");
const from = src.indexOf("function railOrphanOf(s) {");
const to = src.indexOf("\n}\n", from);
assert.ok(from >= 0 && to > from, "cannot locate railOrphanOf in app.js");
const ctx = vm.createContext({});
vm.runInContext(src.slice(from, to + 2), ctx);
const railOrphanOf = ctx.railOrphanOf;

const base = { status: "idle", cwd: "/repo", harness: "claude", model: "opus" };
const rows = {
  lead: { ...base, name: "lead" },
  w1: { ...base, name: "w1", parent: "lead" },
  kid: { ...base, name: "kid", orphan_of: "gone" },
  stray: { ...base, name: "stray", parent: "archived-one",
           parent_not_listed: "archived-one", parent_state: "archived" },
  solo: { ...base, name: "solo" },
  awake: { ...base, name: "awake", parent: "sleeper" },
};
const plain = (v) => (v === null ? null : { parent: v.parent, title: v.title });

assert.deepEqual(plain(railOrphanOf(rows.kid)),
  { parent: "gone", title: "orphan: parent gone was removed" },
  "the daemon's orphan record is an orphan");
assert.deepEqual(plain(railOrphanOf(rows.stray)),
  { parent: "archived-one",
    title: "orphan: parent archived-one is archived (not among the current sessions)" },
  "a parent the daemon marked outside the scope makes its child an orphan");
for (const name of ["lead", "solo", "w1", "awake"]) {
  assert.equal(railOrphanOf(rows[name]), null, `${name} is not an orphan`);
}

// The reasons the browser fixture does not reach.
assert.equal(plain(railOrphanOf({ name: "a", parent_not_listed: "p", parent_state: "exited" })).title,
  "orphan: parent p has exited (not among the listed sessions)");
assert.equal(plain(railOrphanOf({ name: "a", parent_not_listed: "p",
                                  parent_state: "other-project" })).title,
  "orphan: parent p is in another project");
// A parent left out only by a mesh or name filter still exists.
assert.equal(railOrphanOf({ name: "a", parent_not_listed: "p", parent_state: "filtered" }), null);
// A row never names itself as its lost parent.
assert.equal(railOrphanOf({ name: "a", parent_not_listed: "a", parent_state: "archived" }), null);

console.log("railorphan_check: ok");
