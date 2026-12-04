/* One form, two tabs — the session modal, run against the real functions.

   Creating a session and spawning a child were two forms: the `#/new` page's
   `#new-session` and a wizard `buildSpawnForm` assembled in JavaScript. They
   asked the same questions, so every row existed twice and the two copies
   drifted. There is one form now — the shipped markup — and the modal
   BORROWS it: the node is moved into `#modal-body` on open and put back in
   `#new-view` on close.

   That arrangement has failure modes of its own, and they are what this
   harness holds:

   - The borrow itself. A form left in the modal body is a form the next
     dialog deletes (`body.innerText = ""`), and a form never moved back is
     a `#/new` page with nothing on it. Open and close are checked as a
     round trip, including the spawn box's remembered size, which is the one
     piece of state that has to be read off the box BEFORE the class that
     sizes it is dropped.
   - The tab. It is not a view: it sets the single answer the two paths
     differ on — whether a parent is named — and nothing else. So the values
     an operator typed must survive it, the parent picker and the strip must
     never disagree about which tab that makes it, and the title and the
     submit button have to follow.
   - The rows that only a child has. Three of them moved onto the shared
     form with this change and had no checks before it: the mesh row's
     refusal ("-"), the Connect list the spawn wizard owned, and the run
     refusal a cleared Workflow row travels as. Each is a key the daemon
     reads, so each is checked at the payload.
   - The seed. The leader's quick job fills three pickers and a task, and
     the option sets arrive afterwards — a seeded answer set before the
     fills is one those fills can drop, which is why it is applied twice.

   The entry points and the success path are checked against the source
   text: they are single call sites, and what can break about them is that
   somebody rewires one of the three buttons to something else. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
const css = fs.readFileSync(path.join(STATIC, "style.css"), "utf8");

let failures = 0;
function check(label, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) return;
  failures++;
  console.error(`FAIL ${label}\n  got  ${g}\n  want ${w}`);
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  let depth = 0;
  // From the BODY's brace, not the first one: a default argument (`opts =
  // {}`) puts a pair in the signature, and counting from there closes the
  // function at the wrong place.
  for (let j = src.indexOf(") {", start) + 2; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* ---- the markup the modal borrows ------------------------------------- */
const formStart = html.indexOf('<form id="new-session">');
const formEnd = html.indexOf("</form>", formStart);
const formHtml = html.slice(formStart, formEnd);
check("the form still sleeps inside the page's own view",
      html.lastIndexOf('<div id="new-view"', formStart) >= 0, true);
check("the tab strip is inside the form, so the borrow carries it",
      formHtml.includes('id="new-tabs"'), true);
check("both tabs are declared, with the New session tab selected",
      [...formHtml.matchAll(/id="(new-tab-\w+)"[\s\S]*?aria-selected="(\w+)"/g)]
        .map((m) => [m[1], m[2]]),
      [["new-tab-new", "true"], ["new-tab-spawn", "false"]]);
check("the parent row has an id, since the New session tab folds it away",
      formHtml.includes('<label id="new-parent-row">Parent'), true);
check("the connect row is a frame the mesh poll fills",
      /<div id="new-connect-row" class="hidden"><\/div>/.test(formHtml), true);
check("the page head is addressable, since the box carries the title",
      formHtml.includes('id="new-page-head"'), true);
check("the strip is styled on its own classes, not on a modal selector",
      /\.sess-modal-tabs \{/.test(css) &&
      /\.sess-modal-tab\[aria-selected="true"\] \{/.test(css), true);
check("the form drops its page column width inside the box",
      /#modal-overlay\.spawn-open #new-session \{ max-width: none; \}/.test(css),
      true);

/* ---- the three ways in, and the one way to #/new ---------------------- */
check("the session row's + and the detail panel's Spawn button both open it",
      (src.match(/openSpawnModal\((?:(?:target|s)\.)?name\)/g) || []).length, 2);
check("the leader's quick job opens it with its pickers as the seed",
      /openSpawnModal\(s\.name, \{ seed: \{[\s\S]{0,200}quick: true/.test(src),
      true);
check("openSpawnModal is the spawn tab with the opener pinned",
      /openSessionModal\(\{ tab: "spawn", parent: parentName,/.test(src), true);
check("the #/new route keeps its name and its mesh argument",
      /case "new": showView\("new"\); openNewSession\(r\.mesh\);/.test(src),
      true);
check("the page opener does not create an overlay",
      slice("openNewSession").includes("openSessionModal("), false);
check("the PR wizard gives the borrowed form back before clearing the body",
      /async function openPrModal\(sessionName\) \{[\s\S]{0,400}if \(sessionModal\) sessionModalClose\(\);/
        .test(src), true);

/* ---- the success path ------------------------------------------------- */
const submit = src.slice(src.indexOf('$("new-session").addEventListener("submit"'));
check("a created session closes the box it was created in",
      /if \(sessionModal\) sessionModalClose\(\{ route: false \}\);/.test(submit),
      true);
check("...and the rail is awaited before the route to the new session",
      // The route is the shared entry point now (contract
      // `claunch-canvas-view-mode-e6w1s` 2.5): the literal hash assignment
      // lives inside openSession, past this slice, so what is pinned here is
      // the call to it.
      submit.indexOf("await refreshSessions();") <
        submit.indexOf("openSession(made.name)"), true);
check("...and a spawn from the open session refreshes its children list",
      /if \(parent && sessName === parent\.name\) refreshSessKids\(\);/
        .test(submit), true);
check("a blank worktree name is the daemon's to fill, spelt per endpoint",
      /body\.worktree = typed \|\| \(parent \? "auto" : ""\);/.test(submit),
      true);
check("the picks the next opening starts from are written down",
      /saveSpawnRecall\(\{\s*parent: parent \? parent\.name : "",/.test(submit),
      true);
// The Worktree row is read through the same predicate that greys it, so a
// value left standing on a row the policy or the directory closed cannot
// reach the daemon as an answer.
check("the payload reads the worktree row only while it may be answered",
      /const worktreeUsable = worktreeRowUsable\(\);\s*const worktreeMode = worktreeUsable \? newWorktreeMode\(\) : "";/
        .test(submit), true);
check("the mode joins the recall, and a closed row keeps the last answer",
      /worktree_mode: worktreeUsable \? worktreeMode : spawnRecall\(\)\.worktree_mode,/
        .test(submit), true);
check("...and the name, the reuse pick and the rebase base stay out of it",
      ((src.match(/const SPAWN_RECALL_FIELDS = \[([\s\S]*?)\];/) || [, ""])[1]
        .match(/worktree\w*/g)) || [],
      ["worktree_mode"]);

// The daemon's own prompt is unticked on the form's row and answered as
// daemon_prompt: false; the modal must neither grey the box nor drop the key
// from either payload, or an untick silently gives the child the prompt.
{
  const config = new Function(`${slice("sessionFormConfig")}; return sessionFormConfig;`)();
  for (const mode of ["new", "spawn"]) {
    check(`the ${mode} payload carries daemon_prompt`,
          config(mode).payload.includes("daemon_prompt"), true);
    check(`the ${mode} form leaves the daemon prompt box editable`,
          config(mode).editable.includes("daemon_prompt"), true);
    // Same for the workspace's own prompt: its box is a prompt_pack_ chip.
    check(`the ${mode} payload carries workspace_prompt`,
          config(mode).payload.includes("workspace_prompt"), true);
  }
}

/* ---- the rows one launch spends ----------------------------------------
   The form is one long-lived node and everything on it stands until somebody
   changes it, which is right for the answers that describe a TEAM and wrong
   for the ones that describe a job. The issue body was in the second group
   and treated as the first: it stayed in the box after its session was
   created, so the next child was filed on the board under the previous
   child's goal while the operator was looking at a task they had just
   retyped (claunch-ke7ke). */
const SPENT = JSON.parse(
  (src.match(/const SESSION_FORM_SPENT = (\[[\s\S]*?\]);/) || [, "[]"])[1]);
/* The three after it are the thread fence's (claunch-m21yg): they describe
   THIS launch's first conversation, so a topic left standing names the next
   session's thread after the previous one's job. */
check("the issue body is spent by its launch, beside the task it belongs to",
      SPENT.slice(0, 6), ["name", "note", "resume", "task", "context", "issue_text"]);
check("the first thread's rows are spent with the launch that used them",
      SPENT.slice(-3), ["thread_title", "thread_text", "thread_guests"]);
check("a created session clears its note on the form too (claunch-zy9yk)",
      /if \(f\.note\) f\.note\.value = "";/.test(submit), true);
check("...and sends a written note with the launch",
      /body\.note = f\.note\.value\.trim\(\);/.test(src), true);
check("a created session clears it on the form",
      /f\.issue_text\.value = "";/.test(submit), true);
check("...and says so, since the modal's restore would otherwise put it back",
      /if \(sessionModal\) sessionModal\.spent = new Set\(SESSION_FORM_SPENT\);/
        .test(submit), true);
check("...which is the one thing that restore steps over",
      /if \(spent && spent\.has\(control\.name\)\) continue;/
        .test(slice("sessionModalClose")), true);

/* ---- the stub DOM ----------------------------------------------------- */
function classList(node) {
  return {
    add: (c) => node.classes.add(c),
    remove: (c) => node.classes.delete(c),
    contains: (c) => node.classes.has(c),
    toggle: (c, on) => (on === undefined
      ? (node.classes.has(c) ? node.classes.delete(c) : node.classes.add(c))
      : (on ? node.classes.add(c) : node.classes.delete(c))),
  };
}
function node(tag = "div", id = "") {
  const n = {
    tag, id, kids: [], textContent: "", title: "", value: "", type: "",
    checked: false, disabled: false, className: "", classes: new Set(),
    attrs: {}, handlers: {},
    appendChild(k) {
      // A move, like the real appendChild: the borrow depends on the node
      // leaving its old home, and a stub that copies it would pass a check
      // the browser fails.
      if (k && k.parent) k.parent.kids = k.parent.kids.filter((x) => x !== k);
      n.kids.push(k);
      if (k) k.parent = n;
      return k;
    },
    append(...ks) { ks.forEach((k) => n.appendChild(k)); },
    removeChild(k) { n.kids = n.kids.filter((x) => x !== k); return k; },
    setAttribute(k, v) { n.attrs[k] = v; },
    getAttribute(k) { return n.attrs[k]; },
    addEventListener(name, fn) { (n.handlers[name] ||= []).push(fn); },
    fire(name) { (n.handlers[name] || []).forEach((fn) => fn({})); },
    querySelectorAll() { return []; },
    querySelector(sel) {
      return sel === "button[type=submit]" ? n._submit
        : sel === ".modal-box" ? n._boxChild : null;
    },
    getBoundingClientRect() { return { width: n._w || 0, height: n._h || 0 }; },
    style: {},
    get innerHTML() { return ""; },
    set innerHTML(v) { if (v === "") n.kids.length = 0; },
    get innerText() { return ""; },
    set innerText(v) { if (v === "") n.kids.length = 0; },
  };
  n.classList = classList(n);
  return n;
}
function picker(pairs = []) {
  const sel = node("select");
  sel.options = pairs.map(([l, v]) => Object.assign(node("option"),
                                                    { textContent: l, value: v }));
  sel.appendChild = (o) => { sel.options.push(o); return o; };
  Object.defineProperty(sel, "innerHTML", {
    get: () => "", set: (v) => { if (v === "") sel.options.length = 0; },
  });
  return sel;
}

const ids = {};
function $(id) { return ids[id] || null; }
for (const id of ["modal-overlay", "modal-body", "modal-actions", "modal-title",
                  "new-view", "new-tabs", "new-page-head", "new-parent-row", "new-session-actions",
                  "new-handle-row", "new-connect-row", "new-tab-new",
                  "new-tab-spawn", "create-status", "create-error"]) {
  ids[id] = node("div", id);
}
ids["modal-overlay"].classes.add("hidden");
const modalBox = node("div", "modal-box");
ids["modal-overlay"]._boxChild = modalBox;
ids["modal-overlay"].appendChild(modalBox);

const form = node("form", "new-session");
form.parent = picker([["(none — a session of its own)", ""],
                      ["lead — running", "lead"]]);
form.mesh = picker();
form.handle = node("input");
form.role = picker([["(no role)", ""], ["worker", "worker"]]);
form.workflow = picker([["(none)", ""], ["improv-worker", "improv-worker"]]);
form.context = node("input");
form.task = node("textarea");
form.name = node("input");
form.args = node("input");
form.profile = picker([["work", "work"], ["home", "home"]]);
form.null_token = node("input");
form.worktree_mode = { value: "" };
form.cwd = picker([["(daemon cwd)", ""],
                   ["launcher — F:/works/claude-launcher",
                    "F:/works/claude-launcher"]]);
form.beads = { value: "new" };
form.issue = picker([["(pick an issue)", ""]]);
form._submit = Object.assign(node("button"), { textContent: "Create" });
form._submit.attrs.type = "submit";
ids["new-session"] = form;
ids["new-session-actions"].appendChild(form._submit);
ids["new-view"].appendChild(form);

let parentNow = null;
const calls = [];
/* The bag the sliced module closed over. Mutated in place rather than
   rebuilt, so a check can change what the functions see. */
const state = {
  meshCache: [], workflowsCache: [], calls, recall: {}, urgent: [],
  parent: () => parentNow,
  candidate: (m) => !!m && m.live !== false,
  workspaces: [{ name: "launcher", path: "F:/works/claude-launcher" }],
};
const stored = {};
const localStorage = {
  getItem: (k) => (k in stored ? stored[k] : null),
  setItem: (k, v) => { stored[k] = String(v); },
};

const ctx = {};
new Function(
  "exports", "$", "document", "window", "localStorage", "location", "api",
  "state",
  `let meshCache = state.meshCache, workflowsCache = state.workflowsCache;
let newWfPicked = false, pendingNewMesh = "";
let pendingWorktreeMode = "";
let newWorktreeFor = "held", issuesFor = "held", issuesRead = true,
    issueFilter = "held";
let sessName = "lead";
let sessionModal = null; let createBusy = false;
let sessionConnectHandles = [], sessionConnectPicked = [];
let sessionConnectFor = null, sessionParentMeta = {};
const BASE = "b";
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = text;
  return n;
}
function spawnParent() { return state.parent(); }
function spawnRecall() { return state.recall; }
function readNewFormDraft() { return state.draft || null; }
function saveNewFormDraft() { state.draftSaves = (state.draftSaves || 0) + 1; }
function connectCandidate(m) { return state.candidate(m); }
function renderRoleStance() {}
function applySpawnModelRecall() { state.calls.push("model-recall"); }
function syncNewWorktree() { state.calls.push("worktree-sync"); }
function syncSpawnMode() { state.calls.push("spawn-mode"); }
function refreshSpawnPolicy() { state.calls.push("policy"); }
function refreshNewWorktree() { state.calls.push("worktree"); if (openingReadDepth > 0) state.urgent.push("worktree"); }
function refreshWorkflowChoices() { state.calls.push("workflows"); if (openingReadDepth > 0) state.urgent.push("workflows"); }
function refreshWorkspaces() { state.calls.push("workspaces"); if (openingReadDepth > 0) state.urgent.push("workspaces"); }
function refreshProjects() { state.calls.push("projects"); if (openingReadDepth > 0) state.urgent.push("projects"); }
function refreshResumeChoices() { state.calls.push("resume"); }
function refreshRoles(mesh) { state.calls.push("roles:" + mesh); if (openingReadDepth > 0) state.urgent.push("roles"); }
function refreshIssueChoices() { state.calls.push("issues"); }
function beadsMode() { return "new"; }
function refreshParentChoices() { state.calls.push("parents"); }
function promptPackFormOpened() { state.calls.push("packs-opened"); }
function syncOnboardPickers() { state.calls.push("pickers"); }
function go(hash) { state.calls.push("go:" + hash); }
function applySessionCwdChange() { state.calls.push("cwd-change"); }
function syncBeadsRow() {
  state.calls.push("beads-row");
  if (state.onBeadsRow) state.onBeadsRow();
}
function refreshIssueChoices() { state.calls.push("issues"); }
let pendingSeedIssue = "";
let workspacesCache = state.workspaces;
function sessionModalKey() {}
function Option(label, value) {
  return Object.assign(document.createElement("option"),
                       { textContent: label, value });
}
// The usage readout both openers drive (claunch-yx2bd) has its own harness
// (formusage_check.js); here it only has to exist.
function renderNewUsage() { state.calls.push("usage"); if (openingReadDepth > 0) state.urgent.push("usage"); }
` + slice("clampSpawnSize") + slice("spawnSizeRecall") + slice("spawnSizeApply")
  + slice("spawnSizeRemember")
  + slice("readParentMeshes")
  + "let openingReadDepth = 0;\n" + slice("openingReads")
  + slice("ensureOption") + slice("holdOpenerProfile") + slice("applySessionModalSeed")
  + slice("applySessionModalRecall") + slice("sessionMeshNow")
  + slice("renderSessionConnect") + slice("refreshSessionConnect")
  + slice("sessionConnectFields") + slice("setSessionModalTab")
  + slice("syncSessionModalTabStrip") + slice("syncSessionModalChrome")
  + slice("createSessionFormView") + slice("sessionFormConfig") + slice("sessionFormView") + slice("renderSessionForm")
  + slice("applySessionParentChange") + slice("openSessionModal")
  + slice("spendSpawnSameDirectory") + slice("worktreePathKey")
  + slice("openNewSession")
  + slice("refreshScoreGoalDefault")
  + slice("sessionModalClose") + slice("openSpawnModal") + `
const SPAWN_SIZE_KEY = \`claunch_spawnsize:\${BASE}\`;
const SPAWN_W_MIN = 420, SPAWN_H_MIN = 240;
const spawnWMax = () => 2000, spawnHMax = () => 1200;
Object.assign(exports, {
  open: openSessionModal, close: sessionModalClose, spawn: openSpawnModal,
  page: openNewSession,
  tab: setSessionModalTab, seed: applySessionModalSeed,
  recall: applySessionModalRecall, connect: refreshSessionConnect,
  connectFields: sessionConnectFields, meshNow: sessionMeshNow,
  heldIssue: () => pendingSeedIssue,
  view: sessionFormView,
  modal: () => sessionModal, picked: (v) => { sessionConnectPicked = v; },
  handles: () => sessionConnectHandles, wfPicked: () => newWfPicked,
  pending: () => pendingNewMesh, parked: () => pendingWorktreeMode,
  park: (v) => { pendingWorktreeMode = v; },
});`
)(
  ctx, $, { createElement: node, addEventListener() {}, removeEventListener() {} },
  { innerWidth: 1600, innerHeight: 1000 }, localStorage,
  { hash: "#/new" },
  async (url) => { calls.push("api:" + url); return apiAnswer(url); },
  state
);

let meshDoc = { members: [] };
function apiAnswer(url) {
  if (url.startsWith("/api/sessions/") && url.endsWith("/meta")) {
    return { ok: true, json: async () => ({ meshes: [{ mesh: "m1", handle: "lead" }] }) };
  }
  if (url.startsWith("/api/mesh/")) {
    return { ok: true, json: async () => meshDoc };
  }
  return { ok: false, json: async () => ({}) };
}

/* ---- the borrow: open, and the round trip ----------------------------- */
async function main() {
  const guestCalls = [];
  const openGuest = new Function("openSessionModal",
    `${slice("openThreadChildGuest")}; return openThreadChildGuest;`)(
      async (opts) => guestCalls.push(opts));
  await openGuest({id: "th-review", session: "owner"});
  check("thread child uses the owner and server hook", guestCalls[0], {
    tab: "spawn", parent: "owner",
    seed: { role: "", subroles: [], workflow: "", task: "리뷰 업무 실행" },
    onCreated: { thread_guest: "th-review" },
  });
  const guestPayload = new Function(
    `${slice("sessionFormConfig")}; ${slice("sessionFormPayload")}; return sessionFormPayload;`)();
  check("creation hook survives spawn payload filtering",
    guestPayload("spawn", {on_created: {thread_guest: "th-review"}}),
    {on_created: {thread_guest: "th-review"}});

  // The thread pane's kin buttons read app.js's sessions list through this
  // hook (claunch-y8fxa): a live parent and live children only.
  const kinOf = (cache) => new Function("sessionsCache",
    `${slice("threadGuestKin")}; return threadGuestKin;`)(cache);
  const kin = kinOf([
    {name: "p0", status: "running"},
    {name: "me", parent: "p0", status: "running"},
    {name: "c1", parent: "me", status: "running"},
    {name: "c2", parent: "me", status: "exited"},
    {name: "c3", parent: "me", status: "running", archived_at: "2026-11-17T00:00:00Z"},
    {name: "c4", parent: "me", status: "idle"},
    {name: "x9", parent: "p0", status: "running"},
  ]);
  check("thread kin: live parent and live children only", kin("me"),
        {parent: "p0", children: ["c1", "c4"]});
  check("thread kin: an unknown owner has none", kin("nobody"),
        {parent: null, children: []});
  check("thread kin: an exited parent is left out",
        kinOf([{name: "p0", status: "exited"}, {name: "me", parent: "p0"}])("me"),
        {parent: null, children: []});
  check("thread kin: an archived parent is left out",
        kinOf([{name: "p0", archived_at: "x"}, {name: "me", parent: "p0"}])("me"),
        {parent: null, children: []});
  // A paused or held session is a record whose process is down: Session.pause
  // and Session.hold set paused_at / held_at and the record's status is
  // "exited" (claunch-y8fxa.1).
  const paused = {status: "exited", paused_at: "2026-11-17T00:00:00Z"};
  const held = {status: "exited", held_at: "2026-11-17T00:00:00Z"};
  check("thread kin: paused and held children are left out",
        kinOf([{name: "me", status: "running"},
               {name: "c1", parent: "me", ...paused},
               {name: "c2", parent: "me", status: "running"},
               {name: "c3", parent: "me", ...held}])("me"),
        {parent: null, children: ["c2"]});
  check("thread kin: a paused parent is left out",
        kinOf([{name: "p0", ...paused}, {name: "me", parent: "p0"}])("me"),
        {parent: null, children: []});

  await ctx.page();
  check("New session remains on the page without a modal",
        [ctx.modal(), ids["modal-overlay"].classes.has("hidden"),
         ids["new-view"].kids.includes(form)], [null, true, true]);
  form.task.value = "read the board";
  form.name.value = "kid";
  ctx.tab("spawn");
  check("Spawn sub-tab keeps the page host",
        [ctx.modal(), ids["new-view"].kids.includes(form), ctx.view().mode],
        [null, true, "spawn"]);
  check("Spawn with no parent still says Spawn", form._submit.textContent, "Spawn child");
  check("Spawn exposes the parent picker", ids["new-parent-row"].classes.has("hidden"), false);
  parentNow = { name: "lead", cwd: "F:/repo" };
  form.parent.value = "lead";
  ctx.tab("new");
  check("New clears the active parent", form.parent.value, "");
  ctx.tab("spawn");
  check("Spawn restores its chosen parent", form.parent.value, "lead");
  check("sub-tabs preserve typed input", [form.task.value, form.name.value], ["read the board", "kid"]);
  check("the page's New session counts as an opening of the packs",
        calls.filter((c) => c === "packs-opened").length, 1);
  await ctx.spawn("lead");
  check("...and so does the Spawn child box (Settings' every-opening packs)",
        calls.filter((c) => c === "packs-opened").length, 2);
  // The dashboard poll leaves these rows alone while the form is off screen
  // (claunch-p3i0n.1), so both openings read them on the way in.
  check("the page and the box both read the Resume, Parent and Project rows",
        ["resume", "parents", "projects"].map((c) => calls.filter((x) => x === c).length >= 2),
        [true, true, true]);
  check("rail Spawn borrows the same form", ids["modal-body"].kids.map(k => k.id), ["new-session"]);
  check("Spawn opens with the larger child form dimensions",
        [modalBox.style.width, modalBox.style.height], ["1320px", "940px"]);
  check("Spawn enables its viewport height rule",
        ids["modal-overlay"].classes.has("child-spawn-open"), true);
  check("Spawn dialog has no New session tab",
        [ids["new-tabs"].classes.has("hidden"), ids["new-tab-new"].classes.has("hidden")], [true, true]);
  ctx.tab("new");
  check("a restricted dialog cannot switch to New", ctx.view().mode, "spawn");
  check("the dialog title and submit describe Spawn",
        [ids["modal-title"].textContent, form._submit.textContent], ["Spawn a child of lead", "Spawn child"]);
  check("submit and cancel share one row",
        ids["new-session-actions"].kids[0] === form._submit &&
        ids["new-session-actions"].kids[1] === ctx.modal().cancelBtn, true);
  check("Cancel never submits", ctx.modal().cancelBtn.type, "button");
  // The box was dragged; closing writes that size down and strips the inline
  // pair, which is the only reason close runs before the class is dropped.
  modalBox._w = 820; modalBox._h = 640;
  modalBox.style.width = "820px";
  ctx.close();
  check("closing gives the form back to the page",
        ids["new-view"].kids.map((k) => k.id), ["new-session"]);
  check("...leaving the modal body empty for the next dialog",
        ids["modal-body"].kids.length, 0);
  check("...and the page heading comes back with it",
        ids["new-page-head"].classes.has("hidden"), false);
  check("...and the overlay is down, without the widening class",
        [ids["modal-overlay"].classes.has("hidden"),
         ids["modal-overlay"].classes.has("spawn-open")], [true, false]);
  check("...and the dragged size is remembered under the spawn box's key",
        JSON.parse(stored["claunch_spawnsize:b:child"] || "null"),
        { w: 820, h: 640 });
  check("...with the inline pair stripped, so a confirm dialog is prose-wide",
        [modalBox.style.width, modalBox.style.height], ["", ""]);
  check("...and the child height rule is removed",
        ids["modal-overlay"].classes.has("child-spawn-open"), false);
  check("closing twice is not a second close",
        ctx.modal(), null);
  check("closing removes Cancel from the page action row",
        ids["new-session-actions"].kids.length, 1);
  check("Cancel keeps the creation page open", calls.includes("go:#/"), false);

  /* ---- a launch, and what the close puts back after one ------------------
     The restore exists to undo editing inside a box that was cancelled. A
     session that was actually created is not a cancelled edit, so the rows
     the submit cleared have to still be clear when the form reaches the page
     — and the rows it left alone have to come back, which is what keeps a
     second worker on the same team one press away. */
  const spentRows = {
    task: Object.assign(node("textarea"), { name: "task" }),
    issue_text: Object.assign(node("textarea"), { name: "issue_text" }),
    role: Object.assign(node("select"), { name: "role" }),
  };
  const pageTask = form.task, pageIssueText = form.issue_text;
  form.task = spentRows.task;
  form.issue_text = spentRows.issue_text;
  form.querySelectorAll = () => Object.values(spentRows);
  spentRows.task.value = "the previous child's job";
  spentRows.issue_text.value = "the previous child's issue body";
  spentRows.role.value = "worker";
  await ctx.spawn("lead");
  // What the submit handler does on a 200, in its own order.
  spentRows.role.value = "reviewer";     // an edit made inside the box
  spentRows.task.value = "";
  spentRows.issue_text.value = "";
  ctx.modal().spent = new Set(SPENT);
  ctx.close();
  check("a launch that went through does not get its task handed back",
        spentRows.task.value, "");
  check("...nor its issue body, which would file the next child on that goal",
        spentRows.issue_text.value, "");
  check("...while a row the launch did not spend is put back as the box found it",
        spentRows.role.value, "worker");
  form.querySelectorAll = () => [];
  form.task = pageTask;
  form.issue_text = pageIssueText;

  /* ---- the Board issue rows after a close (claunch-r6m9v) ---------------
     The close puts the beads radios back by assignment, which fires no
     change event. The rows under them (the Issue filter and picker) follow
     the checked radio only through syncBeadsRow, so the close has to run it
     AFTER the radios are back -- otherwise an "An existing issue" picked
     inside the box leaves its picker on screen under a checked "New issue". */
  const beadsNew = Object.assign(node("input"),
    { name: "beads", type: "radio", value: "new", checked: true });
  const beadsExisting = Object.assign(node("input"),
    { name: "beads", type: "radio", value: "existing", checked: false });
  form.querySelectorAll = () => [beadsNew, beadsExisting];
  await ctx.spawn("lead");
  beadsNew.checked = false; beadsExisting.checked = true;  // picked in the box
  const beadsSeen = [];
  state.onBeadsRow = () => beadsSeen.push(beadsNew.checked && !beadsExisting.checked);
  ctx.close();
  check("closing re-syncs the Board issue rows once the radios are put back",
        [beadsNew.checked, beadsSeen.length > 0, beadsSeen[beadsSeen.length - 1]],
        [true, true, true]);
  state.onBeadsRow = null;
  form.querySelectorAll = () => [];

  /* ---- the seed --------------------------------------------------------- */
  form.task.value = ""; form.name.value = "";
  parentNow = { name: "lead", cwd: "F:/repo" };
  await ctx.spawn("lead", { seed: { quick: true, role: "worker",
                                    workflow: "improv-worker", worktree: true,
                                    task: "take the next issue" } });
  check("the quick job's pickers and task land on the shared form",
        [form.role.value, form.workflow.value, form.task.value,
         form.worktree_mode.value],
        ["worker", "improv-worker", "take the next issue", "new"]);
  check("...and a seeded workflow counts as picked, so no auto-pick overrides it",
        ctx.wfPicked(), true);
  check("...and the seed is applied again after the option sets land",
        calls.filter((c) => c === "pickers").length >= 2, true);
  ctx.close();

  /* ---- a seed for a value the list does not hold ------------------------ */
  form.role = picker([["(no role)", ""]]);
  ctx.seed(form, { role: "reviewer" });
  check("a seeded answer the fill did not offer is added rather than dropped",
        [form.role.value, form.role.options.map((o) => o.value)],
        ["reviewer", ["", "reviewer"]]);

  /* ---- a seed that already knows the directory and the issue ----------- */
  ctx.seed(form, { workspace: "launcher", issue: "claunch-lxuy" });
  check("a seeded workspace NAME lands as the path the picker speaks",
        form.cwd.value, "F:/works/claude-launcher");
  check("...and the rows that follow the directory are re-asked",
        calls.includes("cwd-change"), true);
  check("a seeded issue opens the board row on the answer that picks one",
        form.beads.value, "existing");
  check("...and the id is HELD, since the picker is filled from a fetch",
        [ctx.heldIssue(), calls.includes("issues")], ["claunch-lxuy", true]);
  check("the held id is applied where every other fill applies its preset",
        /if \(pendingSeedIssue\) \{/.test(src) &&
        /pendingSeedIssue = "";/.test(src), true);
  check("...and an id the board does not offer is still offered, labelled",
        /not among this board's open candidates/.test(src), true);

  /* ---- what the modal remembers ---------------------------------------- */
  form.role = picker([["(no role)", ""], ["worker", "worker"]]);
  form.profile.value = "";
  ctx.recall(form);
  check("nothing remembered, nothing applied", [form.role.value, form.profile.value],
        ["", ""]);
  // A remembered pair is applied to rows that are open and empty...
  state.recall = { role: "worker", profile: "home:claude" };
  ctx.recall(form);
  check("a remembered role and profile are applied to open, empty rows",
        [form.role.value, form.profile.value], ["worker", "home"]);
  // ...and never onto a row the policy shut, nor over an answer given.
  form.role = picker([["(no role)", ""], ["worker", "worker"]]);
  form.role.disabled = true;
  form.profile.value = "work";
  ctx.recall(form);
  check("a greyed row and a filled one are both left alone",
        [form.role.value, form.profile.value], ["", "work"]);
  // The worktree row keeps the same rule, and is parked rather than
  // written: only the sync knows whether the row may carry an answer.
  form.worktree_mode = { value: "" };
  state.recall = { worktree_mode: "new" };
  calls.length = 0;
  ctx.recall(form);
  check("a remembered worktree mode is parked and handed to the sync",
        [form.worktree_mode.value, ctx.parked(),
         calls.includes("worktree-sync")], ["", "new", true]);
  form.worktree_mode = { value: "existing" };
  calls.length = 0;
  ctx.recall(form);
  check("a row already off its default keeps the answer it holds",
        [form.worktree_mode.value, ctx.parked(),
         calls.includes("worktree-sync")], ["existing", "", false]);
  // The New tab's draft (claunch-9em4k) is the newer answer: it records an
  // empty Role and "no worktree" too, so the launch record must not fill
  // those rows over it. The spawn tab keeps answering from the record.
  const viewBefore = form._sessionView;
  form._sessionView = { mode: "new", modes: ["new", "spawn"], parent: "", source: null };
  form.role = picker([["(no role)", ""], ["worker", "worker"]]);
  form.worktree_mode = { value: "" };
  state.recall = { role: "worker", worktree_mode: "new" };
  state.draft = { role: "", worktree_mode: "" };
  ctx.recall(form);
  check("a kept New-tab draft outranks the launch record",
        [form.role.value, ctx.parked()], ["", ""]);
  // A #/new reload: the restore parks the draft's mode before the worktree
  // list exists, then openNewSession runs this recall. The parked answer
  // must survive it, and the draft's own mode is parked when nothing is.
  form.worktree_mode = { value: "" };
  state.draft = { worktree_mode: "new" };
  ctx.park("new");
  calls.length = 0;
  ctx.recall(form);
  check("a mode the reload's restore parked survives the opening's recall",
        [ctx.parked(), calls.includes("worktree-sync")], ["new", true]);
  ctx.park("");
  ctx.recall(form);
  check("...and the draft's mode is parked when nothing was",
        ctx.parked(), "new");
  form.worktree_mode = { value: "new" };
  ctx.park("");
  ctx.recall(form);
  check("...but not when the row already holds it", ctx.parked(), "");
  ctx.park("");
  form.worktree_mode = { value: "" };
  state.draft = { role: "", worktree_mode: "" };
  form._sessionView = { mode: "spawn", modes: ["spawn"], parent: "lead", source: null };
  ctx.recall(form);
  check("...and the spawn tab still answers from the launch record",
        form.role.value, "worker");
  state.draft = null;
  form._sessionView = viewBefore;
  form.worktree_mode = { value: "" };
  check("a closed box writes the draft again from what it put back",
        /saveNewFormDraft\(\);\s*\}$/.test(slice("sessionModalClose")), true);

  /* ---- the rows only a child has: mesh, connect, the run refusal -------- */
  form.mesh.value = "";
  meshDoc = { members: [
    { handle: "lead", live: true }, { handle: "worker_a", live: true },
    { handle: "gone", live: false },
  ] };
  await ctx.connect(true);
  check("the peers on offer are the parent's mesh, minus the parent itself",
        ctx.handles(), ["worker_a"]);
  check("...and the row is drawn with a box per peer",
        ids["new-connect-row"].kids.map((k) => k.tag),
        ["span", "label"]);
  check("...and it is not hidden once there is somebody to offer",
        ids["new-connect-row"].classes.has("hidden"), false);

  const body = {};
  ctx.picked(["worker_a"]);
  ctx.connectFields(form, body);
  check("a ticked peer travels as the connect list", body.connect, ["worker_a"]);

  const refused = {};
  form.mesh.value = "-";
  ctx.connectFields(form, refused);
  check("a child that refuses the mesh sends no wiring", refused.connect,
        undefined);
  check("...and the effective mesh is nothing, not the parent's",
        ctx.meshNow({ meshes: ["m1"] }), "");
  form.mesh.value = "";
  check("no pick inherits the parent's single mesh",
        ctx.meshNow({ meshes: ["m1"] }), "m1");
  check("...and a parent in several has no inheritance to name",
        ctx.meshNow({ meshes: ["m1", "m2"] }), "");
  form.mesh.value = "m9";
  check("an explicit pick outranks the inheritance",
        ctx.meshNow({ meshes: ["m1"] }), "m9");

  const hidden = {};
  form.mesh.value = "";
  ids["new-connect-row"].classes.add("hidden");
  ctx.picked(["worker_a"]);
  ctx.connectFields(form, hidden);
  check("a tick standing on a folded row is not an answer", hidden.connect,
        undefined);

  // claunch-az31y.2.1: the reads each opener starts are its opening reads
  // (openingReads), so each goes out at once on its own, outside the batch.
  if (ctx.modal()) ctx.close();
  state.urgent.length = 0;
  await ctx.open({ tab: "new" });
  check("the box's option reads are opening reads",
        ["worktree", "workspaces", "projects", "workflows", "roles", "usage"]
          .every((n) => state.urgent.includes(n)) || state.urgent, true);
  ctx.close();
  state.urgent.length = 0;
  await ctx.page();
  check("the page's option reads are opening reads",
        ["workspaces", "projects", "workflows", "usage"].every((n) => state.urgent.includes(n))
          || state.urgent, true);

  console.log("sessionmodal_check: " + (failures ? `${failures} failing` : "ok"));
  process.exitCode = failures ? 1 : 0;
}

main().catch((e) => { console.error(e); process.exitCode = 1; });
