// ui-remote.js in node with a stub page (claunch-h2fou): the recent-session
// list, prev/next stepping, and the commands a desk controller sends.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "ui-remote.js"), "utf8");

function store() {
  const m = new Map();
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)),
           removeItem: (k) => m.delete(k) };
}

const listeners = {};
const sent = [];
const opened = [];
const panesOpened = [];
const ctx = {
  console,
  setInterval: () => 0,
  crypto: { getRandomValues: (a) => { a.fill(7); return a; } },
  navigator: { userAgent: "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0" },
  localStorage: store(),
  sessionStorage: store(),
  location: { hash: "#/" },
  document: { readyState: "complete", visibilityState: "visible", hasFocus: () => true,
              addEventListener: () => {} },
  addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
};
ctx.globalThis = ctx;
vm.createContext(ctx);
// app.js's script-scope names the module reads
vm.runInContext(`
  const ADDRESS_PANES = ["qa", "threads", "plan", "wrapup", "run"];
  let controlSock = { id: 1 };
  function controlSay(f) { __sent.push(f); return true; }
  function parseHash(h) {
    const raw = (h || "").split("?")[0].replace(/^#\\/?/, "");
    const p = raw.split("/").map(decodeURIComponent);
    return p[0] === "s" && p[1] ? { page: "terminal", name: p[1] } : { page: "home" };
  }
  function openSession(name) { __opened.push(name); location.hash = "#/s/" + encodeURIComponent(name); __nav(); }
  function openSessionPane(s, pane, item) { __panes.push(item ? [s, pane, item] : [s, pane]); }
`, Object.assign(ctx, {
  __sent: sent, __opened: opened, __panes: panesOpened,
  __nav: () => (listeners.hashchange || []).forEach((fn) => fn()),
}));
vm.runInContext(src, ctx);
const U = ctx.UiRemote;

const rec = () => JSON.parse(JSON.stringify(U._recent()));
function visit(name) {
  ctx.location.hash = "#/s/" + name;
  listeners.hashchange.forEach((fn) => fn());
}

// hello on connect: a stable id and a label from the user agent
U.connected();
const hello = sent.find((f) => f.type === "ui_hello");
assert.ok(hello && /^[0-9a-f]{18}$/.test(hello.client_id), JSON.stringify(hello));
assert.strictEqual(hello.label, "Chrome · Windows");
assert.strictEqual(U.clientId(), hello.client_id, "the id is kept");

// recent list: a new visit moves to the end
for (const n of ["a", "b", "c", "b"]) visit(n);
assert.deepStrictEqual(rec(), { list: ["a", "c", "b"], cursor: 2 });
let st = sent.filter((f) => f.type === "ui_state").pop();
assert.strictEqual(st.session, "b");
assert.strictEqual(st.prev, "c");
assert.strictEqual(st.next, "");
assert.deepStrictEqual(Array.from(st.panes), ["qa", "threads", "plan", "wrapup", "run"]);

// prev twice walks back without reordering; next comes forward
assert.strictEqual(U.command({ action: "session_prev", args: {} }), true);
assert.strictEqual(U.command({ action: "session_prev", args: {} }), true);
assert.deepStrictEqual(opened.slice(-2), ["c", "a"]);
assert.deepStrictEqual(rec(), { list: ["a", "c", "b"], cursor: 0 });
assert.strictEqual(U.command({ action: "session_prev", args: {} }), false, "nothing before the first");
assert.strictEqual(U.command({ action: "session_next", args: {} }), true);
assert.strictEqual(opened[opened.length - 1], "c");
st = sent.filter((f) => f.type === "ui_state").pop();
assert.strictEqual(st.prev, "a");
assert.strictEqual(st.next, "b");

// opening another session from the middle puts it at the end
visit("d");
assert.deepStrictEqual(rec(), { list: ["a", "c", "b", "d"], cursor: 3 });

// a pane of the session on screen; an unknown pane or no session does nothing
assert.strictEqual(U.command({ action: "open_pane", args: { pane: "threads" } }), true);
assert.deepStrictEqual(Array.from(panesOpened[panesOpened.length - 1]), ["d", "threads"]);
assert.strictEqual(U.command({ action: "open_pane", args: { pane: "nope" } }), false);
assert.strictEqual(U.command({ action: "open_pane", args: { pane: "qa", session: "q1", item: "qa-1" } }), true);
assert.deepStrictEqual(Array.from(panesOpened[panesOpened.length - 1]), ["q1", "qa", "qa-1"]);
ctx.location.hash = "#/";
assert.strictEqual(U.command({ action: "open_pane", args: { pane: "run" } }), false);
assert.strictEqual(U.command({ action: "open_pane", args: { pane: "run", session: "x" } }), true);

// open_hash takes dashboard addresses only; unknown actions are ignored
assert.strictEqual(U.command({ action: "open_hash", args: { hash: "#/beads" } }), true);
assert.strictEqual(ctx.location.hash, "#/beads");
assert.strictEqual(U.command({ action: "open_hash", args: { hash: "javascript:alert(1)" } }), false);
assert.strictEqual(U.command({ action: "toString", args: {} }), false);
assert.strictEqual(U.command({ action: "open_session", args: { session: "z" } }), true);
assert.strictEqual(opened[opened.length - 1], "z");

// a label set by the person is said again
const before = sent.length;
assert.strictEqual(U.setLabel("Desk PC"), "Desk PC");
const again = sent.slice(before).find((f) => f.type === "ui_hello");
assert.strictEqual(again.label, "Desk PC");

console.log("ui_remote_logic ok");
