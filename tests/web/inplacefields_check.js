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
  // The body opens after the parameter list closes: a default such as
  // `opts = {}` is a brace too, and taken as the body it read as empty.
  let depth = 0;
  let j = m.index + m[0].length - 1;
  for (; j < src.length; j++) {
    if (src[j] === "(") depth++;
    else if (src[j] === ")") { depth--; if (!depth) break; }
  }
  j = src.indexOf("{", j);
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
// A module-level `const` Set or Map is state too: it is written in place
// (a fold opened, a busy key), and Morph keeps the parts by reference, so
// it goes into the inputs as a fresh sorted array (`[...x]`), never as itself.
const containers = new Set([...src.matchAll(/^(?:const|let) (\w+) = new (?:Set|Map)\(/gm)].map((x) => x[1]));
const lets = [...new Set([...src.matchAll(/^let (\w+)/gm)].map((x) => x[1]).concat([...containers]))];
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
// A body with its string text and comments blanked, so a class name
// ("beads-detail-ws") or a label ("claunch notices") does not read as the
// module variable of that name. The ${...} of a template literal stay code.
function codeOf(body) {
  let out = "", i = 0;
  const tpl = [];
  while (i < body.length) {
    const c = body[i];
    if (tpl.length && tpl[tpl.length - 1] === 0 && c !== "`" && !(c === "$" && body[i + 1] === "{")) {
      if (c === "\\") i++;
      i++; out += " "; continue;
    }
    if (c === "`") {
      if (tpl.length && tpl[tpl.length - 1] === 0) tpl.pop(); else tpl.push(0);
      out += " "; i++; continue;
    }
    if (c === "$" && body[i + 1] === "{" && tpl.length && tpl[tpl.length - 1] === 0) {
      tpl.push(1); out += " ("; i += 2; continue;
    }
    if (tpl.length && tpl[tpl.length - 1] > 0) {
      if (c === "{") tpl[tpl.length - 1]++;
      else if (c === "}") {
        if (--tpl[tpl.length - 1] === 0) { tpl.pop(); out += ") "; i++; continue; }
      }
    }
    if (c === '"' || c === "'") {
      let j = i + 1;
      while (j < body.length && body[j] !== c && body[j] !== "\n") j += body[j] === "\\" ? 2 : 1;
      out += " ".repeat(j - i + 1); i = j + 1; continue;
    }
    if (c === "/" && body[i + 1] === "/") {
      while (i < body.length && body[i] !== "\n") { out += " "; i++; }
      continue;
    }
    if (c === "/" && body[i + 1] === "*") {
      const end = body.indexOf("*/", i + 2);
      const stop = end < 0 ? body.length : end + 2;
      out += " ".repeat(stop - i); i = stop; continue;
    }
    out += c; i++;
  }
  return out;
}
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
  renderBeadsInto: {
    own: /^(beads|renderBeads|renderQueues|renderReports|reports)/,
    parts: "beadsRenderParts",
    input: ["beadsSection", "beadsCache", "beadsError", "beadsFocus", "beadsDetail", "beadsDirection",
      "beadsFilter", "beadsLayout", "beadsPage", "beadsPri", "beadsSession", "beadsSort", "beadsTotal",
      "beadsWorkspace", "beadsMore", "beadsLoading", "beadsLanePages", "beadsNew", "beadsRelated",
      "beadsSearch", "beadsSearchFocus", "beadsQueues", "beadsQueuesError",
      "beadsQSpentOpen", "beadsQPoolOpen", "beadsQCellOpen",
      "reportsCache", "reportsError", "reportsState", "reportsSession", "reportsIssue", "reportsOldest",
      "ragConfigured", "sessionsCache"],
    other: {
      BEADS_ACTIVE: "a constant Set of status names, never written",
      beadsDetailKept: "read by handlers only (the detail cache a focus change loads into beadsDetail)",
      beadsDragging: "read by the drag handlers only; a drop redraws from the answer it fetches",
      beadsRenderedFocus: "renderBeads' own record of the last drawn focus, read before Morph.same",
      beadsRenderedPage: "renderBeads' own record of the last drawn page, read before Morph.same",
      beadsSearchTimer: "the search box's debounce timer, not drawn",
    },
  },
  renderWorkspacesPage: {
    own: /^(workspace|renderWorkspacesPage|ws|Ws|project|beadsBoardsPointer|vscode)/,
    parts: "workspacesRenderParts",
    input: ["workspacesCache", "wsDraft", "wsError", "wsNotice", "wsGitSummary", "wsInitCommand",
      "wsUsage", "wsTreesOpen", "wsSyncOpen", "wsSyncState", "vscodeState", "vscodeBusy",
      "projectsCache", "projectError", "projectDraft", "meshCache", "sessionsCache",
      "beadsBoardsLoaded", "beadsBoardsCache"],
    other: {
      currentProject: "read by projectRemove (a click handler) only",
      vscodeError: "read by vscodeOpen (a click handler); drawn on Settings > VS Code, not here",
      vscodeInstallPoll: "an install poll's interval handle, not drawn",
      wsOpen: "read by the refresh and sync handlers to know the page is open, not drawn",
      wsUsageTimer: "the usage poll's timer handle, not drawn",
    },
  },
  renderWindowInto: {
    own: /^(window|renderWindowInto)/,
    parts: "windowRenderParts",
    input: ["windowCache", "windowHistory", "windowError", "windowRemote", "windowRemoteBusy",
      "windowBorrows", "windowSweeps", "windowLimitsDraft", "windowLimitsBusy", "windowLimitsMessage",
      "windowCancelBusy", "windowBorrowBusy", "windowSweepBusy", "windowPageOpen", "sessionsCache"],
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
    const body = codeOf(defs.get(f));
    for (const v of lets) {
      if (!new RegExp(`(?<![.\\w$])${v}\\b`).test(body)) continue;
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
    if (containers.has(v)) {
      assert.ok(new RegExp(`\\[\\.\\.\\.${v}\\]`).test(call),
        `${want.parts || want.root || root} passes the in-place-written ${v} as a copy ([...${v}])`);
    }
  }
}

/* ---- 5. profile-usage.js: one state object ------------------------- */
// The quota page keeps its state in one object, so the check is by field:
// every field of `state` is in renderParts or named here with the reason it
// cannot go stale, and the Maps and the Set (written in place) go in as
// fresh arrays.
const pu = fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher",
  "web", "static", "profile-usage.js"), "utf8");
const init = pu.slice(pu.indexOf("const state = {"), pu.indexOf("};", pu.indexOf("const state = {")));
const fields = [...codeOf(init).matchAll(/(\w+):/g)].map((x) => x[1]);
const puContainers = fields.filter((f) => new RegExp(`\\b${f}: new (?:Map|Set)\\(`).test(init));
const PU_OTHER = {
  open: "whether the page is shown; render() is only called while it is",
  ticker: "the one-second interval handle",
  seriesTimer: "the profile-series retry timer handle",
  countdowns: "the countdown nodes, looked up on the page after each commit",
  nextAt: "printed only by the countdowns, which render() and tick() write apart from the build",
};
const puAt = pu.indexOf("function renderParts()");
assert.ok(puAt >= 0, "profile-usage.js has renderParts");
const puParts = pu.slice(puAt, pu.indexOf("\n  }\n", puAt));
for (const f of fields) {
  if (f in PU_OTHER) continue;
  assert.ok(new RegExp(`state\\.${f}\\b`).test(puParts), `profile-usage renderParts carries state.${f}`);
  if (puContainers.includes(f)) {
    assert.ok(new RegExp(`\\[\\.\\.\\.state\\.${f}\\]`).test(puParts),
      `profile-usage renderParts passes the in-place-written state.${f} as a copy`);
  }
}
for (const f of Object.keys(PU_OTHER)) assert.ok(fields.includes(f), `PU_OTHER names a field state has: ${f}`);
assert.match(pu, /M\.same\(view, renderParts\(\)\)/, "profile-usage render asks Morph.same with renderParts");

console.log(`inplacefields_check: ok (${seen.size} functions read)`);
