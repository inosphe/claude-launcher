/* Settings ▸ Beads while the daemon is still computing (claunch-z0lu6).

   Both read models answer at once from a cache the daemon computes in a
   background task, so an answer may say `computing: true` with no rows. That
   empty answer is the interesting one, because every wrong way of drawing it
   looks like a different bug:

   * drawing it as "no boards yet" tells the operator their boards are gone;
   * storing it over the previous answer wipes rows that were true;
   * never asking again leaves the screen on "calculating" forever, and the
     one place it is guaranteed to happen is the first paint after a daemon
     restart — the moment nobody wants to reload by hand.

   What this measures:
     1. the stamp is read off the answer, and an answer without the keys (an
        older daemon) reads as a finished one, not as computing forever;
     2. a computing answer does NOT replace rows already on screen;
     3. a computing answer schedules exactly one re-poll, and a finished one
        schedules none;
     4. the cards say "calculating" instead of "no boards".

   The functions are sliced out of the real app.js; nothing here re-implements
   them. */
// Settings renderers call tx(); load the catalog with English chosen (claunch-2ybw3.13).
require("./i18n_en.cjs");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("node:assert/strict");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  let start = src.indexOf(`async function ${name}(`);
  if (start < 0) start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function el(tag, cls, text) {
  const node = {
    tag, cls: cls || "", text: text === undefined ? "" : String(text),
    children: [], handlers: {}, title: "",
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(ev, fn) { (this.handlers[ev] = this.handlers[ev] || []).push(fn); },
  };
  // The stamp lines are written by assigning `textContent`, which in a real
  // DOM replaces the element's children with one text node. A fake without
  // it would leave `text` empty and the harness's textOf blind to the line.
  Object.defineProperty(node, "textContent", {
    get: () => node.text + node.children.map((c) => c.text || "").join(""),
    set: (v) => { node.text = String(v); node.children.length = 0; },
  });
  return node;
}
const textOf = (n) => [n.text, ...(n.children || []).map(textOf)].join(" ");

let sent = [];
let reply = { ok: true, status: 200, json: async () => ({}) };
let timers = [];
let timerId = 0;
const ctx = {
  el,
  wsOpen: true,
  wsSection: "beads",
  beadsConn: null,
  beadsConnError: "",
  beadsConnStamp: null,
  beadsConnPoll: null,
  beadsConnBusy: "",
  beadsConnShowAll: false,
  beadsConnExpanded: new Set(),
  beadsProbes: {},
  BEADS_CONN_POLL_MS: 1500,
  beadsBoardsError: "",
  beadsBoardsStamp: null,
  beadsDefaultBoardName: "claunch-default",
  renderWorkspaces: () => {},
  // The cards this harness does not measure.
  beadsServeCard: () => el("section", "serve"),
  beadsGateCard: () => el("section", "gate"),
  beadsBackupCard: () => el("section", "backup"),
  beadsConnectionRow: (b) => el("div", "row", b.board),
  beadsConnectionFilterBar: () => el("div", "filter"),
  beadsBoardIsNotable: () => true,
  clearTimeout: (t) => { const i = timers.findIndex((x) => x.id === t); if (i >= 0) timers.splice(i, 1); },
  setTimeout: (fn, ms) => { timers.push({ id: ++timerId, fn, ms }); return timerId; },
  api: async (url) => { sent.push(url); return reply; },
};
vm.createContext(Object.assign(ctx, { tx: globalThis.tx }));
vm.runInContext(
  "let beadsConnActive = true;\n" +
  [slice("beadsAnswerStamp"), slice("beadsStampLine"),
   slice("refreshBeadsConnection"), slice("scheduleBeadsConnPoll"),
   slice("beadsConnectionPanel")].join("\n") +
  "\nthis.stamp = beadsAnswerStamp; this.line = beadsStampLine;" +
  "\nthis.refresh = refreshBeadsConnection;" +
  "\nthis.panel = beadsConnectionPanel;" +
  "\nthis.state = () => ({ beadsConn, beadsConnStamp, beadsConnPoll });",
  ctx
);

(async () => {
  /* ---- 1. the stamp, and the older daemon that sends none --------------- */
  const computing = ctx.stamp({ computing: true, stale: true,
                                computed_at: "", age: null, boards: [] });
  assert.equal(computing.computing, true);
  assert.equal(computing.stale, true);
  assert.equal(computing.age, null);
  assert.ok(/calculating/.test(textOf(ctx.line(computing))),
    "a computing answer drew no 'calculating' line");

  // An older daemon's answer: none of the four keys. That is a finished
  // answer, and the card must not say "refreshing" about it forever.
  const plain = ctx.stamp({ boards: [{ board: "alpha" }] });
  assert.equal(plain.computing, false, "an answer without the keys read as computing");
  assert.equal(plain.stale, false);
  assert.equal(ctx.line(plain), null,
    "an older daemon's answer grew a freshness line it never sent");

  // Age in words; a stale value says so.
  const aged = ctx.stamp({ computed_at: "2026-11-20T12:00:00Z", age: 12 });
  assert.ok(/12s ago/.test(textOf(ctx.line(aged))),
    `the age was not drawn: ${textOf(ctx.line(aged))}`);
  const staleLine = textOf(ctx.line(ctx.stamp({ computed_at: "x", age: 40, stale: true })));
  assert.ok(/refreshing/.test(staleLine), `a stale value did not say it is refreshing: ${staleLine}`);

  /* ---- 2. a computing answer does not wipe rows already on screen ------ */
  reply = { ok: true, status: 200, json: async () => ({
    boards: [{ board: "alpha" }], serve: { addr: "127.0.0.1:1" },
    relays: [], computed_at: "2026-11-20T12:00:00Z", age: 0,
    computing: false, stale: false }) };
  await ctx.refresh();
  assert.equal(ctx.state().beadsConn.boards.length, 1);
  assert.equal(timers.length, 0, "a finished answer scheduled a re-poll");

  reply = { ok: true, status: 200, json: async () => ({
    boards: [], serve: { addr: "127.0.0.1:1", boards: [], enabled: [] },
    relays: [], computed_at: "", age: null, computing: true, stale: true }) };
  await ctx.refresh();
  assert.equal(ctx.state().beadsConn.boards.length, 1,
    "a computing answer replaced the rows the operator was reading");
  assert.equal(ctx.state().beadsConnStamp.computing, true,
    "the computing answer's own facts were dropped");

  /* ---- 3. exactly one re-poll, and it asks again ----------------------- */
  assert.equal(timers.length, 1, `scheduled ${timers.length} polls, not one`);
  assert.equal(timers[0].ms, ctx.BEADS_CONN_POLL_MS);
  // A second computing answer while a poll is pending must not stack another.
  await ctx.refresh();
  assert.equal(timers.length, 1, "a second computing answer stacked a second poll");

  // Firing it issues another GET and, once the answer has rows, stops.
  reply = { ok: true, status: 200, json: async () => ({
    boards: [{ board: "beta" }], serve: {}, relays: [],
    computed_at: "2026-11-20T12:05:00Z", age: 0, computing: false, stale: false }) };
  const before = sent.length;
  const fire = timers[0].fn;
  timers.length = 0;
  // The timer callback starts the refresh without returning it, as a real
  // timer does; one macrotask tick lets the fetch chain finish.
  fire();
  await new Promise((r) => setImmediate(r));
  assert.equal(sent.length, before + 1, "the scheduled poll did not ask again");
  assert.equal(ctx.state().beadsConn.boards[0].board, "beta",
    "the answer that arrived was not the one drawn");
  assert.equal(timers.length, 0, "the poll kept polling after it had rows");

  /* ---- 4. the panel says "calculating", never "no boards" -------------- */
  ctx.beadsConn = null;
  ctx.beadsConnStamp = ctx.stamp({ computing: true, stale: true, boards: [] });
  const view = el("div");
  ctx.panel(view);
  const drawn = textOf(view);
  assert.ok(/calculating/.test(drawn),
    `the first paint while computing did not say so: ${drawn}`);
  assert.ok(!/no boards yet/.test(drawn),
    "a computing answer was drawn as an empty board list");

  // And with rows it draws the rows, with the age line above them.
  ctx.beadsConn = { boards: [{ board: "alpha" }] };
  ctx.beadsConnStamp = ctx.stamp({ computed_at: "x", age: 3 });
  const view2 = el("div");
  ctx.panel(view2);
  const drawn2 = textOf(view2);
  assert.ok(/computed 3s ago/.test(drawn2), `no age line: ${drawn2}`);
  assert.ok(!/calculating/.test(drawn2), "a finished answer still said calculating");

  console.log("beadscomputing_check: ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
