/* The mesh rail poll is conditional, and a `since` answer is merged
   (claunch-o5yp4, the client half of the daemon's rail contract).

   Two failures this holds against, both silent:

   - a `304` treated as an answer. The daemon sends it with no body when the
     version in hand is still the state's; a poll that assigned the (missing)
     body onto `meshPollData` would empty the rail, and every mesh's members
     with it -- the mesh picker reads them from there. The poll must return
     with the cache untouched.
   - a `partial` answer substituted for the cache instead of merged. It
     carries only the meshes whose revision moved and `removed`; the other
     rows are the ones in hand. Substituting would drop every unchanged
     mesh from the rail until the next full read.

   The helpers are read out of the shipped source and evaluated here, so a
   change to them moves this harness with it. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function decl(pattern) {
  const m = src.match(new RegExp(pattern, "m"));
  if (!m) throw new Error(`cannot locate ${pattern}`);
  return m[0] + "\n";
}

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

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

/* The cache the poll would be holding, the version globals, and the two
   helpers under test. */
function makePage(held) {
  const ctx = { held };
  new Function(
    "ctx",
    `let meshPollEtag = null;
     let meshPollStamp = null;
     let meshPollVersionAt = 0;
     const MESH_CACHE_FULL_MS = ${src.match(/const MESH_CACHE_FULL_MS = [^;]+;/)[0].split("= ")[1]}
     ${slice("meshPollRequest")}
     ${slice("meshRailTake")}
     Object.assign(ctx, {
       request: (now) => meshPollRequest(ctx.held, now),
       take: (answer) => meshRailTake(ctx.held, answer),
       hold: (etag, stamp, at) => {
         meshPollEtag = etag; meshPollStamp = stamp;
         meshPollVersionAt = at === undefined ? Date.now() : at;
       },
     });`
  )(ctx);
  return ctx;
}

/* ---- what the poll sends back ----------------------------------------- */
const fresh = makePage({ meshes: [] });
check("nothing held: a full read", fresh.request(), {});
fresh.hold('"e1"', "boot.3.deadbeef");
check("a fresh version and stamp go back",
      fresh.request(), { etag: '"e1"', since: "boot.3.deadbeef" });
const now = Date.now();
check("past the window the poll reads full",
      fresh.request(now + 60 * 1000), {});
check("just inside the window it is still conditional",
      fresh.request(now + 59 * 1000),
      { etag: '"e1"', since: "boot.3.deadbeef" });
const noStamp = makePage({ meshes: [] });
noStamp.hold('"e1"', null);
check("a version without a stamp does not go back", noStamp.request(), {});

/* ---- the 304 keeps the cache ------------------------------------------ */
const held = {
  meshes: [
    { name: "a", member_count: 2, members: [{ handle: "x" }, { handle: "y" }] },
    { name: "b", member_count: 1, members: [{ handle: "z" }] },
  ],
  outgoing: [{ request_id: "rq-1" }],
  relay: { relays: [] },
  stamp: "boot.3.deadbeef",
};
const kept = makePage(held);
check("a 304 (no answer) leaves the cache as it was",
      kept.take(null) === held, true);

/* ---- a full answer replaces -------------------------------------------- */
const full = { meshes: [{ name: "c", members: [] }], outgoing: [], relay: {} };
check("a full answer replaces the cache", kept.take(full), full);

/* ---- a partial answer is merged ---------------------------------------- */
const changed = { name: "b", member_count: 2, members: [{ handle: "z" }, { handle: "w" }] };
const partial = {
  partial: true,
  meshes: [changed, { name: "new", member_count: 0, members: [] }],
  removed: [],
  outgoing: [{ request_id: "rq-2" }],
  relay: { relays: [] },
  stamp: "boot.4.cafebabe",
};
const merged = kept.take(partial);
check("an unchanged mesh keeps its rows and members",
      merged.meshes[0], held.meshes[0]);
check("a changed mesh is replaced whole", merged.meshes[1], changed);
check("a mesh the answer adds is appended",
      merged.meshes.map((m) => m.name), ["a", "b", "new"]);
check("the unconditional keys are the answer's",
      merged.outgoing, partial.outgoing);
check("the merged answer carries the new stamp", merged.stamp, "boot.4.cafebabe");

/* `removed` drops names; a mesh the answer names and then removes stays out
   (the daemon does not send both, but the merge must not resurrect one). */
const dropped = kept.take({ ...partial, meshes: [], removed: ["a"] });
check("removed names leave the cache",
      dropped.meshes.map((m) => m.name), ["b"]);

/* A partial with nothing to merge into is not an answer: the caller must
   read full rather than draw the slice as the list. */
check("a partial with no cache returns null", makePage(null).take(partial), null);

/* ---- the poll applies the 304 before it touches the cache ------------- */
/* The behaviour above is only reachable if the shipped poll returns on a
   304 instead of assigning the (absent) body. Pinned on the real function. */
const poll = slice("refreshMeshList");
const guard = poll.indexOf("resp.status === 304");
const assign = poll.indexOf("meshPollData = data");
if (guard < 0) {
  console.error("FAIL the mesh poll has no 304 guard");
  failures++;
} else if (assign >= 0 && guard > assign) {
  console.error("FAIL the mesh poll writes meshPollData before checking 304");
  failures++;
}
/* ...and if it names the version and the stamp on the read at all. */
if (!poll.includes("meshPollRequest")) {
  console.error("FAIL the mesh poll does not use meshPollRequest");
  failures++;
}
if (!poll.includes("X-Mesh-Since")) {
  console.error("FAIL the direct mesh poll does not name X-Mesh-Since");
  failures++;
}

assert.strictEqual(failures, 0, `${failures} mesh rail check(s) failed`);
console.log("meshrail_check: ok");
