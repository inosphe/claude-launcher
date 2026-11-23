/* The fields Morph.same leaves out are fields the views do not draw
   (claunch-t3v77).

   The mesh topology, its flow view and the message sequence skip a draw when
   what they draw from is unchanged. "What they draw from" is the answer less
   the fields that move on every poll and none of these views draws --
   drawnMeshInfo, drawnOwed and drawnTrace drop them -- plus the rail
   readings the member dots take (meshDotSig). If a renderer starts drawing a
   dropped field, the view stops following it: nothing redraws while only
   that field moves. This check pins both sides from the source:
     1. the drawn* helpers drop exactly the documented fields and keep the
        rest (relay.name, which renderMesh reads, among them);
     2. no function the three renderers reach reads a dropped field;
     3. of those functions, the ones that read the rail (sessionsCache, the
        session dot's dotGrade/dotTitle) are the ones the inputs account
        for: the enrol picker (meshEnrolSig) and the member dots
        (meshMemberRecord, meshDotGrade, meshDotTitle -> meshDotSig).

   "Reach" is the call graph read off the source, starting at renderMesh,
   renderFlowTopoInto and renderTraceInto and following calls to functions
   whose names are the mesh pages' own (mesh*, seq*, trace*, flow*, msg*,
   render{Mesh,Topology,Wiring,Peer,Flow,Trace,Outgoing,Remote,Publish}*).
   Followed without that bound it reaches 2,116 functions -- the whole page,
   through the listeners -- and every rail reader with them. The bound is
   what makes the check say something; a helper outside it that a renderer
   starts calling is not seen, and the inplacepoll browser harness (answers
   moving in the dropped fields only must remove nothing) is the second
   line. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const src = fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher",
  "web", "static", "app.js"), "utf8");

const defs = new Map();
const re = /^(?:async )?function (\w+)\(/gm;
let m;
while ((m = re.exec(src))) {
  let depth = 0;
  let j = src.indexOf("{", m.index);
  for (; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) break; }
  }
  defs.set(m[1], src.slice(m.index, j + 1));
}

/* ---- 1. the drawn* helpers ----------------------------------------- */
const ctx = {};
vm.runInNewContext(["drawnMeshInfo", "drawnOwed", "drawnTrace"].map((n) => defs.get(n)).join("\n")
  + "\nthis.out = { drawnMeshInfo, drawnOwed, drawnTrace };", ctx);
const { drawnMeshInfo, drawnOwed, drawnTrace } = ctx.out;
const info = {
  name: "claunch", at: "2026-11-23T00:00:00Z", members: [{ handle: "a", reachability: "idle" }],
  relay: { name: "fx", relays: [{ id: "r1", rtt_ms: 12, rtt_age: 3, pending_ms: null }] },
  peers: [], member_links: [],
};
const di = drawnMeshInfo(info);
assert.equal(di.at, undefined, "drawnMeshInfo drops the answer's time");
assert.equal(di.relay, "fx", "drawnMeshInfo keeps relay.name (renderMesh reads it) and drops the pings");
assert.equal(di.members, info.members);
assert.equal(di.peers, info.peers);
assert.equal(di.name, "claunch");
assert.deepEqual(Object.keys(di).sort(), Object.keys(info).sort(), "drawnMeshInfo drops no key wholesale");
const owed = { owed: 1, members: [{ handle: "a" }], at: 5 };
const dw = drawnOwed(owed);
assert.equal(dw.at, undefined, "drawnOwed drops the ledger's time");
assert.equal(dw.owed, 1);
assert.equal(dw.members, owed.members);
const data = { meta: { session: { last_activity_at: "x" } }, meshes: [1], mesh: { handle: "a" }, info, history: [2],
  historyPage: { n: 1 }, owed, flow: { journal: [3], other: 4 } };
const dt = drawnTrace(data);
assert.deepEqual(Object.keys(dt).sort(), ["history", "historyPage", "info", "journal", "mesh", "meshes", "owed"],
  "drawnTrace keeps what renderTrace draws, and not `meta`");
assert.equal(dt.journal, data.flow.journal);
assert.equal(drawnMeshInfo(null), null);
assert.equal(drawnTrace(null), null);

/* ---- 2./3. what the renderers reach -------------------------------- */
const OWN = /^(mesh|seq|trace|flow|msg|renderMesh|renderTopology|renderWiring|renderPeer|renderFlow|renderTrace|renderOutgoing|renderRemote|renderPublish)/i;
const roots = ["renderMesh", "renderFlowTopoInto", "renderTraceInto"];
for (const r of roots) assert.ok(defs.has(r), `app.js defines ${r}`);
const seen = new Set();
const queue = [...roots];
while (queue.length) {
  const f = queue.shift();
  if (seen.has(f) || !defs.has(f)) continue;
  seen.add(f);
  for (const id of defs.get(f).match(/\b[A-Za-z_]\w*(?=\s*\()/g) || []) {
    if (defs.has(id) && !seen.has(id) && OWN.test(id)) queue.push(id);
  }
}
// The walk reaches the builders it exists to read; a renamed root or a
// changed bound that reaches nothing must not pass by saying nothing.
for (const f of ["renderTopology", "renderMeshOwed", "seqMsgRow", "flowCardSvg", "meshDotGrade", "traceHead"]) {
  assert.ok(seen.has(f), `the walk reaches ${f} (reached ${seen.size})`);
}

const DROPPED = /\b(rtt_ms|rtt_age|pending_ms|last_output_at|last_activity_at|moved_rows|tool_calls)\b|\bdata\.meta\b|\.meta\.session\b|\b(info|owed)\.at\b|\brelay\.relays\b/g;
const readers = [];
for (const f of seen) {
  const hits = defs.get(f).match(DROPPED);
  if (hits) readers.push(`${f}: ${[...new Set(hits)].join(", ")}`);
}
assert.deepEqual(readers, [], "a renderer reads a field Morph.same leaves out -- add it back to the inputs "
  + "(drawnMeshInfo / drawnOwed / drawnTrace) or stop drawing it");

const RAIL = /\bsessionsCache\b|\bdotGrade\(|\bdotTitle\(/;
const railReaders = [...seen].filter((f) => RAIL.test(defs.get(f))).sort();
assert.deepEqual(railReaders, ["meshDotGrade", "meshDotTitle", "meshEnrolSig", "meshMemberRecord", "renderMesh"],
  "the renderers read the rail somewhere their inputs do not account for (meshEnrolSig, meshDotSig)");
// renderMesh's own read is the enrol picker, which meshEnrolSig carries.
assert.match(defs.get("renderMesh"), /sessionsCache\.filter\(\s*\(s\) => s\.status !== "exited"/);
assert.match(defs.get("renderMesh"), /meshEnrolSig\(\)/);
for (const r of ["renderMesh", "renderFlowTopo", "renderTrace"]) {
  assert.match(defs.get(r), /meshDotSig\(/, `${r}'s inputs carry the member dots`);
}

/* ---- 4. module state the renderers read ---------------------------- */
// A module-level `let` a renderer reads is drawn state no answer carries.
// Morph.same skips the draw when its inputs are unchanged, so each such
// variable is either one of the renderer's inputs or redrawn by force
// (refreshMeshView(true) / a "loading…" write) by every writer. The table
// is exhaustive for module-level `let`s read by functions the walk reaches
// (names under OWN, or `own` per renderer): a renderer that starts reading
// a new one fails here until it is placed. Outside that bound, and so not
// checked: meshInvitePanels (renderInviteWizard/invitePanel, names outside
// OWN) and meshPublishPanels (a `const` object mutated in place) -- both are
// redrawn by refreshMeshView(true) today (review @ 58ecd1fba). The invite button's ticket (meshInviteCodes) is the
// case this was written for -- its refresh is not forced and it was in
// neither column (claunch-t3v77, review @ 904df8913).
const lets = [...src.matchAll(/^let (\w+)/gm)].map((x) => x[1]);
const sameCall = (fn) => {
  const body = defs.get(fn);
  const at = body.indexOf("M.same(");
  assert.ok(at >= 0, `${fn} asks Morph.same`);
  let depth = 0, j = at + "M.same".length;
  for (; j < body.length; j++) {
    if (body[j] === "(") depth++;
    else if (body[j] === ")") { depth--; if (!depth) break; }
  }
  return body.slice(at, j + 1);
};
const STATE = {
  renderMesh: {
    input: ["meshMemberFilter", "meshFocus", "meshNotice", "meshInviteCodes", "projectsCache"],
    other: {
      sessionsCache: "rail record, carried by meshEnrolSig and meshDotSig (part 3)",
      meshDrag: "renderMesh returns before Morph.same while it is set; the drop redraws",
      meshBusy: "renderMesh returns before Morph.same while it is set; the edit ends with refreshMeshView(true)",
      rolesEditor: "every writer calls refreshMeshView(true)",
      meshMessageFilter: "the filter tabs call refreshMeshView(true); it also shapes the history answer",
      meshMessageOffset: "the pager calls refreshMeshView(true); it also shapes the history answer",
      meshFoldState: "the fold toggle calls refreshMeshView(true)",
    },
  },
  renderFlowTopoInto: {
    root: "renderFlowTopo",
    input: ["flowPick"],
    other: {
      sessionsCache: "rail record, carried by meshDotSig (part 3)",
      flowLast: "the last {info, data} this view drew from -- its inputs",
    },
  },
  renderTraceInto: {
    root: "renderTrace",
    input: ["traceOnly", "traceWindow", "traceOpen", "traceSession"],
    other: {
      sessionsCache: "rail record, carried by meshDotSig (part 3)",
      traceLast: "the last payload this view drew from -- its inputs",
    },
  },
  renderStatsInto: {
    own: /^(stats|renderStats)/,
    parts: "statsRenderParts",
    input: ["statsSession", "statsCompare", "statsError", "statsUnit", "statsCompareCache",
      "statsIncludeKilled", "statsIncludeArchived", "statsOverview", "statsOverviewError", "statsProvider",
      "statsCache", "statsWindow", "statsLlm", "statsDelivery", "statsLogScale", "statsLlmError",
      "statsDeliveryError", "statsModelOpen", "statsLlmProvider", "sessionsCache"],
    other: {},
  },
};
for (const [root, want] of Object.entries(STATE)) {
  const reach = new Set();
  const q = [root];
  while (q.length) {
    const f = q.shift();
    if (reach.has(f) || !defs.has(f)) continue;
    reach.add(f);
    for (const id of defs.get(f).match(/\b[A-Za-z_]\w*(?=\s*\()/g) || []) {
      if (defs.has(id) && !reach.has(id) && (want.own || OWN).test(id)) q.push(id);
    }
  }
  const read = new Set();
  for (const f of reach) {
    const body = defs.get(f);
    for (const v of lets) {
      if (!new RegExp(`\\b${v}\\b`).test(body)) continue;
      // a local of the same name (traceHead's `const term`) is not the module's
      if (new RegExp(`\\b(?:const|let|var)\\s+${v}\\b`).test(body)) continue;
      read.add(v);
    }
  }
  const placed = [...want.input, ...Object.keys(want.other)].sort();
  assert.deepEqual([...read].sort(), placed,
    `${root} reads module state that is neither in its Morph.same inputs nor redrawn by force -- `
    + "add it to the inputs, or place it in this table with the reason it cannot go stale");
  const call = want.parts ? defs.get(want.parts) : sameCall(want.root || root);
  for (const v of want.input) {
    assert.ok(new RegExp(`\\b${v}\\b`).test(call), `${want.parts || want.root || root}'s Morph.same inputs carry ${v}`);
  }
}

console.log(`inplacefields_check: ok (${seen.size} functions read)`);
