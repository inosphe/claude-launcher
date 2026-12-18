/* web/static/cflow2-graph-layout.js, required as a node module
   (docs/web-modules.md). Each exported function is checked on its own input
   and output; where one consumes another's output, the producer's real
   output is fed to the consumer here, so the chain is covered link by link
   without a page. cflow2graph_check.js checks the drawing on top of this. */
const assert = require("assert");
const path = require("path");
const g = require(path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
                            "cflow2-graph-layout.js"));

function chart() {
  return {
    root: "root",
    nodes: {
      root: { id: "root", type: "seq", children: ["t1", "lp", "ca", "cb"], roles: [] },
      t1: { id: "t1", type: "task", label: "t1", title: "first step", children: [], roles: [] },
      lp: { id: "lp", type: "loop", mode: "until", max: 3, guard: "done", children: ["lb"], roles: ["do"] },
      lb: { id: "lb", type: "task", label: "body", children: [], roles: [] },
      ca: { id: "x/a.call", type: "scope", proc: "P", children: ["ba"], roles: [""] },
      ba: { id: "ba", type: "task", label: "step", children: [], roles: [] },
      cb: { id: "x/b.call", type: "scope", proc: "P", children: ["bb"], roles: [""] },
      bb: { id: "bb", type: "task", label: "step", children: [], roles: [] },
    },
  };
}

/* ---- cflow2NodeText / cflow2NodeBits: one node described ---------------- */
assert.equal(g.cflow2NodeText({ type: "task", label: "t1", title: "first" }), "t1 — first");
assert.equal(g.cflow2NodeText({ type: "task", label: "t1", title: "t1" }), "t1");
assert.equal(g.cflow2NodeText({ type: "loop", mode: "until", max: 3, guard: "done" }), "until (max 3) done");
assert.equal(g.cflow2NodeText({ type: "scope", proc: "P", label: "site" }), "call P [site]");
assert.equal(g.cflow2NodeText({ type: "task", id: "t", executor: ["vm", "gpu"] }), "t ⇢ vm/gpu");
assert.equal(g.cflow2NodeText({ type: "task", id: "t", executor: ["inline"] }), "t");
assert.deepStrictEqual(g.cflow2NodeBits({ type: "task", label: "t1", title: "first" }),
                       { head: "t1", sub: "first", executor: "" });
assert.deepStrictEqual(g.cflow2NodeBits({ type: "loop", mode: "while", max: 2, items: "xs", parallel: true }),
                       { head: "", sub: "while ≤ 2 · in xs (concurrent)", executor: "" });
assert.deepStrictEqual(g.cflow2NodeBits({ type: "scope", proc: "P", label: "P", executor: ["vm"] }),
                       { head: "P", sub: "", executor: "vm" });

/* ---- cflow2GraphLevelOf -> cflow2GraphCut: the slider's step and its depth */
assert.equal(g.cflow2GraphLevelOf("lv7"), 7);
assert.equal(g.cflow2GraphLevelOf("all"), 10, "the retired `all` is the last step");
for (const p of ["lv0", "lv11", "simple", "", null, undefined]) assert.equal(g.cflow2GraphLevelOf(p), 0, String(p));
assert.equal(g.cflow2GraphCut(g.cflow2GraphLevelOf("all"), 5), Infinity, "the last step opens everything");
assert.equal(g.cflow2GraphCut(3, 0), Infinity, "nothing to spread: every step is the whole picture");
assert.equal(g.cflow2GraphCut(g.cflow2GraphLevelOf("lv5"), 4), 2);
assert.equal(g.cflow2GraphCut(1, 3), 1, "a step opens at least one layer");
assert.equal(g.cflow2GraphCut(1, 17), 2);

/* ---- cflow2GraphClip -> cflow2GraphLoopText / cflow2GraphChip: labels ---- */
assert.equal(g.cflow2GraphClip("a\n   b\tc ", 10), "a b c");
assert.equal(g.cflow2GraphClip("abcdef", 4), "abc…");
assert.equal(g.cflow2GraphClip(null, 4), "");
assert.equal(g.cflow2GraphLoopText({ mode: "until", max: 3, guard: "done" }), "↻ until ≤ 3 done");
assert.equal(g.cflow2GraphLoopText({ max: null, items: "x".repeat(40), parallel: true }),
             `↻ loop in ${g.cflow2GraphClip("x".repeat(40), 28)} ×concurrent`);
assert.equal(g.cflow2GraphChip({ type: "concurrent" }), "∥ concurrent · settle all");
assert.equal(g.cflow2GraphChip({ type: "timeout", seconds: 30 }), "⏱ timeout 30s · else after the wait");
/* seconds naming a start input (claunch-jzqu7.2): the reference, no unit */
const ref = { type: "timeout", seconds: "$data.inputs.win", seconds_input: "win" };
assert.equal(g.cflow2GraphChip(ref), "⏱ timeout $data.inputs.win · else after the wait");
assert.equal(g.cflow2NodeText(ref), "timeout $data.inputs.win");
assert.equal(g.cflow2GraphChip({ type: "seq" }), "seq");

/* ---- cflow2GraphSig / cflow2GraphSite -> cflow2GraphProcs: shared bodies -- */
const c = chart();
assert.equal(g.cflow2GraphSig(c, "ba"), g.cflow2GraphSig(c, "bb"), "same body text, different ids");
assert.notEqual(g.cflow2GraphSig(c, "ba"), g.cflow2GraphSig(c, "t1"));
assert.equal(g.cflow2GraphSig(c, "missing"), "");
assert.equal(g.cflow2GraphSig({ nodes: { a: { type: "loop", children: ["a"] } } }, "a"), "loop;;;;;;",
             "a node inside itself ends the walk with an empty part");
assert.equal(g.cflow2GraphSite("x/a.call"), "a");
assert.equal(g.cflow2GraphSite("x/0.call"), "x/0", "a bare position keeps one segment");
assert.equal(g.cflow2GraphSite(""), "");
const procs = g.cflow2GraphProcs(c);
assert.deepStrictEqual(procs.sites.get("ca"), ["ca", "cb"], "two calls of P with one body are one group");
assert.equal(procs.first.get("cb"), "ca");
const other = chart();
other.nodes.bb.label = "other";
assert.equal(g.cflow2GraphProcs(other).sites.get("cb").length, 1, "a different body is its own group");

/* ---- cflow2GraphOpen: which containers are drawn open -------------------- */
const simple = g.cflow2GraphOpen(c, { instances: [{ node: "lb" }] }, null, {}, "simple");
assert.deepStrictEqual([...simple].sort(), ["lp", "root"], "Simplified opens the path to the live step");
const all = g.cflow2GraphOpen(c, {}, null, {}, "all");
assert.deepStrictEqual([...all].sort(), ["ca", "cb", "lp", "root"]);
const folded = g.cflow2GraphOpen(c, {}, null, { lp: false }, "all");
assert.ok(!folded.has("lp"), "the person's own fold is laid on top of the preset");

/* ---- cflow2GraphOpen -> cflow2GraphLayout, cflow2NodeBits -> layout ------ */
const openLayout = g.cflow2GraphLayout(c, {}, { open: all });
const shut = g.cflow2GraphLayout(c, {}, { open: new Set(["root"]) });
assert.ok(openLayout.drawn.has("lb"), "an open loop draws its body");
assert.ok(!shut.drawn.has("lb") && shut.folded.includes("lp"), "a shut loop is one folded line");
const t1 = openLayout.nodes.find((n) => n.id === "t1");
const bits = g.cflow2NodeBits(c.nodes.t1);
assert.equal(t1.head, g.cflow2GraphClip(bits.head, 26));
assert.equal(t1.sub, g.cflow2GraphClip(bits.sub, 34));
const refs = openLayout.nodes.filter((n) => n.kind === "ref").map((n) => n.id);
assert.deepStrictEqual(refs, ["cb"], "the second call of one body points at the first");
assert.ok(openLayout.w > 0 && openLayout.h > 0);
for (const n of openLayout.nodes) assert.ok(n.x >= 0 && n.y >= 0 && n.x + n.w <= openLayout.w && n.y + n.h <= openLayout.h, n.id);
const live = g.cflow2GraphLayout(c, { instances: [{ node: "t1", await: "approval" }] }, { open: all });
assert.deepStrictEqual(live.nodes.filter((n) => n.live).map((n) => [n.id, n.awaiting]), [["t1", "approval"]]);

console.log("cflow2-graph-layout.js: ok");
