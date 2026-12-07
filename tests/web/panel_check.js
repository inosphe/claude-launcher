/* The session detail is one node with two homes — the rail down the right of
   a wide screen, and the page slot on a phone — and which one it is in is
   decided in JS, not by a media query. That makes it exactly the kind of rule
   a stylesheet cannot be asked to prove: slice the real functions out of
   app.js, drive them against a stub DOM, and check where the node lands, when
   it is up, that opening it re-fits the terminal it just narrowed, and what
   closing it leaves behind. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

/* ---- stub DOM ---- */
function node(id) {
  const n = { id, kids: [], parentNode: null, _html: "", classes: new Set() };
  n.appendChild = (c) => {
    if (c.parentNode) c.parentNode.kids = c.parentNode.kids.filter((k) => k !== c);
    c.parentNode = n; n.kids.push(c); return c;
  };
  n.insertBefore = (c, ref) => {
    if (c.parentNode) c.parentNode.kids = c.parentNode.kids.filter((k) => k !== c);
    c.parentNode = n; n.kids.splice(n.kids.indexOf(ref), 0, c); return c;
  };
  Object.defineProperty(n, "innerHTML", {
    get() { return n._html; }, set(v) { n._html = v; },
  });
  n.classList = {
    add: (c) => n.classes.add(c),
    toggle: (c, on) => (on ? n.classes.add(c) : n.classes.delete(c)),
    contains: (c) => n.classes.has(c),
  };
  n.attrs = {};
  n.dataset = {};
  n.setAttribute = (k, v) => { n.attrs[k] = String(v); };
  n.getAttribute = (k) => (k in n.attrs ? n.attrs[k] : null);
  n.addEventListener = () => {};
  n.text = "";
  Object.defineProperty(n, "textContent", {
    get() { return n.text; }, set(v) { n.text = String(v); },
  });
  return n;
}
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) String(cls).split(/\s+/).forEach((c) => c && n.classes.add(c));
  if (text !== undefined) n.textContent = text;
  return n;
}
const kidsOf = (n, cls) => n.kids.filter((k) => k.classes.has(cls));
const ids = {};
for (const id of ["layout", "sidebar", "main", "mobile-bottom",
                  "detail-split", "sess-view"]) {
  ids[id] = node(id);
}
// as index.html declares them: the rail, the page slot, the phone's bottom
// bar — and the detail, with its resize handle beside it, sitting in the
// page slot until the layout moves the pair
ids.layout.appendChild(ids.sidebar);
ids.layout.appendChild(ids.main);
ids.layout.appendChild(ids["mobile-bottom"]);
ids.main.appendChild(ids["detail-split"]);
ids.main.appendChild(ids["sess-view"]);
const $ = (id) => ids[id] || (ids[id] = node(id));
// The page's <body> wears the mode classes the details panel turns on and
// off (detail-float, claunch-arhf5.2); the stub keeps the same surface the
// real node has for that.
const document = { querySelectorAll: () => [], body: node("body") };

let narrow = false;
const MOBILE_MQ = { get matches() { return narrow; } };
// the real one is "#terminal is not hidden and the phone's rail is not over
// it"; what the head cares about is only the answer
let termUp = true;
const terminalOnScreen = () => termUp;

/* The parts not under test, defined in the same scope as the sliced code so
   they share its state. showView and syncLayout mirror the real ones: both
   end in syncDetailPanel, and neither decides whether the detail is up — the
   router does, from the address. go() stands in for the browser: assigning
   the hash fires hashchange, which routes. attach() mirrors the real one only
   in what route() depends on — that it takes the terminal to the named
   session, through showView, and re-marks the detail button, which is how
   walking into the terminal an open panel already describes lights it. */
const stubs = `
let currentPage = "terminal", currentName = "coder2";
let sessName = null, sessPollTimer = null, sessStartBox = null, sessSendBox = null;
let sessRunFold = null, sessRunStops = 0;
function stopSessRun() { sessRunStops++; }
// The panel's own floating window (claunch-arhf5.2) is floatpane_check's and
// detailfloat_browser.cjs's subject; here it only has to answer whether the
// panel is a window, which syncDetailPanel reads back to decide where the
// node goes.
let floatDetailOn = false;
function detailFloatOn() { return floatDetailOn; }
function openDetailWindow() { floatDetailOn = true; }
function closeDetailWindow() { floatDetailOn = false; }
// The role panels' own state and poll: their content is rolepanel_check's,
// but dropping/repointing the panel has to take them down with it, so the
// hooks have to exist here too.
let sessQuickJobBox = null, sessKidsBox = null, sessKidsStops = 0;
function stopSessKids() { sessKidsStops++; }
let detailWasUp = false;
let refreshes = 0, gone = null, fits = 0;
let term = {}, location = { hash: "#/s/coder2" };
// One history entry per assignment, as the browser keeps them: a link
// followed is a new entry with no state; Back (goBack) returns to an entry
// the router has already stamped.
const history = {
  state: null,
  replaceState(st, _t, h) { this.state = st; if (h !== undefined) location.hash = h; },
};
const refreshUrgent = [];
function refreshSession(urgent) { refreshes++; refreshUrgent.push(urgent === true); }
// The panel's kept /meta answers (claunch-m793w), and what was drawn from one.
const sessMetaKept = new Map();
const drawnMeta = [];
function renderSession(data) { drawnMeta.push(data.name); }
function refitSoon() { fits++; }
function showView(name) {
  currentPage = name;
  syncLayout();
}
function syncLayout() { syncDetailPanel(); }
function go(hash) {
  gone = hash;
  if (location.hash === hash) { route(); return; }
  location.hash = hash; history.state = null; route();
}
function attach(name) {
  currentName = name; term = {}; showView("terminal"); markDetailRow();
}
// Walking back into a terminal nudges its socket, which is the link's affair
// and reconnect_check's to test; here it only has to exist.
function reconnectNow() {}
function stopWfPoll() {}
function stopMsgPoll() {}
function openTrace() {}
function stopMeshPoll() {}
function stopFlowPoll() {}
function closeWorkspaces() {}
function stopWindowPoll() {}
function stopStatsPoll() {}
function stopBeadsPoll() {}
function stopReportsPoll() {}
function closeTranscript() {}
function openWorkflow() {}
function openMesh() {}
function openFlowTopology() {}
function openWorkspaces() {}
function openWindowPage() {}
function openStatsPage() {}
function openReports() {}
function openHome() { showView("home"); }
function openFlows() { showView("flows"); }
function openBeads() { showView("beads"); }
function openSettings() { showView("settings"); }
function openCli() {}
function openTranscript() {}
function openNewSession() {}
/* The mesh handle a row/head wears when it differs from the session name
   (sesshandle_check's subject); here it is only a call that has to
   resolve. */
function handleTag(name) { return null; }
function refreshMeshList() {}
function refreshWorkflowChoices() {}
function refreshCflow() {}
function sessVscodeButton() { return el("button", "wf-btn", "VS Code"); }
/* The head's float toggle and the painter behind it (claunch-arhf5.1.2) are
   floatpane_check's and detailfloat_browser.cjs's subject; here they only
   have to resolve, so the head and the panel's sync still run. */
function sessFloatButton() { return el("button", "wf-btn sess-float", "⇗ float"); }
function paintDetailFloat() {}
/* Closing and loading are the panel's two empties (claunch-arhf5.1.2). The
   layering itself is sesshead_static_check's subject, so both come down to
   the one node this harness knows the panel by. */
function clearSessView(view) {
  const node = view || $("sess-view");
  if (node) node.innerHTML = "";
}
function sessBodyNode(view) { return view; }
function sessLoadingNote() {
  const view = $("sess-view");
  if (!view) return;
  clearSessView(view);
  view.appendChild(el("p", "wf-note", "loading…"));
}
`;

// The two pages that are objects rather than functions; route() calls them.
globalThis.ObserverPage = { open() {}, stop() {} };
globalThis.ChatPanel = { open() {}, stop() {} };
const ctx = {};
new Function(
  "exports", "$", "document", "MOBILE_MQ", "setInterval", "clearInterval",
  "el", "terminalOnScreen",
  stubs +
  ["const hiddenSkippedPolls = new Map();", slice("visiblePoll"),
   slice("parseHash"), slice("hashQuery"), slice("hashDetail"),
   slice("hashWithDetail"), slice("syncDetailPanel"), slice("markDetailRow"),
   slice("dropDetail"), slice("openDetail"), slice("repointDetail"),
   slice("closeDetail"), slice("route"), slice("routeOpen"),
   // The head now carries the session's directory line (railcwd_check's
   // subject); here these are only calls that have to resolve.
   slice("shortenPath"), slice("cwdSplit"), slice("cwdShort"), slice("cwdLine"),
   // The two head buttons' words depend on the session's state, and the head
   // writes them in place now rather than being rebuilt (claunch-arhf5.1.2).
   slice("sameSetupTitle"), slice("spawnTitle"),
   slice("openSession"), slice("sessHead"), "// The phone \u22ef on the head (claunch-0a5nk.5) is mobiledetail_browser.cjs's\n// subject; here it only has to resolve.\nfunction sessHeadMoreButton() { return el(\"button\", \"wf-btn sess-head-more\", \"\u22ef\"); }\n"].join("\n") +
  `
Object.assign(exports, {
  parseHash, syncDetailPanel, openDetail, closeDetail, dropDetail, showView,
  sessHead,
  page: () => currentPage, open: () => sessName, polls: () => refreshes,
  urgent: () => refreshUrgent.slice(),
  went: () => gone, fits: () => fits, cur: () => currentName,
  setPage: (p) => { currentPage = p; }, setCur: (c) => { currentName = c; },
  goto: (h) => { location.hash = h; history.state = null; route(); },
  goBack: (h) => { location.hash = h; history.state = { routed: true }; route(); },
  hash: () => location.hash,
  runFold: () => sessRunFold, runStops: () => sessRunStops,
  holdRun: () => { sessRunFold = "the open fold"; },
  kidsBox: () => sessKidsBox, kidsStops: () => sessKidsStops,
  holdKids: () => { sessKidsBox = "the children roster"; },
  keepMeta: (name, data) => { sessMetaKept.set(name, data); },
  drawnMeta: () => drawnMeta.slice(),
});`
)(ctx, $, document, MOBILE_MQ, () => 1, () => {}, el, terminalOnScreen);

let failures = 0;
const check = (name, cond, extra) => {
  if (cond) return;
  failures++;
  console.log(`FAIL ${name}${extra === undefined ? "" : " — " + JSON.stringify(extra)}`);
};
const view = ids["sess-view"];
const split = ids["detail-split"];   // its resize handle, carried along
const where = () => (view.parentNode || {}).id;
const up = () => !view.classes.has("hidden");
const handleUp = () => !split.classes.has("hidden");

/* ---- routing: /info is gone ---- */
check("info link lands on the terminal",
      ctx.parseHash("#/s/coder2/info").page === "terminal" &&
      ctx.parseHash("#/s/coder2/info").name === "coder2",
      ctx.parseHash("#/s/coder2/info"));
check("plain session link still attaches",
      ctx.parseHash("#/s/coder2").page === "terminal");
check("the detail query is not part of the page",
      ctx.parseHash("#/chat?detail=coder2").page === "chat" &&
      ctx.parseHash("#/s/coder2?detail=coder3").name === "coder2",
      ctx.parseHash("#/s/coder2?detail=coder3"));
check("the threads page carries its view mode and thread (claunch-zny1o)",
      JSON.stringify(ctx.parseHash("#/threads")) === JSON.stringify({ page: "threads", view: "", id: "", msg: "" }) &&
      JSON.stringify(ctx.parseHash("#/threads/tree/th-1")) ===
        JSON.stringify({ page: "threads", view: "tree", id: "th-1", msg: "" }) &&
      ctx.parseHash("#/threads/newest").view === "newest",
      ctx.parseHash("#/threads/tree/th-1"));
/* The fourth segment names a message (claunch-6t2m1.1.1): a reference link
   lands on that message. Three segments keep naming no message, so every
   address written before this still reads the way it did. */
check("a thread address may name a message (claunch-6t2m1.1.1)",
      JSON.stringify(ctx.parseHash("#/threads/tree/th-1/m-3a240cbb")) ===
        JSON.stringify({ page: "threads", view: "tree", id: "th-1", msg: "m-3a240cbb" }) &&
      ctx.parseHash("#/threads/tree/th-1").msg === "",
      ctx.parseHash("#/threads/tree/th-1/m-3a240cbb"));
check("no session page in the router",
      !["#/s/a/info", "#/s/a", "#/", "#/flows"].some((h) => ctx.parseHash(h).page === "session"));

/* ---- wide: the right rail ---- */
narrow = false;
ctx.syncDetailPanel();
check("wide: it docks in #layout, not in a page", where() === "layout", where());
check("wide: to the right of #main, left of the phone bar — its resize handle between them",
      ids.layout.kids.map((k) => k.id).join(",") ===
        "sidebar,main,detail-split,sess-view,mobile-bottom",
      ids.layout.kids.map((k) => k.id));
check("wide: closed by default", !up());
check("wide: carries .docked", view.classes.has("docked"));
check("wide: the resize handle is down with it",
      !handleUp() && split.parentNode === ids.layout);

ctx.goto("#/s/coder2");
const fitsBefore = ctx.fits();
ctx.openDetail("coder2");
check("wide: opening writes the address", ctx.hash() === "#/s/coder2?detail=coder2", ctx.hash());
check("wide: opening does not change the page", ctx.page() === "terminal", ctx.page());
check("wide: the rail is up", up() && where() === "layout");
check("wide: it polls", ctx.polls() === 1, ctx.polls());
// The read the opened panel waits on goes outside the page's read batch
// (claunch-az31y.2); the 5 s poll (setInterval, not run here) calls it bare.
check("wide: the opening read is urgent", ctx.urgent()[0] === true, ctx.urgent());
// it just took a column off #main, and no resize event says so
check("wide: opening re-fits the terminal", ctx.fits() === fitsBefore + 1);
check("wide: the handle is up beside it", handleUp() && split.parentNode === ids.layout);

const fitsOpen = ctx.fits();
ctx.openDetail("coder2");                      // the same button closes it
check("wide: the button toggles it off", !up() && ctx.open() === null);
check("wide: ...and takes it out of the address", ctx.hash() === "#/s/coder2", ctx.hash());
check("wide: closing gives the width back", ctx.fits() === fitsOpen + 1);

// A session the panel has read before is drawn from its kept answer at
// once, and still read again behind it (claunch-m793w).
ctx.keepMeta("coder2", { name: "coder2" });
const pollsKept = ctx.polls();
ctx.openDetail("coder2");
check("wide: a kept answer is drawn at once", ctx.drawnMeta().join() === "coder2", ctx.drawnMeta().join());
check("wide: ...with no loading line", !String(view.innerHTML || "").includes("loading"), view.innerHTML);
check("wide: ...and is read again", ctx.polls() === pollsKept + 1, ctx.polls());
ctx.openDetail("coder2");
check("wide: closed again", !up());
check("wide: the handle goes down with it", !handleUp());

/* ---- wide: the rail is the address's, on every page ---- */
/* It used to live only in memory: a link to another page (the Operator tab,
   say) left some session's rail docked beside that page, and a reload of the
   same address then showed no rail at all. Every page link carries no
   `detail`, so following one closes it; an address that carries one opens
   it, reload or not. */
for (const page of ["#/chat", "#/observer", "#/beads", "#/flows",
                    "#/settings", "#/", "#/wf/default|C:/w", "#/mesh/m1"]) {
  ctx.goto("#/s/coder2");
  ctx.openDetail("coder2");
  const fitsAt = ctx.fits();
  ctx.goto(page);
  check(`wide: a link to ${page} closes the rail`, !up() && ctx.open() === null,
        { open: ctx.open(), up: up() });
  check(`wide: ...and gives ${page} the width back`, ctx.fits() === fitsAt + 1);
}
for (const page of ["#/chat", "#/observer", "#/beads", "#/"]) {
  ctx.dropDetail();                            // a fresh load: nothing in memory
  ctx.goto(page + "?detail=coder3");
  check(`wide: ${page}?detail= opens the rail beside that page`,
        up() && ctx.open() === "coder3" && where() === "layout",
        { open: ctx.open(), up: up(), where: where() });
}
ctx.goto("#/chat?detail=coder3");
ctx.goBack("#/chat");                      // Back, from the ⓘ that opened it
check("wide: Back past the ⓘ closes it again", !up() && ctx.open() === null);
ctx.goto("#/s/coder2");
ctx.openDetail("coder2");
ctx.goBack("#/s/coder2");                      // ...and on the terminal it describes
check("wide: Back past the ⓘ on a terminal closes it too (it is not a terminal switch)",
      !up() && ctx.open() === null && ctx.hash() === "#/s/coder2",
      { open: ctx.open(), hash: ctx.hash() });
ctx.goto("#/?detail=coder3");                  // opened over home, then a rail row
ctx.goto("#/s/coder2");
check("wide: walking from a page into a terminal carries the open rail along",
      up() && ctx.open() === "coder2" && ctx.hash() === "#/s/coder2?detail=coder2",
      { open: ctx.open(), hash: ctx.hash() });
ctx.closeDetail();

/* ---- wide: the rail describes the session on screen ---- */
/* The rail is not in the URL, so nothing re-aims it when the terminal
   changes unless the router does. Left behind, it labels the session we came
   FROM — and its Workflow block then offers to open another session's run,
   which is exactly how one gets read as the other. */
ctx.setCur("coder2");
ctx.openDetail("coder2");
ctx.goto("#/s/coder3");
check("the terminal moved", ctx.cur() === "coder3", ctx.cur());
check("the open rail follows it", ctx.open() === "coder3", ctx.open());
check("...and the address says so, in place",
      ctx.hash() === "#/s/coder3?detail=coder3", ctx.hash());
check("and is still up", up() && where() === "layout");
check("re-aiming re-polls at once", ctx.polls() > 0);

ctx.goto("#/s/coder3");
check("re-entering the same terminal keeps it", ctx.open() === "coder3");
check("...in the address too", ctx.hash() === "#/s/coder3?detail=coder3", ctx.hash());

ctx.closeDetail();
ctx.goto("#/s/coder2");
check("a closed rail does not spring open", ctx.open() === null && !up(),
      { open: ctx.open(), up: up() });

/* ---- the run fold does not follow the panel to another session ---- */
/* It holds a poll aimed at one (directory, scope). Carried across a repoint it
   would keep reading the run we just navigated away from, under the new
   session's name. */
ctx.openDetail("coder2");
ctx.holdRun();
const stops = ctx.runStops();
ctx.openDetail("coder3");                      // repoint
check("re-aiming lets go of the open run fold", ctx.runFold() === null);
check("...and stops its poll", ctx.runStops() > stops);
ctx.holdRun();
ctx.closeDetail();
check("closing the panel does too",
      ctx.runFold() === null && ctx.runStops() > stops + 1);

/* ---- and neither does a leader's children roster ---- */
/* Same reason, one poll further: it is aimed at one session's subtree, and
   carried across a repoint it would list the previous leader's children
   under the new session's name. */
ctx.openDetail("coder2");
ctx.holdKids();
const kidStops = ctx.kidsStops();
ctx.openDetail("coder3");                      // repoint
check("re-aiming lets go of the children roster", ctx.kidsBox() === null);
check("...and stops its poll", ctx.kidsStops() > kidStops);
ctx.holdKids();
ctx.closeDetail();
check("closing the panel does too",
      ctx.kidsBox() === null && ctx.kidsStops() > kidStops + 1);
ctx.setCur("coder2");

/* ---- the header's `details` says whether it would close ---- */
/* Pressing it is a toggle for the session on screen and a re-aim for any
   other, and those look nothing alike to the user pressing it. Lit means the
   next press closes. */
const pressed = () => $("term-details").getAttribute("aria-pressed");
check("closed rail leaves the button unlit", pressed() === "false", pressed());
ctx.openDetail("coder2");
check("open on the terminal on screen lights it", pressed() === "true");
ctx.openDetail("coder3");                      // another row's ⓘ, terminal unmoved
check("open on some other session does not", pressed() === "false", pressed());
ctx.goto("#/s/coder3");                        // ...until we walk into it
check("walking into that terminal lights it", pressed() === "true", pressed());
ctx.closeDetail();
check("closing puts it out", pressed() === "false");
ctx.goto("#/s/coder2");
check("and it says which press it is offering",
      $("term-details").title.includes("metadata"), $("term-details").title);
ctx.openDetail("coder2");
check("...a close, once it is the panel's ×",
      $("term-details").title.includes("close"), $("term-details").title);
ctx.closeDetail();

/* ---- the panel head keeps its × everywhere; only the verbs drop ---- */
/* Docked beside its own terminal, the header chip also closes the panel, but
   it sits outside the panel, so the panel keeps its own × (claunch-tk08h).
   An "Open terminal" for the terminal already on screen is still noise. */
const headOf = (name) => ctx.sessHead({ name, status: "idle" });
narrow = false; termUp = true;
ctx.setCur("coder3");
let h = headOf("coder3");
check("docked beside its own terminal: the × stays",
      kidsOf(h, "sess-close").length === 1);
check("...and no Open terminal that opens what is open",
      !kidsOf(h, "wf-btn").some((b) => b.text === "Open terminal"));
check("...but Spawn same setup and VS Code, which have no other way in, stay — "
      + "and the panel's own float toggle, which has no other home since it "
      + "left the terminal toolbar (claunch-arhf5.1.2)",
      kidsOf(h, "wf-btn").map((b) => b.text).join(",") === "Spawn same setup,VS Code,⇗ float",
      kidsOf(h, "wf-btn").map((b) => b.text));
check("...but still says which session", h.kids[0].text === "coder3");

h = headOf("s7");
// wf-btn is the head's verbs: Spawn, Spawn same setup, VS Code
// (claunch-rvly4), Open PR, Open terminal — and, since it left the terminal
// toolbar, the panel's own float toggle (claunch-arhf5.1.2). The × is its
// own class. The phone's ⋯ (claunch-0a5nk.5) is a wf-btn too but no verb, so
// it is left out of the count, and three of the verbs sit in its box (span
// .sess-head-extra, `display: contents` wider than a phone), so the box is
// opened up; mobiledetail_browser.cjs holds what the ⋯ does.
const verbs = (head) => head.kids
  .flatMap((k) => (k.classes.has("sess-head-extra") ? k.kids : [k]))
  .filter((k) => k.classes.has("wf-btn") && k.text !== "⋯");
check("aimed elsewhere it keeps both ways out and the spawn and PR verbs",
      kidsOf(h, "sess-close").length === 1 && verbs(h).length === 6);
check("...and says it is elsewhere", kidsOf(h, "sess-elsewhere").length === 1);

termUp = false;                                // a page is over the terminal
h = headOf("coder3");
check("with the terminal covered both come back — there is no chip on screen",
      kidsOf(h, "sess-close").length === 1 && verbs(h).length === 6);

termUp = true; narrow = true;                  // and a phone has no header at all
h = headOf("coder3");
check("on a phone both stay", kidsOf(h, "sess-close").length === 1 &&
      verbs(h).length === 6);
narrow = false;
ctx.setCur("coder2");

/* ---- narrow: the page slot ---- */
narrow = true;
ctx.goto("#/s/coder2");
ctx.openDetail("coder2");
check("narrow: it moves into the page slot", where() === "main", where());
check("narrow: and takes the page", ctx.page() === "session", ctx.page());
check("narrow: it is up", up());
check("narrow: drops .docked", !view.classes.has("docked"));
check("narrow: the handle is a page sign, not a column", !handleUp());

ctx.goto("#/");                                // leaving the page closes it
check("narrow: leaving the page closes it", ctx.open() === null && !up());

ctx.dropDetail();
ctx.goto("#/s/coder2?detail=coder2");         // a reload of the detail page
check("narrow: the address alone brings the page back",
      ctx.page() === "session" && ctx.open() === "coder2" && up(),
      { page: ctx.page(), open: ctx.open() });

ctx.goto("#/s/coder2");
ctx.openDetail("coder2");
ctx.goto("#/s/coder3");                        // ...and so does another terminal
check("narrow: a terminal takes the slot back rather than re-aiming the rail",
      ctx.open() === null && !up() && ctx.page() === "terminal",
      { open: ctx.open(), page: ctx.page() });
ctx.setCur("coder2");                          // that navigation really moved

ctx.goto("#/s/coder2");
ctx.openDetail("coder2");
ctx.closeDetail();
check("narrow: close hands the slot back", ctx.went() === "#/s/coder2", ctx.went());
check("...to the terminal", ctx.page() === "terminal", ctx.page());
ctx.goto("#/");
ctx.openDetail("coder2");
ctx.closeDetail();
check("narrow: opened over home, it closes back to home",
      ctx.went() === "#/" && ctx.page() === "home", { went: ctx.went(), page: ctx.page() });

/* ---- back to wide: the node moves, nothing is duplicated ---- */
narrow = false;
ctx.goto("#/s/coder2");
ctx.openDetail("coder2");
check("re-widening puts it back on the right, once",
      where() === "layout" && ids.main.kids.length === 0 &&
      ids.layout.kids.filter((k) => k.id === "sess-view").length === 1 &&
      ids.layout.kids.filter((k) => k.id === "detail-split").length === 1,
      { main: ids.main.kids.length, layout: ids.layout.kids.map((k) => k.id) });

/* ---- the real refreshSession keeps what it read (claunch-m793w.1) ---- */
/* The stub above stands in for it; this drives the real one, so a read that
   stops keeping its answer -- or keeps a refusal, or keeps an answer for a
   session the panel has already left -- is caught. */
{
  const vm = require("vm");
  const box = vm.createContext({ answers: [], drawn: [] });
  vm.runInContext(`
let sessName = "coder2";
const SESS_META_KEEP = 2;
const sessMetaKept = new Map();
const viewNode = { innerHTML: "", appendChild() {} };
function $() { return viewNode; }
function el() { return {}; }
function renderSession(data) { drawn.push(data.name); }
const sentOpts = [];
async function api(_path, opts) { sentOpts.push(opts); const a = answers.shift(); if (a.during) a.during(); return a.resp; }
function reply(status, body, during) {
  answers.push({ during, resp: { ok: status === 200, status, json: async () => body } });
}
` + "async " + slice("refreshSession"), box);
  const run = (code) => vm.runInContext(code, box);
  (async () => {
    run('reply(200, { name: "coder2" })');
    await run("refreshSession()");
    check("refresh: an answer read is kept for the next open",
          run('sessMetaKept.get("coder2") && sessMetaKept.get("coder2").name') === "coder2");
    run('sessName = "gone"; reply(404, { error: "no such session" })');
    await run("refreshSession()");
    check("refresh: a refusal is not kept", run('sessMetaKept.has("gone")') === false);
    run('sessName = "a"; reply(200, { name: "a" }, () => { sessName = "b"; })');
    await run("refreshSession()");
    check("refresh: an answer for a session left mid-read is not kept",
          run('sessMetaKept.has("a")') === false);
    run('sessName = "b"; reply(200, { name: "b" })');
    await run("refreshSession()");
    run('sessName = "c"; reply(200, { name: "c" })');
    await run("refreshSession()");
    check("refresh: bounded, the oldest goes first",
          run("[...sessMetaKept.keys()].join()") === "b,c", run("[...sessMetaKept.keys()].join()"));
    // claunch-az31y.2: refreshSession(true) -- the panel opening -- reads
    // outside the batch; the bare call of the poll stays in it.
    run('sentOpts.length = 0; reply(200, { name: "c" }); reply(200, { name: "c" })');
    await run("refreshSession(true)");
    await run("refreshSession()");
    check("refresh: the opening read goes outside the batch, the poll stays in it",
          run("JSON.stringify(sentOpts.map((o) => !!(o && o.noBatch)))") === "[true,false]",
          run("JSON.stringify(sentOpts)"));
    console.log(failures ? `\n${failures} failure(s)` : "all panel checks passed");
    process.exit(failures ? 1 : 0);
  })().catch((err) => { console.error(err); process.exit(1); });
}
