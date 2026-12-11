/* The fields Morph.same leaves out are fields the views do not draw
   (claunch-t3v77).

   The mesh page, its flow view and the message sequence skip a draw when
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
   render{Mesh,Wiring,Peer,Flow,Trace,Outgoing,Remote,Publish}*).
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

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
/* app.js plus seq-helpers.js (docs/web-modules.md), which holds SEQ */
const src = ["app.js", "seq-helpers.js"]
  .map((f) => fs.readFileSync(path.join(STATIC, f), "utf8")).join("\n");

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
const OWN = /^(mesh|seq|trace|flow|msg|renderMesh|renderWiring|renderPeer|renderFlow|renderTrace|renderOutgoing|renderRemote|renderPublish)/i;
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
for (const f of ["renderPeerOrder", "renderMeshOwed", "seqMsgRow", "flowCardSvg", "meshDotGrade", "traceHead"]) {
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
// OWN), redrawn by refreshMeshView(true) today (review @ 58ecd1fba). The invite button's ticket (meshInviteCodes) is the
// case this was written for -- its refresh is not forced and it was in
// neither column (claunch-t3v77, review @ 904df8913).
// A module-level `const` Set or Map is state too: it is written in place
// (a fold opened, a busy key), and Morph keeps the parts by reference, so
// it goes into the inputs as a fresh sorted array (`[...x]`), never as itself.
const containers = new Set([...src.matchAll(/^(?:const|let) (\w+) = new (?:Set|Map)\(/gm)].map((x) => x[1]));
// A module-level `const` object or array literal that some function writes
// in place is state as well: wsRefreshAll ({ active, state }) is written by
// wsRefreshAllRun and drawn by the Workspaces page, and as a `const` it was
// outside this table, so the page's inputs left it out and the "Refreshing…"
// button stayed after the run (review @ 82a0c3af5).
const literals = [...src.matchAll(/^const (\w+) = [{[]/gm)].map((x) => x[1]);
const writtenInPlace = (v) => {
  const acc = String.raw`(?:\.\w+|\[[^\]\n]*\])`;
  const w = new RegExp(String.raw`(?<![\w$.])${v}${acc}+\s*(?:=(?![=>])|\+=|-=|\|\|=|&&=|\?\?=|\+\+|--)|(?<![\w$.])${v}${acc}*\.(?:push|splice|pop|shift|unshift|sort|reverse|set|add|delete|clear|fill)\(|delete\s+${v}${acc}`);
  // every alternative of `w` spells `v` out, and blanking never joins two
  // pieces into a name, so a body without `v` cannot match
  for (const body of defs.values()) if (body.includes(v) && w.test(codeOf(body))) return true;
  return false;
};
const mutableLiterals = literals.filter(writtenInPlace);
const lets = [...new Set([...src.matchAll(/^let (\w+)/gm)].map((x) => x[1]).concat([...containers], mutableLiterals))];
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
/* The same body is blanked many times over (once per candidate literal in
   writtenInPlace, again for each part below); the result depends only on the
   text, so it is kept (claunch-1tzhf). */
var codeOfCache;
function codeOf(body) {
  if (!codeOfCache) codeOfCache = new Map();
  let hit = codeOfCache.get(body);
  if (hit === undefined) { hit = blankText(body); codeOfCache.set(body, hit); }
  return hit;
}
/* Runs, not characters (claunch-lefli): plain code outside any template
   literal is copied a slice at a time and a stretch of template text becomes
   one run of spaces -- one space per step, and an escape is one step over two
   characters, as before. The state machine and its output are unchanged. */
function blankText(body) {
  let out = "", i = 0;
  const tpl = [];
  const n = body.length;
  while (i < n) {
    const c = body[i];
    if (!tpl.length && c !== "`" && c !== '"' && c !== "'" && c !== "/") {
      let j = i + 1;
      while (j < n) {
        const d = body[j];
        if (d === "`" || d === '"' || d === "'" || d === "/") break;
        j++;
      }
      out += body.slice(i, j); i = j; continue;
    }
    if (tpl.length && tpl[tpl.length - 1] === 0 && c !== "`" && !(c === "$" && body[i + 1] === "{")) {
      let j = i, steps = 0;
      while (j < n) {
        const d = body[j];
        if (d === "`" || (d === "$" && body[j + 1] === "{")) break;
        j += d === "\\" ? 2 : 1; steps++;
      }
      out += " ".repeat(steps); i = j; continue;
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
      while (j < n && body[j] !== c && body[j] !== "\n") j += body[j] === "\\" ? 2 : 1;
      out += " ".repeat(j - i + 1); i = j + 1; continue;
    }
    if (c === "/" && body[i + 1] === "/") {
      const end = body.indexOf("\n", i);
      const stop = end < 0 ? n : end;
      out += " ".repeat(stop - i); i = stop;
      continue;
    }
    if (c === "/" && body[i + 1] === "*") {
      const end = body.indexOf("*/", i + 2);
      const stop = end < 0 ? n : end + 2;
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
      meshBusy: "renderMesh returns before Morph.same while it is set; the edit ends with refreshMeshView(true)",
      rolesEditor: "every writer calls refreshMeshView(true)",
      meshMessageFilter: "the filter tabs call refreshMeshView(true); it also shapes the history answer",
      meshMessageOffset: "the pager calls refreshMeshView(true); it also shapes the history answer",
      meshFoldState: "the fold toggle calls refreshMeshView(true)",
      meshPublishPanels: "every writer (visibility, offer, peer list) calls refreshMeshView(true)",
      meshStrategyState: "the strategy editor repaints its own element (paint()); renderMesh only rebuilds it from this state",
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
      SEQ: "layout sizes; the only write is SEQ.lane = seqFit(...) inside the draw itself, from the page width",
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
      "beadsSearch", "beadsSearchFocus", "beadsQueues", "beadsQueuesError", "beadsHeld", "beadsHeldError",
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
      "beadsBoardsLoaded", "beadsBoardsCache", "wsRefreshAll",
      "ghStatus", "ghError", "ghChecking"],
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
      "windowCancelBusy", "windowBorrowBusy", "windowSweepBusy", "windowPageOpen", "sessionsCache",
      "windowPool", "poolMessage", "windowLocks"],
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
      if (!body.includes(v)) continue;   // the pattern below spells `v` out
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

/* ---- 5. what is written in place is passed as a deep enough copy ----- */
// Morph.same keeps the parts by reference. A module object passed as it is,
// and then written in place somewhere, is the same object in the next call:
// same() compares it with itself, answers "unchanged" and the write never
// draws. That happened twice (claunch-t3v77.1): saveWindowLimits wrote
// windowCache.limits_control into a part passed bare, and
// wsSyncPreviewPrompt wrote a preview into a sync state the Workspaces parts
// copied one level less deep than it is written (reposyncagent_browser timed
// out waiting for the prompt). The rule read off the source: a part's copy
// depth (bare 0, `{ ...x }`/`[...x]` 1, `...x.p` 1 more under .p,
// structuredClone unbounded) is at least the depth of every write to it --
// `x.p = ` writes depth 1, `x.p.q = ` and `x.p.push(` depth 2. A Map's values
// written through a getter (`const st = wsSyncSt(name)`; st.p = ...) count
// one level deeper. Not seen: a second alias (`const m = st.multi;
// m.index++`, `preview.loading = false` after it was stored), and writes
// outside a function. Those are what structuredClone is for.
function partsTexts(text) {
  const out = [];
  const bal = (i) => {
    const open = text[i], close = open === "[" ? "]" : ")";
    let d = 0;
    for (let j = i; j < text.length; j++) {
      if (text[j] === open) d++;
      else if (text[j] === close && --d === 0) return text.slice(i, j + 1);
    }
    return "";
  };
  for (const q of text.matchAll(/function (\w+RenderParts)\(\)\s*\{/g)) {
    const r = text.indexOf("return [", q.index);
    out.push([q[1], codeOf(bal(r + 7))]);
  }
  for (const q of text.matchAll(/M\.same\((\w+), \[/g)) out.push([`M.same at ${q.index}`, codeOf(bal(q.index + q[0].length - 1))]);
  return out;
}
// The whole names in a body ([\w$] runs), kept by the body's text: the three
// inPlaceGaps() calls share all but the one function a mutant changes.
const namesKept = new Map();
function namesOf(body) {
  let hit = namesKept.get(body);
  if (hit === undefined) { hit = new Set(body.match(/[\w$]+/g) || []); namesKept.set(body, hit); }
  return hit;
}
function inPlaceGaps(text) {
  const fns = new Map();
  const fre = /^(?:async )?function (\w+)\(/gm;
  let f;
  while ((f = fre.exec(text))) {
    let depth = 0, j = f.index + f[0].length - 1;
    for (; j < text.length; j++) { if (text[j] === "(") depth++; else if (text[j] === ")") { depth--; if (!depth) break; } }
    j = text.indexOf("{", j);
    for (; j < text.length; j++) { if (text[j] === "{") depth++; else if (text[j] === "}") { depth--; if (!depth) break; } }
    fns.set(f[1], codeOf(text.slice(f.index, j + 1)));
  }
  const mods = new Set([...text.matchAll(/^(?:let|const) (\w+) =/gm)].map((x) => x[1]));
  const maps = new Set([...text.matchAll(/^(?:let|const) (\w+) = new Map\(/gm)].map((x) => x[1]));
  const getters = new Map();   // getter name -> the Map whose values it returns
  for (const [name, body] of fns) {
    const g = body.match(/return (\w+)\.get\(/);
    if (g && maps.has(g[1])) getters.set(name, g[1]);
  }
  const ACC = String.raw`(?:\.\w+|\[[^\]\n]*\])`;
  const nOf = (p) => (p.match(/\.\w+|\[[^\]\n]*\]/g) || []).length;
  // writes: [name, need, path, function]; a getter's alias writes one deeper
  const writes = [];
  const scan = (body, fn, name, base) => {
    const assign = new RegExp(String.raw`(?<![\w$.])${name}(${ACC}+)\s*(?:=(?![=>])|\+=|-=|\|\|=|&&=|\?\?=|\+\+|--)`, "g");
    const call = new RegExp(String.raw`(?<![\w$.])${name}(${ACC}*)\.(push|splice|pop|shift|unshift|sort|reverse|set|add|delete|clear|fill)\(`, "g");
    const del = new RegExp(String.raw`delete\s+${name}(${ACC}+)`, "g");
    for (const w of body.matchAll(assign)) writes.push([base.v, base.d + nOf(w[1]), base.p + w[1], fn]);
    for (const w of body.matchAll(call)) writes.push([base.v, base.d + nOf(w[1]) + 1, base.p + w[1], fn]);
    for (const w of body.matchAll(del)) writes.push([base.v, base.d + nOf(w[1]), base.p + w[1], fn]);
  };
  for (const [fn, body] of fns) {
    // Every pattern scan() builds needs `v` as a whole name (nothing of
    // [\w$.] before it, `.`/`[` after it), so the body's names are the
    // candidates; mods' order is kept (claunch-lefli).
    const names = namesOf(body);
    for (const v of mods) if (names.has(v)) scan(body, fn, v, { v, d: 0, p: "" });
    for (const a of body.matchAll(/(?:const|let) (\w+) = (\w+)\(/g)) {
      if (getters.has(a[2])) scan(body, fn, a[1], { v: getters.get(a[2]), d: 1, p: "[]" });
    }
  }
  const gaps = [];
  for (const [label, parts] of partsTexts(text)) {
    for (const v of mods) {
      if (!parts.includes(v)) continue;   // both patterns below spell `v` out
      const re = new RegExp(String.raw`(?<![\w$])${v}\b`, "g");
      let hit, copy = null;
      const sub = [];
      while ((hit = re.exec(parts))) {
        const before = parts.slice(0, hit.index), after = parts.slice(hit.index + v.length);
        if (/\.$/.test(before) && !/\.\.\.$/.test(before)) continue;
        let open = 0;
        for (const ch of before.slice(1)) { if (ch === "(") open++; else if (ch === ")") open--; }
        let d;
        if (/structuredClone\(\s*$/.test(before)) d = Infinity;
        else if (open > 0 && !(/^\s*\]\s*\.map\(/.test(after) && /\[\.\.\.\s*$/.test(before))) continue;   // an argument: the call's result is the part
        else if (/\[\.\.\.\s*$/.test(before) && /^\s*\]\s*\.map\(/.test(after)) {
          // [...map].map(([k, v]) => [k, <copy of v>]): the value's copy depth
          const cb = after.slice(after.indexOf(".map(") + 4);
          let depth = 0, end = 0;
          for (; end < cb.length; end++) { if (cb[end] === "(") depth++; else if (cb[end] === ")" && --depth === 0) break; }
          const body = cb.slice(0, end + 1);
          d = /structuredClone\(/.test(body) ? Infinity : /\{\s*\.\.\.\s*\w+/.test(body) ? 2 : 1;
          for (const s2 of body.matchAll(/\.\.\.\s*\w+((?:\.\w+)+)/g)) sub.push(["[]" + s2[1], 2 + nOf(s2[1])]);
        }
        else if (/\.\.\.\s*$/.test(before)) d = 1;
        else if (/^\s*(\|\||\?\?|&&|\.|\[|\()/.test(after)) continue;   // derived: v.x, (v || []).map, v && {...}
        else d = 0;
        copy = copy === null ? d : Math.min(copy, d);
      }
      for (const s2 of parts.matchAll(new RegExp(String.raw`\.\.\.\s*${v}((?:\.\w+)+)`, "g"))) sub.push([s2[1], 1 + nOf(s2[1])]);
      if (copy === null) continue;
      for (const [w, need, p, fn] of writes) {
        if (w !== v) continue;
        let have = copy;
        for (const [sp, depth] of sub) if (p === sp || p.startsWith(sp + ".") || p.startsWith(sp + "[")) have = Math.max(have, depth);
        if (need > have) gaps.push(`${label}: ${v} is copied ${have} deep, ${fn} writes ${v}${p} (depth ${need})`);
      }
    }
  }
  return gaps;
}
const gaps = inPlaceGaps(src);
assert.deepEqual(gaps, [], "a part written in place deeper than it is copied:\n" + gaps.join("\n"));
// The check must see the two writes that went undrawn.
const bareWindow = src.replace("windowCache && { ...windowCache }, windowHistory", "windowCache, windowHistory");
assert.notEqual(bareWindow, src, "the windowCache copy is where the check expects it");
assert.ok(inPlaceGaps(bareWindow).some((g) => /windowCache is copied 0 deep, saveWindowLimits/.test(g)),
  "a bare windowCache with saveWindowLimits' write is reported");
const shallowSync = src.replace("[...wsSyncState].map(([k, v]) => [k, structuredClone(v)])",
  "[...wsSyncState].map(([k, v]) => [k, { ...v, doc: v.doc && { ...v.doc } }])");
assert.notEqual(shallowSync, src, "the wsSyncState clone is where the check expects it");
assert.ok(inPlaceGaps(shallowSync).some((g) => /wsSyncState is copied 2 deep, wsSyncPreviewPrompt writes wsSyncState\[\]\.agentPreviews/.test(g)),
  "the one-level sync state copy with the preview write is reported");

// 6. #/sims (sim-page.js, claunch-t3v77.2). makeSimView's state is the
// closure's own `let`s and the in-place-written `answers`; render skips the
// draw when renderParts is unchanged, so each one is either a part or
// bookkeeping the page does not draw (the poll timer and the load sequence).
// The drafts are written one level deep by their fields (draft[key],
// cur.purpose, replays[key], ...), so each goes in as a one-level copy.
{
  const sim = fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher",
    "web", "static", "sim-page.js"), "utf8");
  const body = sim.slice(sim.indexOf("function makeSimView("), sim.indexOf("\n  async function request("));
  const state = new Set();
  for (const decl of body.matchAll(/^  let (.+);$/gm)) {
    // Literals out first, so their commas do not split the declaration.
    let flat = decl[1].replace(/"[^"]*"/g, '""');
    while (/\{[^{}]*\}|\[[^[\]]*\]/.test(flat)) flat = flat.replace(/\{[^{}]*\}|\[[^[\]]*\]/g, "0");
    for (const piece of flat.split(",")) state.add(piece.trim().split(/\s*=/)[0]);
  }
  for (const c of body.matchAll(/^  const (\w+) = \{\};$/gm)) state.add(c[1]);
  const BOOKKEEPING = new Set(["timer", "seq"]);
  const partsSrc = sim.slice(sim.indexOf("function renderParts()"), sim.indexOf("\n  }\n", sim.indexOf("function renderParts()")));
  assert.ok(state.size > 15 && state.has("answers") && state.has("draft"), "the sims state was read: " + [...state]);
  const missing = [...state].filter((v) => !BOOKKEEPING.has(v) && !new RegExp(String.raw`\b${v}\b`).test(partsSrc));
  assert.deepEqual(missing, [], "sims state render draws from but renderParts leaves out");
  for (const v of ["draft", "settingsDraft", "replays", "proposalNotes", "answers"])
    assert.ok(new RegExp(String.raw`copy\(${v}\)`).test(partsSrc), `${v} is written in place and goes in as a copy`);
  // A form keeps writing into the draft it was built from; a reconcile that
  // keeps the form across a fresh draft must not happen, so both forms carry
  // the draft's identity in their build.
  assert.equal((sim.match(/form\.setAttribute\("data-draft", draftId\(/g) || []).length, 2, "both forms carry their draft's identity");
}

console.log(`inplacefields_check: ok (${seen.size} functions read)`);
