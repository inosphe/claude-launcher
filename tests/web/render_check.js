/* Run the real mesh-page panels (Connections, Daemon order) against a stub
   DOM and inspect what they built and what they send. Complements
   layout_check.js, which checks the cluster maths the flow view draws with.
   The Topology diagram these checks used to cover was removed from the mesh
   page (claunch-5rlvv); its wiring lives in Connections and its cluster
   reorder in Daemon order, which are checked here. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

const a = src.indexOf("const RING = {");
const b = src.indexOf("/* The send/add forms must survive the 2s poll");
if (a < 0 || b <= a) throw new Error("cannot locate the mesh panel section");
// The roster's role helpers live beside the rail code, outside this section.
const h = src.indexOf("/* Every role a roster row holds");
const hEnd = src.indexOf("/* The meshes a rail row speaks for", h);
if (h < 0 || hEnd <= h) throw new Error("cannot locate the role helpers");
const code = src.slice(h, hEnd) + src.slice(a, b);

/* ---- stub DOM --------------------------------------------------------- */
function node(tag) {
  const n = {
    tag, attrs: {}, kids: [], text: "", classes: new Set(), handlers: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    appendChild(c) { this.kids.push(c); return c; },
    addEventListener(k, fn) { (this.handlers[k] ||= []).push(fn); },
    closest() { return null; },
    get textContent() { return this.text; },
    set textContent(v) { this.text = String(v); },
  };
  n.classList = {
    add: (...cs) => cs.forEach((c) => n.classes.add(c)),
    contains: (c) => n.classes.has(c),
  };
  return n;
}
const document = {
  createElementNS: (_ns, tag) => node(tag),
  createElement: (tag) => node(tag),
};
const window = { addEventListener() {} };

function el(tag, cls, text) {
  const n = node(tag);
  if (cls) String(cls).split(/\s+/).forEach((c) => c && n.classes.add(c));
  if (text !== undefined) n.text = String(text);
  return n;
}
const refreshMeshView = () => {};
const refreshMeshList = () => {};
/* The requests the panel sends are half of what it does, so they are
   recorded rather than swallowed: a switch that draws correctly and PATCHes
   the wrong pair is the failure worth catching. */
const sent = [];
const api = async (path, opts) => {
  sent.push({ path, ...(opts || {}) });
  return { ok: true, json: async () => ({}) };
};
let confirmAnswer = true;
const confirm = () => confirmAnswer;
const alert = () => {};
function meshDotClass(r) {
  if (r === "idle") return "idle";
  if (r === "busy" || r === "starting") return "busy";
  if (r === "remote-connected") return "starting";
  return "exited";
}

const ctx = {};
new Function(
  "exports", "document", "window", "el", "refreshMeshView", "refreshMeshList",
  "api", "confirm", "alert", "meshDotClass",
  code +
  "\nObject.assign(exports, {renderWiring, renderPeerOrder, meshMoveOrder," +
  " setFocus: (v) => { meshFocus = v; }, getFocus: () => meshFocus});"
)(ctx, document, window, el, refreshMeshView, refreshMeshList, api, confirm,
  alert, meshDotClass);

/* ---- walk helpers ------------------------------------------------------ */
function all(root, pred, out = []) {
  if (pred(root)) out.push(root);
  for (const k of root.kids) all(k, pred, out);
  return out;
}
/* Classes arrive two ways: svg() writes a `class` attribute, while the
   interaction code calls classList.add. Both count. */
const hasClass = (n, c) =>
  n.classes.has(c) || String(n.attrs.class || "").split(/\s+/).includes(c);
const withClass = (root, c) => all(root, (n) => hasClass(n, c));
const byTag = (root, t) => all(root, (n) => n.tag === t);

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

/* ---- a two-machine mesh with a spawn tree on each ---------------------- */
const info = {
  name: "team", self: "work-pc", primary: null, authority: "work-pc",
  peers: [
    { machine: "work-pc", rank: 0, self: true, ok: null, queued: 0,
      members: ["lead", "w-api", "w-web"] },
    { machine: "laptop", rank: 1, self: false, ok: true, queued: 0,
      members: ["scout", "probe"] },
  ],
  members: [
    { handle: "lead", parent: null, machine: "", role: "lead",
      session: "s0", reachability: "idle", owed: 0 },
    { handle: "w-api", parent: "lead", machine: "", role: "worker",
      session: "s1", reachability: "busy", owed: 2 },
    { handle: "w-web", parent: "lead", machine: "", role: "worker",
      session: "s2", reachability: "idle", owed: 0 },
    { handle: "scout", parent: null, machine: "laptop", role: "scout",
      session: "s3", reachability: "remote-connected", owed: 0 },
    { handle: "probe", parent: "scout", machine: "laptop", role: "worker",
      session: "s4", reachability: "remote-connected", owed: 0 },
  ],
  links: [
    { a: "work-pc", b: "laptop", enabled: true, cuttable: true, editable: true },
  ],
  // A wired mesh: the two roots reach each other (the packaged rule), each
  // child hangs off its parent, and `lead` has wired one of its workers to
  // the other cluster's root by hand. Everything else is closed — which is
  // most of the ten pairs, and is exactly what does NOT get drawn.
  member_links: [
    { a: "lead", b: "w-api", enabled: true },     // spawn: drawn as an elbow
    { a: "lead", b: "w-web", enabled: true },     // spawn: drawn as an elbow
    { a: "lead", b: "scout", enabled: true },     // root <-> root
    { a: "lead", b: "probe", enabled: false },
    { a: "w-api", b: "w-web", enabled: false },   // siblings are strangers
    { a: "w-api", b: "scout", enabled: true },    // wired by hand
    { a: "w-api", b: "probe", enabled: false },
    { a: "w-web", b: "scout", enabled: false },
    { a: "w-web", b: "probe", enabled: false },
    { a: "scout", b: "probe", enabled: true },    // spawn: drawn as an elbow
  ],
};

/* ---- the Connections panel: who may message whom ---------------------- */
{
  ctx.setFocus(null);
  const box = ctx.renderWiring(info);
  const opts = byTag(box, "option");
  check("the picker offers every member", opts.length === 6, opts.length);
  // With nobody selected the panel is the wiring as it stands: the open
  // pairs, which is the short list and the one somebody chose.
  const rows = withClass(box, "mesh-member");
  check("a row per connected pair", rows.length === 5, rows.length);
  check("each pair can be disconnected",
        byTag(box, "button").every((b) => b.text === "Disconnect"));
}
{
  ctx.setFocus("w-api");
  const box = ctx.renderWiring(info);
  const rows = withClass(box, "mesh-member");
  check("a row per other member", rows.length === 4, rows.length);
  const labels = byTag(box, "button").map((b) => b.text);
  check("connected rows disconnect, closed rows connect",
        labels.filter((t) => t === "Disconnect").length === 2
          && labels.filter((t) => t === "Connect").length === 2, labels);
  check("the bulk edits are offered",
        labels.includes("connect to all") && labels.includes("isolate"), labels);
  // Lineage is called out on the row, because cutting along a spawn edge is
  // the one disconnect that also stops a child reporting.
  const kin = withClass(box, "mesh-kin");
  check("the parent row says so", kin.length === 1 && kin[0].text === "parent",
        kin.map((k) => k.text));
  check("the picker keeps the selection",
        byTag(box, "option").some((o) => o.value === "w-api" && o.selected));
}
{
  // One member is nobody to talk to, and the panel says that rather than
  // drawing an empty list under a picker with one name in it.
  ctx.setFocus(null);
  const box = ctx.renderWiring({
    name: "solo", members: [info.members[0]], member_links: [],
  });
  check("a one-member mesh has nothing to wire",
        withClass(box, "mesh-member").length === 0
          && byTag(box, "select").length === 0);
}
/* ---- the daemon order: a move is the whole order, sent once ------------ */
{
  const peers = [
    { machine: "a", rank: 0 }, { machine: "b", rank: 1 }, { machine: "c", rank: 2 },
  ];
  const order = (m, d) => JSON.stringify(ctx.meshMoveOrder(peers, m, d));
  check("a move down swaps with the next", order("b", 1) === '["a","c","b"]', order("b", 1));
  check("a move up swaps with the previous", order("b", -1) === '["b","a","c"]', order("b", -1));
  check("the top cannot move up", ctx.meshMoveOrder(peers, "a", -1) === null);
  check("the bottom cannot move down", ctx.meshMoveOrder(peers, "c", 1) === null);
  check("an unknown daemon moves nowhere", ctx.meshMoveOrder(peers, "z", 1) === null);
  // The daemon's list may arrive out of rank order; the move reads ranks.
  const shuffled = [peers[2], peers[0], peers[1]];
  check("the order follows rank, not the list's position",
        JSON.stringify(ctx.meshMoveOrder(shuffled, "c", -1)) === '["a","c","b"]');
}
{
  const box = ctx.renderPeerOrder(info);
  const rows = withClass(box, "mesh-order-row");
  check("a row per daemon, in rank order",
        rows.map((r) => r.attrs["data-machine"]).join() === "work-pc,laptop",
        rows.map((r) => r.attrs["data-machine"]));
  const meta = rows.map((r) => withClass(r, "meta")[0].text);
  check("each row counts its agents",
        /3 agents/.test(meta[0]) && /2 agents/.test(meta[1]), meta);
  check("rank 0 is named the authority", /authority/.test(meta[0]), meta[0]);
  const buttons = rows.map((r) => byTag(r, "button"));
  check("a move up and a move down on each row",
        buttons.every((bs) => bs.length === 2), buttons.map((bs) => bs.length));
  check("rank 0 cannot move up, the last cannot move down",
        buttons[0][0].disabled === true && buttons[1][1].disabled === true
          && !buttons[0][1].disabled && !buttons[1][0].disabled);

  // Moving the laptop up hands it the authority: asked first, then the
  // whole order is PUT to the peers route.
  sent.length = 0;
  confirmAnswer = false;
  buttons[1][0].handlers.click[0]();
  check("a declined handover sends nothing", sent.length === 0, sent);
  confirmAnswer = true;
  buttons[1][0].handlers.click[0]();
  check("the move PUTs the new order once", sent.length === 1, sent);
  check("...to the mesh's peers route",
        sent[0] && sent[0].path === "/api/mesh/team/peers" && sent[0].method === "PUT",
        sent[0]);
  check("...carrying the whole order",
        sent[0] && sent[0].body === '{"order":["laptop","work-pc"]}', sent[0] && sent[0].body);
}
{
  // A mirror cannot reorder: the authority does. It says where, and offers
  // no buttons that the daemon would refuse.
  const mirror = { ...info, primary: "work-pc", authority: "work-pc" };
  const box = ctx.renderPeerOrder(mirror);
  check("a mirror shows no move buttons", byTag(box, "button").length === 0);
  check("a mirror names the authority to reorder on",
        withClass(box, "wf-note").some((n) => /reorder on work-pc/.test(n.text)));
}

console.log(failures ? `\n${failures} failure(s)` : "all render checks passed");
process.exit(failures ? 1 : 0);
