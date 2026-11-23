/* A rail card's listeners must not hold the poll that built them
   (claunch-1aayg.1.1.1).

   The rail reconciles in place: a card drawn by one poll is kept by the next
   and the one after, for as long as its session lives. An arrow made inside
   refreshSessions closes over the row's block scope and through it over the
   call's whole environment -- entries, planRows, every local some inner
   function reads -- so each kept card held its own poll's environment alive.
   A heap snapshot of a long-lived dashboard held 592 refreshSessions
   environments and 3602 row scopes this way, about 2.75 GB of a 3.39 GB heap,
   and the cycle collector walked all of it on every pass.

   This harness draws real cards with the real row builder and reads each
   listener's closure chain off V8 ([[Scopes]], through node's inspector).
   The listeners come from railRowActs, which closes over the name alone; the
   assertion is that no scope on the chain is refreshSessions'. It then
   presses every listener once, so a handler that lost its name to the move
   shows up here as a wrong call rather than in the browser.

   The DOM stubs and the slices are sessionpins_check's, which draws the same
   rows. */
const inspector = require("inspector");
const fs = require("fs");
const path = require("path");

const root = path.join(__dirname, "..", "..");
const src = fs.readFileSync(path.join(
  root, "src", "claude_launcher", "web", "static", "app.js"), "utf8");
const html = fs.readFileSync(path.join(
  root, "src", "claude_launcher", "web", "static", "index.html"), "utf8");
const css = fs.readFileSync(path.join(
  root, "src", "claude_launcher", "web", "static", "style.css"), "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}
function constLine(name) {
  const m = src.match(new RegExp(`^const ${name} = .+$`, "m"));
  if (!m) throw new Error(`cannot locate ${name} in app.js`);
  return m[0] + "\n";
}
/* The rail card's key table, which railCardKey dispatches on. Sliced whole
   rather than retyped: a binding this harness stubbed out by hand would let
   `f` keep pinning here after the page had moved it. */
function keyTable() {
  const a = src.indexOf("const RAIL_CARD_KEYS = [");
  if (a < 0) throw new Error("cannot locate RAIL_CARD_KEYS in app.js");
  const b = src.indexOf("\n];", a);
  if (b <= a) throw new Error("unbalanced RAIL_CARD_KEYS");
  return src.slice(a, b + 3);
}
/* The pin block whole: the storage, the helpers, the toggle. */
function pinsBlock() {
  const a = src.indexOf("const SESSION_PIN_KEY");
  const b = src.indexOf("/* ---- end rail pins", a);
  if (a < 0 || b <= a) throw new Error("cannot locate the rail pins block");
  return src.slice(a, b);
}
/* The group helpers the rail needs to draw a section: the open tab's state. */
function groupBlock() {
  const a = src.indexOf("const SESSION_GROUP_TAB_KEY");
  const b = src.indexOf("/* ---- rail pins", a);
  if (a < 0 || b <= a) throw new Error("cannot locate the group tab block");
  return src.slice(a, b);
}
/* The filter sync, which is what applies the state filter to the rows. */
function filterBlock() {
  const a = src.indexOf("function sessionCategory(");
  const b = src.indexOf("/* ---- rail keyboard focus", a);
  if (a < 0 || b <= a) throw new Error("cannot locate the session filter block");
  return src.slice(a, b);
}

/* ---- stub DOM ---- */
function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), dataset: {}, style: {
      setProperty() {},
    },
    attrs: {}, title: "", type: "", tabIndex: undefined, handlers: {},
    appendChild(c) { n.kids.push(c); c.parentNode = n; return c; },
    append(...cs) { cs.forEach((c) => n.appendChild(c)); },
    addEventListener(name, fn) { n.handlers[name] = fn; },
    setAttribute(name, value) { n.attrs[name] = value; },
    focus() {},
    contains(other) { return other === n || descendants(n).includes(other); },
    querySelector(sel) {
      const cls = sel.startsWith(".") ? sel.slice(1) : null;
      return descendants(n).find((k) => cls && k.classes.has(cls)) || null;
    },
    querySelectorAll(sel) {
      if (sel === "li[data-name]") {
        return descendants(n).filter((k) => k.tag === "li" && k.dataset.name);
      }
      const cls = sel.startsWith(".") ? sel.slice(1) : null;
      return descendants(n).filter((k) => cls && k.classes.has(cls));
    },
    getBoundingClientRect() { return { height: 20 }; },
    get textContent() { return n.text; },
    set textContent(v) { n.text = String(v); },
    get className() { return [...n.classes].join(" "); },
    set className(v) { n.classes = new Set(String(v).split(/\s+/).filter(Boolean)); },
    get innerHTML() { return ""; },
    set innerHTML(v) { n.kids = []; },
    get offsetHeight() { return 20; },
    get clientHeight() { return 800; },
  };
  n.classList = {
    add: (...cs) => cs.forEach((c) => n.classes.add(c)),
    remove: (...cs) => cs.forEach((c) => n.classes.delete(c)),
    contains: (c) => n.classes.has(c),
    toggle: (c, on) => (on ? n.classes.add(c) : n.classes.delete(c)),
  };
  return n;
}
function descendants(n, out = []) {
  for (const k of n.kids) { out.push(k); descendants(k, out); }
  return out;
}
const document = {
  createElement: node,
  createDocumentFragment: () => node("fragment"),
  createTextNode: (text) => ({ textContent: text }),
  addEventListener() {},
  querySelectorAll() { return []; },
};
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

const list = node("ul");
const termPin = node("button");
const elements = { "session-list": list, "term-pin": termPin };
const $ = (id) => elements[id] || null;

const store = new Map();
const writes = [];
const localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, v); writes.push([k, v]); },
  removeItem: (k) => store.delete(k),
};
// A pin remembered by an earlier visit, and a stale one for a session that
// is no longer in the fleet -- the prune has to drop the second and keep
// the first.
store.set("claunch_session_pins:/t/local/", JSON.stringify(["s2", "gone"]));

let served = { sessions: [] };
const api = async () => ({ ok: true, status: 200, json: async () => served });
const location = { hash: "" };

/* Everything the row builder leans on that this harness is not about. */
const stubs = `
let sessionsCache = [], currentName = null, currentPage = "home";
let attachedPid = null, linkState = "down", sessName = null, snapshotName = null;
let keptTerms = new Map();
let briefingLLM = true, ragConfigured = false;
let sessionGroupOrder = [], sessionGroupByMesh = false, sessionGroupByWorkspace = false;
let sessionFilter = "current";
const SESSION_FILTERS = ["current", "running", "killed", "paused", "archived"];
const meshCache = [];
function railHeld() { return false; }
let railRedrawPending = false;
function forgetDeadSessions() {}
function refreshResumeChoices() {}
function refreshParentChoices() {}
function renderHome() {}
function syncBulkActions() {}
function syncMobileBars() {}
function renderTermHandle() {}
function applyCflowBadges() {}
function applyGotoFlash() {}
function applyRailQuiet() {}
function applyBriefingCards() {}
/* The reader's own note line, stubbed for the same reason as the briefing
   decoration below: its wording and its stylesheet contract are
   railnote_check's subject, not this harness's. */
function decorateNoteRow(li, s) {}
function decorateProgressRow(li, s) {}
function decorateProcsRow(li, s) {}
function decorateBriefingRow(li, s) {}
function terminalOnScreen() { return false; }
function attach() {}
function setStatusBadge() {}
function reconcileKillUiState() {}
function openSpawnModal(name) { calls.push(["spawn", name]); }
function openDetail(name) { calls.push(["detail", name]); }
function sessionWorkspaceLabel(v) { return v; }
function sessionGroupValue(group, s) { return group === "mesh" ? sessionMeshGroup(s) : "ws"; }
function railCardKey(ev, name) { calls.push(["key", name]); return true; }
function syncRailKeys() {}
function railFocusedCardName() { return null; }
function restoreRailFocus() {}
function refreshRailSeen() {}
function ctxNoteOnRow() {}
function ctxRailLine() { return null; }
function tpsRailLine() { return null; }
function railCwdLine() { return el("span", "rail-cwd"); }
function railSeenLine() { return el("span", "rail-seen"); }
function railMetaText() { return ""; }
function handleTag() { return null; }
function railMeshTags() { return []; }
function sessMeshes() { return []; }
function sessionMeshGroup() { return "(no mesh)"; }
`;


const calls = [];
const ctx = {};
new Function(
  "exports", "document", "el", "api", "$", "location", "localStorage", "BASE",
  "calls",
  stubs + slice("byLineage") + groupBlock() + pinsBlock()
  + slice("regroupDepths") + slice("sessionGroupRows") + filterBlock()
  + slice("refreshSessions") + slice("railRowActs")
  + `
function openSession(name) { calls.push(["open", name]); }
async function setObservePin(name, on) { calls.push(["observe", name, on]); }
function observePinTitle(name, on) { return on ? "on" : "off"; }
Object.assign(exports, {
  refresh: refreshSessions,
  pinned: sessionPinnedNames,
  setCache: (v) => { sessionsCache = v; },
});`)(ctx, document, el, api, $, location, localStorage, "/t/local/", calls);

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

const session = new inspector.Session();
session.connect();
const post = (method, params) => new Promise((resolve, reject) =>
  session.post(method, params, (err, res) => (err ? reject(err) : resolve(res))));

/* The closure chain V8 keeps for `fn`, innermost first, as the inspector
   names it: "Closure (railRowActs)", "Block", "Global", ... */
async function scopesOf(fn) {
  globalThis.__railScopeProbe = fn;
  try {
    const { result } = await post("Runtime.evaluate",
      { expression: "globalThis.__railScopeProbe" });
    const props = await post("Runtime.getProperties",
      { objectId: result.objectId, ownProperties: false });
    const sc = (props.internalProperties || []).find((p) => p.name === "[[Scopes]]");
    if (!sc) return null;
    const list = await post("Runtime.getProperties",
      { objectId: sc.value.objectId, ownProperties: true });
    return list.result.filter((p) => /^\d+$/.test(p.name))
      .map((p) => p.value.description);
  } finally {
    delete globalThis.__railScopeProbe;
  }
}

const rows = () => list.querySelectorAll("li[data-name]");
const row = (name) => rows().find((r) => r.dataset.name === name);
const button = (name, cls) => row(name).querySelector(cls);

(async () => {
  served = { sessions: [
    { name: "s1", status: "busy" },
    { name: "s2", status: "idle", parent: "s1", observe_pin: true },
    { name: "s3", status: "exited" },
  ] };
  await ctx.refresh();
  // A second poll with the same records keeps the cards in place -- the case
  // the leak lived in: the card, and whatever its listeners hold, outlive the
  // poll that built them.
  await ctx.refresh();
  check("the rail drew its cards", rows().map((r) => r.dataset.name), ["s1", "s2", "s3"]);

  // Every listener the row builder hangs on a card or its buttons.
  const hung = [];
  for (const r of rows()) {
    const name = r.dataset.name;
    for (const [ev, fn] of Object.entries(r.handlers)) hung.push([name, "li", ev, fn]);
    for (const cls of [".sess-info", ".sess-pin", ".sess-observe", ".sess-plus"]) {
      const b = r.querySelector(cls);
      if (!b) continue;
      for (const [ev, fn] of Object.entries(b.handlers)) hung.push([name, cls, ev, fn]);
    }
  }
  check("each card hangs click+keydown on the row and a click on every button it draws",
        hung.map(([n, where, ev]) => `${n} ${where} ${ev}`),
        ["s1 li click", "s1 li keydown", "s1 .sess-info click", "s1 .sess-pin click",
         "s1 .sess-observe click", "s1 .sess-plus click",
         "s2 li click", "s2 li keydown", "s2 .sess-info click", "s2 .sess-pin click",
         "s2 .sess-observe click", "s2 .sess-plus click",
         "s3 li click", "s3 li keydown", "s3 .sess-info click", "s3 .sess-pin click",
         "s3 .sess-observe click"]);

  const held = [];
  let read = 0;
  for (const [name, where, ev, fn] of hung) {
    const scopes = await scopesOf(fn);
    if (!scopes) continue;
    read += 1;
    if (scopes.some((d) => /refreshSessions/.test(d))) {
      held.push(`${name} ${where} ${ev}: ${scopes.join(" > ")}`);
    }
  }
  check("the inspector read every listener's closure chain", read, hung.length);
  check("no card listener closes over refreshSessions' environment", held, []);

  // Each listener still does what the inline arrow did, for its own card.
  const stop = () => { let n = 0; return { n: () => n, stopPropagation() { n += 1; } }; };
  calls.length = 0;
  row("s2").handlers.click();
  row("s2").handlers.keydown({ key: "Enter", target: row("s2"), currentTarget: row("s2") });
  const stops = [];
  for (const cls of [".sess-info", ".sess-plus"]) {
    const e = stop();
    button("s2", cls).handlers.click(e);
    stops.push(e.n());
  }
  ctx.setCache([{ name: "s2", observe_pin: true }]);
  const eo = stop();
  button("s2", ".sess-observe").handlers.click(eo);
  stops.push(eo.n());
  await new Promise((r) => setTimeout(r, 0));
  check("the row opens, the keys go to railCardKey, and each button acts on its own session",
        calls, [["open", "s2"], ["key", "s2"], ["detail", "s2"], ["spawn", "s2"],
                ["observe", "s2", false]]);
  check("every button stops the press before it reaches the row", stops, [1, 1, 1]);
  const ep = stop();
  button("s3", ".sess-pin").handlers.click(ep);
  await new Promise((r) => setTimeout(r, 0));
  check("the pin toggles its own session", [ctx.pinned().includes("s3"), ep.n()], [true, 1]);

  session.disconnect();
  if (failures) {
    console.error(`railscope_check: ${failures} failing`);
    process.exit(1);
  }
  console.log("railscope_check: ok");
})().catch((e) => { console.error(e); process.exit(1); });
