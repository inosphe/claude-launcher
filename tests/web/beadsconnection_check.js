/* Settings ▸ Beads, run against the real functions from app.js.

   The tab merges three keys per board — which file it is, which machine holds
   it, which relays may hand it out — and the peer review of claunch-6hhbz.2
   found that no harness reached any of it. `settingsworkspaces_check.js` only
   asserted the tab exists in the strip and what the section fetches, so a
   wrong chip word, a save that posts the wrong payload, or a collapse that
   never collapses all stayed green.

   What this measures:
     1. the collapsed row is the name and ONE state chip, and the controls are
        absent until it is opened (review ④: the README described this and the
        code did not do it);
     2. the chip vocabulary is the one the filter's promise rests on;
     3. the gate card's Save PUTs exactly the ticked board names to that
        relay's route, and nothing else;
     4. an environment-only relay row says WHY it cannot hold the key and is
        given no checkbox at all (D6 / review ③).
*/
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
  // `beadsSaveGate` is async; slicing from `function` would drop the keyword
  // and the vm would refuse its `await`.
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

/* ---- a DOM just rich enough for these builders ------------------------- */
/* `dataset` is modelled as a READ-ONLY accessor, the way the real DOM has it:
   `HTMLElement.prototype.dataset` is a getter with no setter, so assigning a
   whole object to it throws a TypeError under "use strict" (which app.js is).
   A plain data property here would let `el.dataset = {...}` pass in this
   harness and blank the card in a real browser -- measured, so the shape is
   copied rather than simplified. Keys are set THROUGH it: `el.dataset.x = v`. */
function el(tag, cls, text) {
  const node = {
    tag, cls: cls || "", text: text === undefined ? "" : String(text),
    children: [], handlers: {}, attrs: {}, title: "", value: "",
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(ev, fn) { (this.handlers[ev] = this.handlers[ev] || []).push(fn); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    querySelectorAll(sel) { return all(this).filter((n) => n.tag === "input"
      && (n.type || "") === "checkbox"); },
    querySelector(sel) {
      const m = /^label\[for="(.+)"\]$/.exec(sel);
      if (!m) return null;
      return all(this).find((n) => n.tag === "label" && n.htmlFor === m[1]) || null;
    },
  };
  // A fresh holder per element, exposed only through a getter.
  const data = {};
  Object.defineProperty(node, "dataset", { get: () => data });
  return node;
}
function all(node, out) {
  out = out || [];
  for (const c of node.children || []) { out.push(c); all(c, out); }
  return out;
}
const textOf = (n) => [n.text, ...(n.children || []).map(textOf)].join(" ").trim();

const sent = [];
const ctx = {
  el,
  document: {
    activeElement: null,
    createTextNode: (t) => ({ tag: "#text", text: String(t), children: [] }),
  },
  CSS: { escape: (s) => String(s) },
  beadsConn: null,
  beadsConnError: "",
  beadsConnBusy: "",
  beadsConnShowAll: false,
  beadsConnExpanded: new Set(),
  beadsProbes: {},
  beadsBoardsDraft: {},
  beadsBoardSetupMissing: () => [],
  renderWorkspaces: () => {},
  refreshBeadsConnection: async () => {},
  api: async (url, opts) => {
    sent.push({ url, opts });
    return { ok: true, status: 200, json: async () => ({}) };
  },
  globalThis: {},
};
vm.createContext(Object.assign(ctx, { tx: globalThis.tx }));
vm.runInContext(
  ["beadsConnectionRow", "beadsBoardChip", "beadsConnectionFilterBar",
   "beadsBoardIsNotable", "beadsGateCard", "beadsGateTicked", "beadsSaveGate",
   "beadsSaveGateWrites", "beadsProbeLine",
   "beadsServeCard", "beadsServeStateLine", "beadsRestartServe"]
    .map(slice).join("\n"),
  ctx);

/* ---- 1. collapsed vs expanded ----------------------------------------- */
const beads_db_INBOX = "inbox";   // beads_db.INBOX_BOARD
const local = {
  board: "alpha", kind: "workspace", db: "/w/alpha/.beads/beads.db",
  root: "/w/alpha", default_db: "/w/alpha/.beads/beads.db",
  path_exists: true, transport: "local", host: "", exists: true,
  configured: false,
};
const collapsed = ctx.beadsConnectionRow(local);
// The row's own children: a head, and nothing else.
assert.deepEqual(collapsed.children.map((c) => c.cls),
  ["beads-board-row-head"],
  "a collapsed row drew more than its name and chip");
const head = collapsed.children[0];
assert.equal(head.attrs["aria-expanded"], "false");
assert.ok(textOf(head).includes("alpha"), "the collapsed row lost the board's name");
assert.equal(head.children.filter((c) => c.cls.startsWith("badge")).length, 1,
  "a collapsed row must carry exactly one state chip");

// Opening it draws the controls.
ctx.beadsConnExpanded.add("alpha");
const opened = ctx.beadsConnectionRow(local);
assert.ok(opened.children.length > 1, "the opened row drew no controls");
assert.ok(opened.children.some((c) => c.cls === "beads-board-row-controls"),
  "the opened row has no controls block");
assert.equal(opened.children[0].attrs["aria-expanded"], "true");

// The head is the toggle, and it flips the set the re-render reads.
ctx.beadsConnExpanded.delete("alpha");
const toggleRow = ctx.beadsConnectionRow(local);
const handlers = toggleRow.children[0].handlers.click || [];
assert.equal(handlers.length, 1, "the head is not clickable");
handlers[0]();
assert.equal(ctx.beadsConnExpanded.has("alpha"), true, "clicking the head did not open it");
handlers[0]();
assert.equal(ctx.beadsConnExpanded.has("alpha"), false, "clicking again did not close it");

/* ---- 2. the chip vocabulary ------------------------------------------- */
/* The filter's promise ("only what differs") is read off these words, so each
   state must have its own and the README's four must all exist. */
const chipWords = (b) => textOf(ctx.beadsBoardChip(b));
assert.equal(chipWords(local), "local default");
assert.equal(chipWords({ ...local, configured: true }), "path set");
assert.equal(chipWords({ ...local, transport: "remote", host: "wsl-host" }),
  "remote @wsl-host");
assert.equal(chipWords({ ...local, error: "remote: refused" }), "problem");
// A remote board is never "local default" and a problem is never silent.
assert.notEqual(chipWords({ ...local, transport: "remote", host: "h" }), "local default");
// The local-only inbox is always worth seeing: it is the one board that is
// outside every repository and never handed out. (The retired
// 'claunch-default' row held this place before claunch-58gv7.)
assert.equal(ctx.beadsBoardIsNotable({ ...local, kind: "inbox" }), true,
  "the inbox board is always notable");
assert.equal(
  ctx.beadsBoardIsNotable({ ...local, kind: "workspace", configured: false,
                            transport: "local", error: null, path_exists: true }),
  false, "a plain local board must be hidden by the default filter");

/* ---- 3. the gate's Save posts exactly the ticked names ----------------- */
ctx.beadsConn = {
  boards: [local, { ...local, board: "beta" }],
  relays: [{ id: "relay1", name: "host", url: "wss://r.example",
             allow_boards: ["alpha"], allow_writes: [], editable: true,
             environment_only: false, reason: "" }],
};
const gate = ctx.beadsGateCard();
// FOUR boxes: one read and one write per board (claunch-0rz8h).
const boxes = all(gate).filter((n) => n.tag === "input");
assert.equal(boxes.length, 4, `the gate drew ${boxes.length} boxes, not two per board`);
const readBoxes = boxes.filter((n) => !/^beads-gate-write-/.test(n.id));
const writeBoxes = boxes.filter((n) => /^beads-gate-write-/.test(n.id));
assert.equal(readBoxes.length, 2, "not one read box per board");
assert.equal(writeBoxes.length, 2, "not one write box per board");
assert.equal(readBoxes[0].checked, true, "a board already allowed is not ticked");
assert.equal(readBoxes[1].checked, false);
assert.equal(writeBoxes[0].checked, false, "nothing is writable by default");

// Untick alpha, tick beta, press Save.
readBoxes[0].checked = false;
readBoxes[1].checked = true;
const save = all(gate).find((n) => n.tag === "button" && n.text === "Save read");
assert.ok(save, "the gate row has no read Save");

(async () => {
  await save.handlers.click[0]();
  assert.equal(sent.length, 1, "Save issued no request");
  assert.equal(sent[0].url, "/api/relays/relay1/allow-boards");
  assert.equal(sent[0].opts.method, "PUT");
  assert.deepEqual(JSON.parse(sent[0].opts.body), { boards: ["beta"] },
    "the save posted something other than the ticked board names");

/* ---- 3b. the write column is a separate key and a separate save -------- */
/* Two properties, and both would survive a plausible wrong implementation:
   - a single Save posting both keys would clear the column it did not
     render when one key's write failed halfway;
   - a write tick that stayed checked while its board was unreadable would
     show a permission the daemon refuses on the next call. */
ctx.beadsConn = {
  boards: [local, { ...local, board: "beta" }],
  relays: [{ id: "relay1", name: "host", url: "wss://r.example",
             allow_boards: ["alpha", "beta"], allow_writes: ["alpha"],
             editable: true, environment_only: false, reason: "" }],
};
const gateW = ctx.beadsGateCard();
const wIn = all(gateW).filter((n) => n.tag === "input"
  && /^beads-gate-write-/.test(n.id));
const rIn = all(gateW).filter((n) => n.tag === "input"
  && !/^beads-gate-write-/.test(n.id));
// alpha is readable and writable; beta is readable only.
assert.equal(rIn[0].checked, true);
assert.equal(wIn[0].checked, true, "alpha's write grant was not drawn");
assert.equal(wIn[1].checked, false, "beta was drawn as writable");
// A board that is not readable cannot be written: the box is unavailable,
// not merely refused on save.
const betaRead = rIn[1];
betaRead.checked = false;
betaRead.handlers.change[0]();
assert.equal(wIn[1].disabled, true,
  "an unreadable board's write box is still usable, so the screen offers a "
  + "permission the daemon will refuse");
assert.equal(wIn[1].checked, false, "the write tick survived losing its read tick");

const wsave = all(gateW).find((n) => n.tag === "button" && n.text === "Save write");
assert.ok(wsave, "the gate row has no write Save");
await wsave.handlers.click[0]();
assert.equal(sent.length, 2, "Save write did not issue its own request");
assert.equal(sent[1].url, "/api/relays/relay1/allow-writes",
  "the write save posted to the READ route");
assert.deepEqual(JSON.parse(sent[1].opts.body), { boards: ["alpha"] },
  "the write save posted something other than the ticked board names");

/* ---- 3c. a board named `write ...` survives the write save ------------ */
/* The write column's label reads `write <board>` so the column has a
   heading, so a board called `write beta` gets the label
   `write write beta`. Measured: the anchored single-strip form is an exact
   inverse of that prefixing (`write beta` -> `write write beta` ->
   `write beta`), so this passes either way. It is kept because the property
   is worth pinning -- a future change to an UNANCHORED or global strip, or
   to a different decoration, breaks it -- not because it separates two
   implementations. The box carries its own board name so the label need
   never be parsed at all. */
ctx.beadsConn = {
  boards: [local, { ...local, board: "write beta" }],
  relays: [{ id: "relay1", name: "host", url: "wss://r.example",
             allow_boards: ["alpha", "write beta"],
             allow_writes: ["alpha", "write beta"],
             editable: true, environment_only: false, reason: "" }],
};
const gateL = ctx.beadsGateCard();
const lsave = all(gateL).find((n) => n.tag === "button" && n.text === "Save write");
await lsave.handlers.click[0]();
assert.deepEqual(
  JSON.parse(sent[sent.length - 1].opts.body),
  { boards: ["alpha", "write beta"] },
  "a board named `write beta` did not survive the write save"
);

/* ---- 4. an environment-only relay names its reason -------------------- */
ctx.beadsConn = {
  boards: [local],
  relays: [
    { id: "relay1", name: "host", url: "wss://r.example", allow_boards: [],
      editable: true, environment_only: false, reason: "" },
    { id: "envonly", name: "env", url: "wss://env.example", allow_boards: [],
      editable: false, environment_only: true, reason: "no_row" },
  ],
};
const gate2 = ctx.beadsGateCard();
const envRow = all(gate2).find((n) => n.cls === "beads-gate-row"
  && textOf(n).includes("envonly"));
assert.ok(envRow, "the environment-only relay was not drawn at all");
assert.ok(textOf(envRow).includes("no_row"),
  "the row does not say WHY it cannot hold the key");
assert.ok(/environment/.test(textOf(envRow)), "the row does not say where it is declared");
// ...and it offers no checkbox: a toggle that would refuse every save is
// worse than a line that names the reason.
assert.equal(all(envRow).filter((n) => n.tag === "input").length, 0,
  "the environment-only row offered a toggle it can never save");
// The editable row beside it still does.
const fileRow = all(gate2).find((n) => n.cls === "beads-gate-row"
  && textOf(n).includes("relay1"));
assert.ok(all(fileRow).filter((n) => n.tag === "input").length > 0,
  "the editable row lost its boxes");

/* ---- 5. the bd serve card: a status row per board, and a restart ------ */
/* The card used to draw an on/off switch per board (claunch-wjty1).
   claunch-k4trz removed it: a board is served because it IS a server-mode
   board, not because someone turned it on. What the card must now do is say
   whether that serve ANSWERED — a wedged serve used to look healthy here —
   and offer a restart for that one board instead of the daemon's. */
ctx.beadsConn = {
  boards: [local, { ...local, board: "beta", transport: "remote", host: "h" }],
  serve: {
    addr: "127.0.0.1:47305", addr_set: true, token_set: false,
    ready: false, default_addr: "127.0.0.1:47305",
    boards: [
      { board: "alpha", state: "failed", health: "unknown", latency_ms: null,
        detail: 'bd serve exited (1): Error: operation "serve" not supported ' +
                "by the embedded-dolt backend",
        url: null, pid: null, pgid: null, started_at: null },
      { board: "beta", state: "stopped", health: "unknown" },
    ],
  },
};
sent.length = 0;
const serveCard = ctx.beadsServeCard();
const serveText = textOf(serveCard);
// The environment half is still reported, and still never echoes a token.
assert.ok(serveText.includes("127.0.0.1:47305"),
  "the card lost the address it used to show");
// The failure's own words are on the card, not collapsed into "failed".
assert.ok(/embedded-dolt backend/.test(serveText),
  "the refusal's sentence is not on the card — an operator cannot act on it");
// NO SWITCH. The switch is gone; anything that offers one is the removed
// feature coming back without the setting behind it.
const serveBoxes = all(serveCard).filter((n) => n.tag === "input");
assert.equal(serveBoxes.length, 0,
  `the card drew ${serveBoxes.length} switch(es); the on/off is gone`);
// One Restart per LOCAL board, none for a remote one: a restart here would
// restart a serve this machine does not have.
const restarts = all(serveCard).filter((n) => n.cls === "beads-serve-restart");
assert.equal(restarts.length, 1,
  `the card drew ${restarts.length} restarts; expected one, for the local board`);
assert.equal(restarts[0].text, "Restart");
assert.ok(/restart/i.test(restarts[0].title || ""),
  "the button does not say what it restarts");
assert.ok(/daemon/.test(restarts[0].title || ""),
  "the button does not say the daemon keeps running — the operator's whole " +
  "reason to prefer it over a daemon restart");
assert.ok(/hosted by another machine/.test(serveText),
  "the remote row does not say why it has no restart");

// The health word is drawn, and drawn DIFFERENTLY per value: a row that
// says "answering" and one that says "not answering" in the same words is
// the defect this round exists to remove.
const healthOne = (health, state) => {
  ctx.beadsConn = {
    boards: [local],
    serve: { addr: "", addr_set: false, token_set: false, ready: true,
             boards: [{ board: "alpha", state: state || "running", health,
                        latency_ms: health === "slow" ? 4200 : 12 }] },
  };
  const c = ctx.beadsServeCard();
  const node = all(c).find((n) => n.cls && n.cls.startsWith("beads-serve-health"));
  assert.ok(node, `no health word drawn for ${health}`);
  return { cls: node.cls, text: node.text };
};
const readyH = healthOne("ready");
const slowH = healthOne("slow");
const notH = healthOne("not-answering");
assert.equal(readyH.text, "ready");
assert.equal(slowH.text, "slow");
assert.equal(notH.text, "not-answering");
assert.ok(readyH.cls.includes("is-ready"), "the ready word is not styled as ready");
assert.ok(notH.cls.includes("is-not-answering"),
  "the not-answering word is not styled apart from ready — an operator " +
  "cannot tell a wedged serve from a healthy one at a glance");
// The latency is shown when the daemon measured one.
ctx.beadsConn = {
  boards: [local],
  serve: { addr: "", addr_set: false, token_set: false, ready: true,
           boards: [{ board: "alpha", state: "running", health: "slow",
                      latency_ms: 4210.5, url: "http://x", pid: 7 }] },
};
assert.ok(/4211 ms/.test(textOf(ctx.beadsServeCard())),
  "the card does not say how slow the slow serve was");

// The restart POSTs to the per-board route — never the daemon's.
ctx.beadsConn = {
  boards: [local],
  serve: { addr: "", addr_set: false, token_set: false, ready: true,
           boards: [{ board: "alpha", state: "running", health: "ready" }] },
};
sent.length = 0;
const restartCard = ctx.beadsServeCard();
const rbtn = all(restartCard).find((n) => n.cls === "beads-serve-restart");
await rbtn.handlers.click[0]();
assert.equal(sent.length, 1, "the restart issued no request");
assert.equal(sent[0].url, "/api/beads/serve/alpha/restart");
assert.equal(sent[0].opts.method, "POST");

  // The state line says what the daemon reported, per state.
  assert.equal(ctx.beadsServeStateLine({ state: "running", url: "http://x",
                                        pid: 7 }), "running at http://x (pid 7)");
  assert.equal(ctx.beadsServeStateLine({ state: "stopped" }), "not served here");
  assert.equal(ctx.beadsServeStateLine({ state: "starting", detail: "opening" }),
    "starting — opening");
  assert.equal(ctx.beadsServeStateLine({ state: "failed", url: "http://x" }),
    "failed at http://x");
  assert.equal(ctx.beadsServeStateLine({ state: "stopping" }), "stopping");
  // The five states are the contract with `bd_serve.SERVE_STATES` (pinned on
  // the server side by test_beads_bd_serve.py). Each must say something of
  // its own — one that does not is a row an operator cannot tell apart, and
  // an unknown state must NOT be silently drawn as an ordinary one.
  const states = ["stopped", "starting", "running", "stopping", "failed"];
  const said = states.map((state) => ctx.beadsServeStateLine({ state }));
  assert.equal(new Set(said).size, states.length,
    `two serve states draw the same line: ${JSON.stringify(said)}`);
  assert.equal(ctx.beadsServeStateLine({ state: "exploded" }),
    "unknown state exploded — this card does not know it",
    "a state this card does not know drew as though it were an ordinary one — " +
    "a server-side state added without a card change would be invisible");

  console.log("beadsconnection_check: ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});

/* ---- 6. a local-only board is never offered for hand-out --------------- */
/* claunch-k4trz item 4: `inbox` must never leave the machine. The store
   refuses the save; the card has to draw the box as unavailable, or an
   operator ticks it and gets an error for a rule they could have seen. */
// A save awaited earlier in this file leaves the busy flag set for its own
// relay; clearing it here so the assertion measures the local-only rule and
// not that relay's in-flight state.
ctx.beadsConnBusy = "";
ctx.beadsConn = {
  boards: [{ ...local, board: beads_db_INBOX, local_only: true, kind: "inbox" },
           local],
  relays: [{ id: "relay1", name: "host", url: "wss://r.example",
             allow_boards: [], allow_writes: [],
             editable: true, environment_only: false, reason: "" }],
};
const loCard = ctx.beadsGateCard();
const loBoxes = all(loCard).filter((n) => n.tag === "input");
const inboxRead = loBoxes.find((n) => n.dataset && n.dataset.board === beads_db_INBOX
  && !String(n.id).includes("write"));
const inboxWrite = loBoxes.find((n) => n.dataset && n.dataset.board === beads_db_INBOX
  && String(n.id).includes("write"));
const alphaRead = loBoxes.find((n) => n.dataset && n.dataset.board === "alpha"
  && !String(n.id).includes("write"));
assert.ok(inboxRead, "the local-only board is not drawn at all — it should be " +
  "shown and refused, not hidden");
assert.equal(inboxRead.disabled, true,
  "a local-only board offered a read box that the daemon will refuse");
assert.equal(inboxWrite.disabled, true,
  "a local-only board offered a write box that the daemon will refuse");
assert.equal(alphaRead.disabled, false,
  "the control board lost its box — this is the local-only rule, not the card");
console.log("beadsconnection_check: local-only ok");

/* ---- 6. the Check connection line reads the probe's rows --------------- */
/* `/api/beads/connection/probe` answers `boards` as the host's rows
   ({board, ready, reason, detail}). A list of names under that key made
   every board read "does not serve" (claunch-tbsay.1); these three cases are
   the three lines the row can draw for a host that answered. */
const probeAnswer = {
  machine: "wsl-host", reachable: true, reason: "", detail: "",
  boards: [
    { board: "alpha", ready: true, reason: "", detail: "" },
    { board: "beta", ready: false, reason: "not_ready", detail: "" },
  ],
};
const readyLine = ctx.beadsProbeLine(probeAnswer, "alpha");
assert.equal(readyLine.text, "wsl-host serves 'alpha' — ready");
assert.ok(!readyLine.cls.includes("error"), "a ready board drew an error line");
const notReadyLine = ctx.beadsProbeLine(probeAnswer, "beta");
assert.equal(notReadyLine.text,
  "wsl-host has 'beta' but it is not ready: not_ready");
assert.ok(notReadyLine.cls.includes("error"));
const missingLine = ctx.beadsProbeLine(probeAnswer, "gamma");
assert.equal(missingLine.text, "wsl-host does not serve 'gamma' right now");
assert.ok(missingLine.cls.includes("error"));
console.log("beadsconnection_check: probe line ok");
