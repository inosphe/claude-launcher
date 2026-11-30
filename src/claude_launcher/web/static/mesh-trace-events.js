/* Moved out of app.js by tools/split_app.cjs (docs/web-modules.md).
   index.html loads it as a classic script before app.js, so its top-level
   names are globals there as they were; node can require() it. It declares
   no mutable state and reads no name of app.js. */

/* A run of silence longer than this is folded into one marker. Long enough
   that a working exchange never breaks up, short enough that "they went
   quiet" is visible as itself rather than as a scrollbar. */
const TRACE_GAP_MS = 5 * 60 * 1000;

/* ---- the event list ------------------------------------------------
   Pure, and the one piece worth testing on its own (tests/web/seq_check.js):
   everything the page shows is a drawing of what this returns. */
function traceMs(at) {
  const t = Date.parse(at || "");
  return Number.isNaN(t) ? 0 : t;
}

/* (epoch, seq) is the mesh's own order and the only authoritative one — a
   clock is a machine's opinion, and a federated mesh has several. Epoch moves
   only on an authority handover, so a forced takeover cannot interleave with
   the old authority's late traffic. Timestamps decide only where a message
   has no sequence at all (one parked by the fast path, or a log written
   before sequencing). */
function traceCmp(a, b) {
  const ae = a.epoch || 0, be = b.epoch || 0;
  if (ae !== be) return ae - be;
  const as = a.seq, bs = b.seq;
  if (as !== undefined && as !== null && bs !== undefined && bs !== null) {
    if (as !== bs) return as - bs;
  }
  return traceMs(a.ts) - traceMs(b.ts);
}

/* Which journal entries are worth a mark on the lane. The engine writes a
   great deal that is bookkeeping (locks, cursors, superseded requests); what
   belongs beside a conversation is where the run GOT to, and what it said
   about it. Anything unlisted is left out rather than drawn as a mystery. */
function traceFlowLabel(e) {
  const step = e.step || e.current || e.id || "";
  switch (e.event) {
    case "started": return `run started · ${e.workflow || ""}`.trim();
    case "step_completed": return `done: ${step}`;
    case "step_report": return `report: ${e.summary || step}`;
    case "select_presented": return `choosing: ${step}`;
    case "select_confirmed": return `chose: ${e.option || step}`;
    case "gate_wait": return `gate: ${step}`;
    case "approved": return `approved: ${step}`;
    case "ask_opened": return `asked ${(e.asked || []).join(", ") || "nobody"}: ${step}`;
    case "ask_unresolved": return `nobody to ask: ${step}`;
    case "ask_escalated": return `escalated: ${step}`;
    case "ask_abstained": return `${e.by || "a peer"} abstained: ${step}`;
    case "ask_answered": return `${e.by || "a peer"} decided ${e.decision || ""}: ${step}`.trim();
    case "ask_declined": return `${e.by || "a peer"} declined: ${step}`;
    case "ask_discarded": return `question dropped: ${step}`;
    case "loop_limit": return `loop limit: ${step}`;
    case "loop_extended": return `loop limit raised: ${step}`;
    case "state_forced":
      return e.granted ? `move granted: ${step}` : `forced to: ${step}`;
    case "goto_requested": return `asked to move to: ${step}`;
    case "goto_denied": return `move refused: ${step}`;
    case "goto_withdrawn": return `move request withdrawn: ${step}`;
    case "goto_superseded": return `move request overtaken: ${step}`;
    case "done": return "run finished";
    case "aborted": return "run aborted";
    case "archived": return "run archived";
    default: return "";
  }
}

function msgEvents(input) {
  const focus = input.handle || "";
  // only-mode: the room's own traffic is context, and this is the reader
  // saying they are done with it. See the note above `traceOnly`.
  const only = !!input.only;
  const gapMs = input.gapMs === undefined ? TRACE_GAP_MS : input.gapMs;
  const members = input.members || [];
  const known = new Set(members.map((m) => m.handle));

  // Who is owed what, by message. One message can be owed by several
  // recipients — a batch asks each of them separately.
  const debts = {};
  for (const r of (input.owed || {}).members || []) {
    for (const m of r.messages || []) {
      if (!m.id) continue;
      (debts[m.id] = debts[m.id] || []).push({ handle: r.handle, age: m.age });
    }
  }

  // Everything that is not a message carries a wall clock and nothing else,
  // so it is merged by time against the sequenced messages. That is an
  // approximation and the only one available: the run's journal and the
  // roster are written by other hands than the mesh's sequencer.
  const side = [];
  // A join is about another member and is not a message, so only-mode leaves
  // it out — and it has to, or every member who ever joined would hold a
  // column up in a picture that is supposed to be one session's thread. The
  // run marks below are the focus session's own, which is what the mode is
  // about, so they stay.
  if (!only) {
    for (const m of members) {
      if (!m.joined_at) continue;
      side.push({
        kind: "join", at: m.joined_at, handle: m.handle,
        role: m.role, parent: m.parent, machine: m.machine,
      });
    }
  }
  for (const e of (input.journal || [])) {
    const label = traceFlowLabel(e);
    if (label) side.push({ kind: "flow", at: e.at, handle: focus, label, entry: e });
  }
  side.sort((a, b) => traceMs(a.at) - traceMs(b.at));

  const msgs = [...(input.messages || [])].sort(traceCmp);
  const merged = [];
  let i = 0;
  for (const msg of msgs) {
    const ts = traceMs(msg.ts);
    while (i < side.length && traceMs(side[i].at) <= ts) merged.push(side[i++]);
    // A daemon older than these assets serves the files from disk but runs
    // the Python it started with, so the annotation can be missing. Then the
    // address is all there is: a handle list still names its recipients, but
    // a '*' names nobody we may invent — that resolution is the member
    // graph's, and guessing it here would draw arrows to people it never
    // reached. The row says so rather than pretending either way.
    const resolved = Array.isArray(msg.recipients);
    const to = resolved
      ? msg.recipients
      : (msg.to === "*" ? [] : Array.isArray(msg.to) ? msg.to : [msg.to]);
    // The focus session is a party to this if it sent it or is being sent
    // it. Everything else is the room's business, drawn faded — and dropped
    // outright in only-mode. Dropped here, before the side events are
    // flushed, so that the gap markers that follow are measured over what
    // the reader can see rather than over a conversation that is no longer
    // on the page.
    //
    // Only-mode takes the rows the picture already calls this session's, so
    // a broadcast from a daemon too old to say who it reached falls on the
    // faded side and is hidden with the rest. That is deliberate rather than
    // an oversight: nothing here can tell who that message reached, its row
    // says so in as many words, and inventing a party from a '*' would be
    // the guess the annotation exists to refuse.
    const mine = msg.from === focus || to.includes(focus);
    if (only && !mine) continue;
    merged.push({
      kind: "msg",
      at: msg.ts,
      msg,
      from: msg.from,
      to,
      resolved,
      mine,
      external: !known.has(msg.from),
      delivered: msg.delivered || [],
      remote: msg.remote || [],
      debts: debts[msg.id] || [],
    });
  }
  while (i < side.length) merged.push(side[i++]);

  if (!gapMs) return merged;
  const out = [];
  let prev = null;
  for (const ev of merged) {
    const at = traceMs(ev.at);
    if (prev && at && at - prev >= gapMs) {
      out.push({ kind: "gap", ms: at - prev });
    }
    if (at) prev = at;
    out.push(ev);
  }
  return out;
}

/* The columns, left to right. Outsiders first — the operator is not a member
   and speaks from beside the mesh, not inside it — then members in the order
   the trace first mentions them, which for a room that grew by spawning is
   the order it grew in. */
function msgLanes(events, focus) {
  const lanes = [];
  const seen = new Map();
  const add = (key, extra) => {
    if (!key || seen.has(key)) return seen.get(key);
    const lane = { key, label: key, self: key === focus, ...extra };
    seen.set(key, lane);
    lanes.push(lane);
    return lane;
  };
  for (const ev of events) {
    if (ev.kind === "msg" && ev.external) add(ev.from, { outside: true });
  }
  for (const ev of events) {
    if (ev.kind === "join") add(ev.handle, { role: ev.role, machine: ev.machine });
    else if (ev.kind === "msg") {
      add(ev.from, ev.external ? { outside: true } : {});
      for (const h of ev.to) add(h, {});
    }
  }
  add(focus, {});   // silent, but it is what the page is about
  return lanes;
}

/* Worth a fold: a body the one-line label cannot hold. */
function traceExpandable(m) {
  const body = m.body || "";
  return body.length > 40 || body.includes("\n");
}

if (typeof module !== "undefined" && module.exports) module.exports = {
  traceMs, traceCmp, traceFlowLabel, msgEvents, msgLanes, traceExpandable,
};
