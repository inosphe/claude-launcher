/* web/static/mesh-trace-events.js, required as a node module
   (docs/web-modules.md). Each exported function is checked on its own input
   and output; where one consumes another's output, the producer's real
   output is fed to the consumer here, so the chain is covered link by link
   without a page. seq_check.js and seqrender_check.js check the event list
   and the drawing from app.js's side. */
const assert = require("assert");
const path = require("path");
const t = require(path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
                            "mesh-trace-events.js"));

const T = (m, s = 0) => `2026-08-12T10:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}Z`;
const msg = (over) => ({
  id: "m" + (over.seq === undefined ? 0 : over.seq),
  ts: T(5), from: "lead", to: "coder3", epoch: 0, seq: 0, body: "hi",
  recipients: ["coder3"], delivered: [], remote: [], ...over,
});
const kinds = (evs) => evs.map((e) => e.kind).join(",");

/* ---- traceMs: a timestamp as epoch ms ------------------------------------ */
assert.equal(t.traceMs(T(1)), Date.parse("2026-08-12T10:01:00Z"));
for (const bad of [undefined, null, "", "not a time"]) assert.equal(t.traceMs(bad), 0, String(bad));

/* ---- traceMs -> traceCmp: the clock only decides where no order exists --- */
const sorted = (arr) => [...arr].sort(t.traceCmp).map((m) => m.id);
assert.deepStrictEqual(sorted([msg({ id: "b", seq: 2, ts: T(1) }), msg({ id: "a", seq: 1, ts: T(9) })]), ["a", "b"],
                       "the sequence wins over a later clock");
assert.deepStrictEqual(sorted([msg({ id: "new", epoch: 1, seq: 0 }), msg({ id: "old", epoch: 0, seq: 99 })]),
                       ["old", "new"], "the epoch outranks the sequence");
assert.deepStrictEqual(sorted([msg({ id: "late", seq: undefined, ts: T(5) }), msg({ id: "early", seq: undefined, ts: T(2) })]),
                       ["early", "late"], "no sequence at all: the clock decides");
assert.deepStrictEqual(sorted([msg({ id: "x", seq: null, ts: T(5) }), msg({ id: "y", seq: 3, ts: T(2) })]),
                       ["y", "x"], "one side without a sequence falls to the clock");
assert.ok(t.traceCmp({ ts: T(1) }, { ts: T(1) }) === 0, "missing epoch reads as 0 and equal clocks tie");

/* ---- traceFlowLabel: which journal entries earn a mark -------------------- */
const labels = [
  [{ event: "started", workflow: "wf" }, "run started · wf"],
  [{ event: "started" }, "run started ·"],
  [{ event: "step_completed", step: "s1" }, "done: s1"],
  [{ event: "step_completed", current: "c1" }, "done: c1"],
  [{ event: "step_report", summary: "all green", step: "s1" }, "report: all green"],
  [{ event: "step_report", step: "s1" }, "report: s1"],
  [{ event: "select_presented", id: "pick" }, "choosing: pick"],
  [{ event: "select_confirmed", option: "left", step: "pick" }, "chose: left"],
  [{ event: "gate_wait", step: "g" }, "gate: g"],
  [{ event: "approved", step: "g" }, "approved: g"],
  [{ event: "ask_opened", asked: ["a", "b"], step: "q" }, "asked a, b: q"],
  [{ event: "ask_opened", asked: [], step: "q" }, "asked nobody: q"],
  [{ event: "ask_unresolved", step: "q" }, "nobody to ask: q"],
  [{ event: "ask_escalated", step: "q" }, "escalated: q"],
  [{ event: "ask_abstained", by: "p", step: "q" }, "p abstained: q"],
  [{ event: "ask_abstained", step: "q" }, "a peer abstained: q"],
  [{ event: "ask_answered", by: "p", decision: "yes", step: "q" }, "p decided yes: q"],
  [{ event: "ask_answered", step: "q" }, "a peer decided : q"],
  [{ event: "ask_declined", by: "p", step: "q" }, "p declined: q"],
  [{ event: "ask_discarded", step: "q" }, "question dropped: q"],
  [{ event: "loop_limit", step: "l" }, "loop limit: l"],
  [{ event: "loop_extended", step: "l" }, "loop limit raised: l"],
  [{ event: "state_forced", granted: true, step: "s" }, "move granted: s"],
  [{ event: "state_forced", step: "s" }, "forced to: s"],
  [{ event: "goto_requested", step: "s" }, "asked to move to: s"],
  [{ event: "goto_denied", step: "s" }, "move refused: s"],
  [{ event: "goto_withdrawn", step: "s" }, "move request withdrawn: s"],
  [{ event: "goto_superseded", step: "s" }, "move request overtaken: s"],
  [{ event: "done" }, "run finished"],
  [{ event: "aborted" }, "run aborted"],
  [{ event: "archived" }, "run archived"],
];
for (const [entry, want] of labels) assert.equal(t.traceFlowLabel(entry), want, entry.event);
for (const bookkeeping of ["lock_taken", "cursor_moved", "", undefined]) {
  assert.equal(t.traceFlowLabel({ event: bookkeeping }), "", `${bookkeeping}: left out`);
}

/* ---- traceExpandable: a body worth opening -------------------------------- */
assert.equal(t.traceExpandable({ body: "x".repeat(40) }), false);
assert.equal(t.traceExpandable({ body: "x".repeat(41) }), true);
assert.equal(t.traceExpandable({ body: "a\nb" }), true);
assert.equal(t.traceExpandable({}), false);

/* ---- traceCmp + traceMs -> msgEvents: order, resolution, ownership -------- */
const members = [
  { handle: "lead", role: "lead", joined_at: T(0) },
  { handle: "coder3", role: "worker", parent: "lead", machine: "m1", joined_at: T(1) },
];
const base = (over) => ({ handle: "coder3", members, gapMs: 0, ...over });
{
  const out = t.msgEvents(base({
    messages: [msg({ id: "b", seq: 2, ts: T(2) }), msg({ id: "a", seq: 1, ts: T(3) })],
  }));
  assert.deepStrictEqual(out.filter((e) => e.kind === "msg").map((e) => e.msg.id), ["a", "b"],
                         "messages come out in the mesh's order, not arrival order");
  assert.equal(kinds(out), "join,join,msg,msg");
  const lead = out[0];
  assert.deepStrictEqual([lead.kind, lead.handle, lead.role], ["join", "lead", "lead"]);
  assert.deepStrictEqual([out[1].parent, out[1].machine], ["lead", "m1"], "a join carries what spawned it");
}
{
  const [a, b, c] = t.msgEvents(base({
    members: [],
    messages: [
      msg({ id: "1", seq: 1, from: "lead", to: "coder3", recipients: ["coder3"], delivered: ["coder3"] }),
      msg({ id: "2", seq: 2, from: "lead", to: "other", recipients: ["other"] }),
      msg({ id: "3", seq: 3, from: "coder3", to: "*", recipients: ["lead", "other"], remote: ["other"] }),
    ],
  }));
  assert.equal(a.mine, true, "addressed to the focus session");
  assert.equal(b.mine, false, "the room's business");
  assert.equal(c.mine, true, "sent by the focus session");
  assert.deepStrictEqual(a.delivered, ["coder3"]);
  assert.deepStrictEqual(c.remote, ["other"]);
  assert.deepStrictEqual(b.delivered, [], "no delivery annotation reads as empty");
  assert.equal(a.external, true, "with no member list, everyone is outside");
}
{
  const [a, b, c, d] = t.msgEvents(base({
    members: [],
    messages: [
      msg({ id: "1", seq: 1, to: "*", recipients: undefined }),
      msg({ id: "2", seq: 2, to: ["x", "y"], recipients: undefined }),
      msg({ id: "3", seq: 3, to: "solo", recipients: undefined }),
      msg({ id: "4", seq: 4, to: "*", recipients: [] }),
    ],
  }));
  assert.deepStrictEqual([a.to, a.resolved], [[], false], "a '*' from an old daemon names nobody");
  assert.deepStrictEqual([b.to, b.resolved], [["x", "y"], false], "a handle list still names its recipients");
  assert.deepStrictEqual([c.to, c.resolved], [["solo"], false]);
  assert.deepStrictEqual([d.to, d.resolved], [[], true], "resolved to nobody is not the same as not reported");
}

/* ---- only-mode drops the room's traffic and the joins --------------------- */
{
  const input = base({
    messages: [
      msg({ id: "1", seq: 1, from: "lead", to: "coder3", recipients: ["coder3"] }),
      msg({ id: "2", seq: 2, from: "lead", to: "other", recipients: ["other"] }),
      msg({ id: "3", seq: 3, from: "lead", to: "*", recipients: undefined }),
    ],
  });
  assert.equal(kinds(t.msgEvents(input)), "join,join,msg,msg,msg");
  const only = t.msgEvents({ ...input, only: true });
  assert.equal(kinds(only), "msg", "no joins, and neither the others' message nor the unresolved broadcast");
  assert.equal(only[0].msg.id, "1");
}

/* ---- traceFlowLabel -> msgEvents: run marks between the messages ---------- */
{
  const out = t.msgEvents(base({
    members: [],
    messages: [msg({ id: "1", seq: 1, ts: T(1) }), msg({ id: "2", seq: 2, ts: T(5) })],
    journal: [
      { at: T(3), event: "step_completed", step: "s1" },
      { at: T(3, 30), event: "lock_taken" },
      { at: T(9), event: "done" },
    ],
  }));
  assert.equal(kinds(out), "msg,flow,msg,flow");
  assert.deepStrictEqual(out.filter((e) => e.kind === "flow").map((e) => [e.label, e.handle]),
                         [["done: s1", "coder3"], ["run finished", "coder3"]],
                         "the label is traceFlowLabel's, on the focus lane; bookkeeping is left out");
  assert.equal(out[1].entry.step, "s1");
  const onlyMode = t.msgEvents(base({ only: true, members: [], messages: [], journal: [{ at: T(3), event: "done" }] }));
  assert.equal(kinds(onlyMode), "flow", "only-mode keeps the focus session's own run marks");
}

/* ---- traceMs -> msgEvents: silence folded into gap markers ---------------- */
{
  const two = (gapMs, a = 0, b = 12) => t.msgEvents({
    handle: "coder3", members: [], gapMs,
    messages: [msg({ id: "1", seq: 1, ts: T(a) }), msg({ id: "2", seq: 2, ts: T(b) })],
  });
  const out = two(undefined);
  assert.equal(kinds(out), "msg,gap,msg", "the default threshold is five minutes");
  assert.equal(out[1].ms, 12 * 60 * 1000);
  assert.equal(kinds(two(undefined, 0, 4)), "msg,msg", "four minutes is a working exchange");
  assert.equal(kinds(two(undefined, 0, 5)), "msg,gap,msg", "exactly the threshold folds");
  assert.equal(kinds(two(0)), "msg,msg", "gapMs 0 turns the folding off");
  assert.equal(kinds(two(60 * 1000, 0, 2)), "msg,gap,msg", "an explicit threshold is honoured");
  const mixed = t.msgEvents({
    handle: "coder3", members: [], gapMs: 5 * 60 * 1000,
    messages: [msg({ id: "1", seq: 1, ts: T(0) }), msg({ id: "2", seq: 2, ts: "garbage" }), msg({ id: "3", seq: 3, ts: T(1) })],
  });
  assert.equal(kinds(mixed), "msg,msg,msg", "an unreadable time neither folds nor resets the last good one");
}

/* ---- msgEvents -> msgLanes: columns from the list ------------------------- */
{
  const evs = t.msgEvents(base({
    messages: [
      msg({ id: "1", seq: 1, from: "operator", to: "lead", recipients: ["lead"] }),
      msg({ id: "2", seq: 2, from: "lead", to: "*", recipients: ["coder3", "reviewer"] }),
    ],
  }));
  const lanes = t.msgLanes(evs, "coder3");
  assert.deepStrictEqual(lanes.map((l) => l.key), ["operator", "lead", "coder3", "reviewer"],
                         "outsiders first, then members in the order they are first mentioned");
  assert.deepStrictEqual(lanes.map((l) => !!l.outside), [true, false, false, false]);
  assert.deepStrictEqual(lanes.map((l) => l.self), [false, false, true, false]);
  assert.deepStrictEqual([lanes[1].role, lanes[2].role, lanes[2].machine], ["lead", "worker", "m1"],
                         "a lane takes its role and machine from the join");
  assert.equal(lanes[0].label, "operator");
}

/* ---- msgLanes on its own events ------------------------------------------- */
assert.deepStrictEqual(t.msgLanes([], "me").map((l) => [l.key, l.self]), [["me", true]],
                       "the focus session has a lane even when it is silent");
assert.deepStrictEqual(t.msgLanes([], "").map((l) => l.key), [], "no focus, no events: no lanes");
assert.deepStrictEqual(
  t.msgLanes([{ kind: "msg", from: "a", to: ["b", "a", "b"], external: false },
              { kind: "gap", ms: 1 },
              { kind: "flow", handle: "zzz" }], "a").map((l) => l.key),
  ["a", "b"], "a lane is made once; gaps and flow marks add none");
assert.equal(t.msgLanes([{ kind: "msg", from: "x", to: [], external: true }], "a")[0].outside, true);

console.log("meshtraceevents_check: ok");
