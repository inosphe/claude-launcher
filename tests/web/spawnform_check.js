/* The create form as `claunch spawn`, run against the real functions from
   app.js.

   Naming a parent turns Create into a spawn, and the two differ in what may
   be asked. What a child inherits is the spawn policy's call, field by field
   (the `spawn.allow_*` unlocks in ~/.claude-launcher/.claunch.yaml), and the daemon publishes
   it per parent — so this form asks, greys what the policy keeps shut, and
   hands back what it opened. Both halves are mistakes waiting to happen: a
   form that offers what it cannot send teaches the policy wrong, and one
   that withholds what the policy opened lies to the person who unlocked it.
   Driven here: the gating against a report, the payload reading through the
   disables (the directory travelling as a workspace NAME), the soft child
   cap being offered as a crossing rather than a dead end, and the fork —
   only on offer where there is a conversation to copy. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* The constant the disabling reads from — sliced too, so the harness cannot
   drift from the list app.js actually uses. */
function sliceConst(name) {
  const start = src.indexOf(`const ${name} =`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const end = src.indexOf(";", src.indexOf("]", start));
  return src.slice(start, end + 1);
}

/* The module-level state the gating keeps between calls: which parent the
   report is about, which one the rows were seeded for. Sliced rather than
   redeclared, for the same reason as the constant. */
function sliceLet(name) {
  const start = src.indexOf(`let ${name} =`);
  if (start < 0) throw new Error(`cannot locate let ${name} in app.js`);
  return src.slice(start, src.indexOf(";", start) + 1);
}

/* ---- stub DOM: the form's controls, and the rows that hide ---- */
function control(value = "") {
  return { value, checked: false, disabled: false, options: [] };
}
function option(label, value, available) {
  return { label, value, textContent: label, disabled: false, available };
}
/* A <select> the gating can rebuild, insert into and remove from. */
function picker(pairs = []) {
  const sel = {
    value: "", disabled: false,
    options: pairs.map(([l, v, a]) => option(l, v, a)),
    appendChild(o) { sel.options.push(o); return o; },
    insertBefore(o, ref) {
      const at = ref ? sel.options.indexOf(ref) : -1;
      sel.options.splice(at < 0 ? sel.options.length : at, 0, o);
      return o;
    },
    remove(i) { sel.options.splice(i, 1); },
    get innerHTML() { return ""; },
    set innerHTML(v) { if (v === "") sel.options.length = 0; },
  };
  return sel;
}
const box_ = {};
function box(id) {
  return {
    id, textContent: "", title: "", classes: new Set(),
    classList: {
      add: (c) => box_[id].classes.add(c),
      remove: (c) => box_[id].classes.delete(c),
      contains: (c) => box_[id].classes.has(c),
      toggle: (c, on) => (on ? box_[id].classes.add(c) : box_[id].classes.delete(c)),
    },
  };
}
for (const id of ["parent-hint", "new-fork-row", "new-over-row", "new-over-text",
                  "new-model-row", "new-effort-row",
                  "new-claude-runtime", "new-claude-runtime-hint",
                  "new-claude-compact-hint",
                  "new-codex-runtime", "new-codex-runtime-hint",
                  "new-pi-runtime", "new-pi-runtime-hint"]) {
  box_[id] = box(id);
}
box_["new-over-row"].classes.add("hidden");
box_["new-claude-runtime"].classes.add("hidden");
box_["new-codex-runtime"].classes.add("hidden");
box_["new-pi-runtime"].classes.add("hidden");
/* The Pi panel's rows are generated, not markup: the list they are built
   into has to take them and let the rebuild empty it. */
const piList = { kids: [], appendChild(k) { piList.kids.push(k); return k; },
                 set innerHTML(v) { if (v === "") piList.kids.length = 0; } };
box_["new-pi-tools"] = piList;
/* What createElement hands back doubles as an <option> (the harness picker
   rebuilds through it) and as the Pi panel's checkbox, label and text. */
function elem(tag) {
  return Object.assign(option("", ""), {
    tag, kids: [], checked: false, type: "", name: "", className: "",
    appendChild(k) { this.kids.push(k); return k; },
    append(...ks) { ks.forEach((k) => this.appendChild(k)); },
  });
}

const form = {
  parent: picker(), name: control(""),
  profile: picker([["work", "work"], ["home", "home"]]),
  harness: picker([["claude", "claude"]]),
  model: picker(), effort: picker(),
  borrow: picker([["(this profile's own token)", ""], ["work", "work"],
                  ["home", "home"]]),
  null_token: control(""),
  cwd: picker([["(daemon cwd)", ""], ["repo — F:/repo", "F:/repo"]]),
  /* Labelled the way projectSelectOptions builds them, and with no empty
     entry of its own: on this form "" is the inherit answer the spawn arm
     puts there, so a stub that started with one would hide the bug where
     that arm fails to. */
  project: picker([["default", "default"], ["repo — F:/repo", "repo"]]),
  args: control(""), resume: control(""), fork: control(""),
  skip_permissions: control(""),
  auto_compact: control(""), auto_compact_window: control(""),
  codex_yolo: control(""), codex_sandbox: control(""),
  fork_parent: control(""),
  role: picker([["(no role)", ""], ["worker", "worker"]]),
  over_limit: control(""),
};
form.profile.value = "work";
form.harness.value = "claude";
form.project.value = "default";

let forkSyncs = 0;
let stances = 0;
let wfRefreshes = 0;
let wtRefreshes = 0;
const fetched = [];
/* The daemon's answer per parent, scripted per test. A parent with no entry
   answers null — a fetch that failed, which must open nothing. */
const reports = {};
const ctx = {};
const PROFILE_DETAILS = {
  work: { name: "work", harness: "claude", harness_available: true,
          borrow_allowed: true, borrow_mode: "provider-token",
          model_ids: { sonnet: "work-sonnet", opus: "work-opus" } },
  home: { name: "home", harness: "claude", harness_available: true,
          borrow_allowed: true, borrow_mode: "provider-token" },
};
const PROFILE_OPTIONS = [
  { value: "work:claude", profile: "work", harness: "claude", default: true },
  { value: "home:claude", profile: "home", harness: "claude", default: true },
  { value: "home:codex", profile: "home", harness: "codex", default: false },
  { value: "home:pi", profile: "home", harness: "pi", default: false },
];
const HARNESS_DETAILS = {
  claude: { name: "claude", builtin: true,
            models: ["haiku", "sonnet", "opus", "fable"],
            efforts: ["low", "medium", "high", "xhigh", "max"] },
  codex: { name: "codex", models: ["luna", "terra", "sol"] },
  pi: { name: "pi", tools: ["full_read"] },
};
const stored = {};
new Function(
  "exports", "$", "document", "Option", "sessionsCache", "syncForkAvailability",
  "renderRoleStance", "refreshWorkflowChoices", "refreshNewWorktree",
  "spawnReport", "workspacesCache",
  "profileDetails", "profileOptions", "harnessDetails",
  "syncRuntimeFold", "renderRuntimeSummary", "renderProfileHint",
  "syncNewBorrowOptions", "syncNewWorktree", "currentProject", "localStorage",
  [`let newProfileOptions = profileOptions, newHarnessFor = null;`,
   `function syncCflowForkInputs() {}`,
   `const BASE = "t";`,
   src.match(/const SPAWN_MODEL_KEY = [^\n]*;/)[0],
   slice("spawnModelRecallKey"), slice("readSpawnModelRecall"),
   slice("saveSpawnModelRecall"), slice("applySpawnModelRecall"),
   sliceConst("SPAWN_INHERITS"), sliceLet("newSpawnReport"),
   sliceLet("newSpawnReportFor"),
   // The picker's signature guard against the two-second poll, which lives
   // at module scope because it has to outlive the call that wrote it. What
   // it holds off is pollselect_check's; here it only has to exist, so that
   // slicing the function does not slice it away from its own state.
   sliceLet("parentsRendered"),
   slice("baseProfileName"), slice("spawnProfileSelector"),
   slice("modelChoiceLabel"), slice("modelIdsInPlay"), slice("borrowInPlay"),
   slice("relabelModelOptions"),
   slice("spawnProfileOverride"), slice("refillSpawnHarnesses"),
   slice("newProfileUi"), slice("newProfileSelector"),
   slice("newProfileOverride"), slice("newProfileDetail"),
   slice("newProfileHarnessName"), slice("refillNewHarnessOptions"),
   slice("syncNewModelOptions"),
   slice("argvHasGroup"), slice("codexModeGroups"),
   slice("withoutArgGroups"), slice("codexRuntimeState"),
   slice("codexRuntimeArgs"), slice("codexRuntimeText"),
   slice("seedNewCodexRuntime"), slice("renderNewCodexRuntime"),
   slice("renderNewClaudeRuntime"),
   src.match(/const AUTO_COMPACT_OFF_ENV = [^\n]*;/)[0],
   src.match(/const COMPACT_OFF_ENV = [^\n]*;/)[0],
   src.match(/const COMPACT_WINDOW_ENV = [^\n]*;/)[0],
   slice("envAutoCompactOff"), slice("envCompactWindow"),
   slice("newCompactWindow"), slice("renderNewClaudeCompact"),
   slice("newClaudeCompactOverride"),
   slice("ensureNewPiTools"), slice("piToolsDefault"),
   slice("newPiToolsChecked"), slice("piToolsText"),
   slice("seedNewPiTools"), slice("newPiToolsOverride"),
   slice("renderNewPiRuntime"),
   slice("fillSpawnSelect"), slice("profileBorrowCapability"),
   slice("spawnUnlocked"), slice("refreshSpawnPolicy"),
   slice("spawnWorkspaceName"), slice("refreshParentChoices"),
   slice("spawnParent"), slice("syncSpawnMode"),
   slice("syncSpawnProfileRow"), slice("pickProjectWhenEmpty"),
   slice("syncSpawnProjectRow"), slice("syncSpawnCwdRow"),
   slice("syncSpawnOverRow"),
   // The permission row's open gate, shared with the submit's confirm step
   // (skipconfirm_check pins the other half of that pair).
   slice("newClaudePermissionOpen"),
   slice("spawnChildFields")].join("\n") + `
exports.refresh = refreshParentChoices;
exports.sync = syncSpawnMode;
exports.parentOf = spawnParent;
exports.borrow = () => borrowInPlay($("new-session").borrow, spawnParent());
exports.policy = refreshSpawnPolicy;
exports.fields = spawnChildFields;
exports.setSessions = (s) => { sessionsCache = s; };
exports.setProject = (p) => { currentProject = p; };
exports.saveModel = saveSpawnModelRecall;
exports.modelRecall = applySpawnModelRecall;
`)(ctx,
   (id) => (id === "new-session" ? form : box_[id] || null),
   // The pickers are reached the way the page reaches them, by selector.
   { querySelector: (sel) => (sel.includes("name=parent") ? form.parent : null),
     createElement: elem },
   function Option(label, value) { return option(label, value); },
   [],
   () => { forkSyncs++; },
   () => { stances++; },
   () => { wfRefreshes++; },
   () => { wtRefreshes++; },
   async (name) => { fetched.push(name); return reports[name] || null; },
   [{ name: "repo", path: "F:/repo", exists: true }],
   PROFILE_DETAILS, PROFILE_OPTIONS, HARNESS_DETAILS,
   // The "How it runs" fold opens itself when the policy hands a row back.
   // That rule reads the fold element, which this stub page does not have,
   // and it is newform_check's to hold — here it only has to exist. The
   // summary line the fold carries, and the credential hint under the
   // promoted Profile row, are the same story.
   () => {}, () => {}, () => {}, () => {},
   // syncSpawnMode ends by re-greying the worktree picker, whose rows and
   // radios this stub form does not carry — same story again: it has to
   // exist, and its gating is held where the picker is actually driven.
   () => {},
   // Where the rail is looking. Only the project row's own-session arm reads
   // it, to put the row back on something after the inherit entry goes.
   "",
   // The Model row's per-parent-profile recall is the one reader.
   { getItem: (k) => (k in stored ? stored[k] : null),
     setItem: (k, v) => { stored[k] = String(v); } });

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

/* Local dead and archived members cannot receive a new child's messages.
   A local member whose session is not in sessionsCache at all -- the
   background poll only carries active sessions by default, so an exited
   session that predates the page's first fetch never lands one -- must read
   the same way as dead, not as an unknown assumed alive. Remote lifecycle
   data belongs to the remote daemon, so those rows remain candidates
   without a local session record. */
const connectCandidate = new Function(
  "sessionsCache",
  `${slice("sessionCategory")}; ${slice("connectCandidate")}; return connectCandidate;`
)([
  { name: "live", status: "idle" },
  { name: "killed", status: "exited" },
  { name: "archived", status: "exited", archived_at: "2026-08-31" },
]);
check("connect candidates exclude dead, missing and archived local members", [
  connectCandidate({ handle: "live", session: "live", local: true }),
  connectCandidate({ handle: "killed", session: "killed", local: true }),
  connectCandidate({ handle: "archived", session: "archived", local: true }),
  connectCandidate({ handle: "missing", session: "missing", local: true }),
  connectCandidate({ handle: "remote", session: "remote", local: false }),
], [true, false, false, false, true]);
const INHERITED = ["profile", "harness", "model", "borrow", "null_token", "cwd", "args",
                   "resume", "fork", "skip_permissions",
                   "codex_yolo", "codex_sandbox"];
const greyed = () => INHERITED.map((k) => form[k].disabled);
/* Re-reading a parent's report the way a changed policy would: the fetch is
   cached per parent, so this moves off it and back. */
function reread(name) {
  form.parent.value = "";
  ctx.sync();
  ctx.policy();
  form.parent.value = name;
  ctx.sync();
  return ctx.policy();
}

const SESSIONS = [
  { name: "lead", status: "idle", harness: "claude", model: "opus", effort: "xhigh",
    conversation_id: "c-1",
    cwd: "F:/repo" },
  { name: "quiet", status: "busy", harness: "claude" },      // nothing pinned
  { name: "pi", status: "idle", harness: "codex", conversation_id: "c-2" },
  { name: "gone", status: "exited", harness: "claude", conversation_id: "c-3" },
  // A Pi parent that chose its tools out loud: `tools` is on the record only
  // when the session set it, and here it says "none".
  { name: "pilot", status: "idle", harness: "pi", profile: "home:pi", tools: [] },
];

async function main() {
  ctx.setSessions(SESSIONS);

  /* The picker offers the sessions that could actually take a child — an
     exited one is refused by the daemon, so it is not on the list. */
  ctx.refresh();
  check("only live sessions are offered as parents",
        form.parent.options.map((o) => o.value), ["", "lead", "quiet", "pi", "pilot"]);
  check("the first entry is a session of its own",
        form.parent.options[0].label, "(none — a session of its own)");

  /* With no parent the form is the create form: nothing greyed by this, and
     the row that offers the parent's conversation is not there at all. */
  check("no parent, nothing inherited",
        ["cwd", "args"].map((k) => form[k].disabled),
        [false, false]);
  check("the fork row is hidden until there is a parent",
        box_["new-fork-row"].classes.has("hidden"), true);
  check("the create form's own rows are re-derived by their owner",
        forkSyncs > 0, true);
  check("the directory's blank entry is the daemon's own",
        form.cwd.options[0].textContent, "(daemon cwd)");

  /* Naming a parent greys everything a child inherits — while nothing is
     known about what that parent's policy allows. A report that never
     arrives (an older daemon, a fetch that failed) leaves it exactly here,
     which is the reading that cannot invent a permission. */
  form.parent.value = "lead";
  ctx.sync();
  check("the model picker starts from the parent's saved selection",
        form.model.value, "opus");
  /* Effort is offered for claude as it is for codex, and the row starts on
     the parent's effort: the spawn body sends effort only when it differs
     from the parent's, so a row reset to "(harness default)" would clear
     the inherited effort of every child nobody touched. */
  check("the effort row lists the harness's declared levels",
        form.effort.options.map((o) => o.value),
        ["", "low", "medium", "high", "xhigh", "max"]);
  check("the effort row is shown for a harness that declares efforts",
        box_["new-effort-row"].classes.has("hidden"), false);
  check("the effort picker starts from the parent's effort",
        form.effort.value, "xhigh");
  SESSIONS[0].model = "sonnet";
  ctx.setSessions(SESSIONS);
  ctx.refresh();
  ctx.sync();
  check("a poll refreshes a changed model on the same parent",
        form.model.value, "sonnet");
  SESSIONS[0].model = "opus";
  ctx.setSessions(SESSIONS);
  ctx.refresh();
  ctx.sync();
  check("with no report every inherited row stays the parent's",
        greyed(), [true, true, true, true, true, true, true, true, true, true, true, true]);
  check("the rows that make it a different worker still travel",
        form.role.disabled, false);
  check("the hint names the parent",
        [box_["parent-hint"].classes.has("hidden"),
         box_["parent-hint"].textContent.startsWith("a child of lead:")],
        [false, true]);
  check("...and says which rows an unlock would open",
        box_["parent-hint"].textContent.includes(
          "profile, harness, model, effort, borrow, null_token, cwd, args, skip_permissions " +
          "stay its parent's"),
        true);
  check("the blank directory entry now means the parent's, and names it",
        form.cwd.options[0].textContent, "(inherit the parent's directory: F:/repo)");
  check("the Claude child shows its own inherited runtime panel",
        [box_["new-claude-runtime"].classList.contains("hidden"),
         form.skip_permissions.disabled], [false, true]);
  /* Auto-compact is ungated (it grants the child nothing): the rows open
     even with no report, start on the parent's env (copied by spawn.py),
     and travel as `auto_compact` only once they differ from it. */
  check("the auto-compact rows start on the parent's answer, open",
        [form.auto_compact.checked, form.auto_compact_window.value,
         form.auto_compact.disabled, form.auto_compact_window.disabled],
        [true, "", false, false]);
  check("...the hint says so",
        box_["new-claude-compact-hint"].textContent.includes(
          "inherited from lead"), true);
  check("...and an untouched pair is not sent",
        ctx.fields(form, {}).auto_compact, undefined);
  form.auto_compact_window.value = "150000";
  check("a typed threshold travels as the child's own",
        ctx.fields(form, {}).auto_compact, { enabled: true, window: 150000 });
  form.auto_compact.checked = false;
  ctx.sync();
  check("switching it off sends the switch, without a threshold",
        [ctx.fields(form, {}).auto_compact, form.auto_compact_window.disabled],
        [{ enabled: false, window: null }, true]);
  form.auto_compact.checked = true;
  form.auto_compact_window.value = "";
  ctx.sync();
  check("back to the parent's answer, nothing is sent",
        ctx.fields(form, {}).auto_compact, undefined);

  /* The policy arrives. Every row it opens is handed back — this is the case
     the form used to get wrong: `allow_profile: true` in ~/.claude-launcher/.claunch.yaml, the
     CLI wizard offering the row, and the browser greying it anyway. */
  reports.lead = {
    may_choose: ["args", "model", "effort", "borrow", "null_token", "profile", "worktree"],
    spawnable_harnesses: [],
    workspaces: [{ name: "repo", path: "F:/repo", exists: true }],
    soft_blocked_by: [],
  };
  await ctx.policy();
  check("the report was fetched for the parent named", fetched, ["lead"]);
  check("what the policy opened is handed back, what it shuts stays grey",
        greyed(), [false, false, false, false, false, false, false, true, true,
                   true, false, false]);
  /* Effort rides the args unlock on the daemon and is reported under its
     own name. The row used to stay grey whatever the report said, so a
     claude child could not be given an effort from this form at all. */
  check("the effort the policy opened is handed back",
        [form.effort.disabled, form.effort.value], [false, "xhigh"]);
  form.effort.value = "low";
  ctx.sync();
  check("a picked effort survives the re-sync and travels as the child's own",
        [form.effort.value, ctx.fields(form, {}).effort], ["low", "low"]);
  form.effort.value = "xhigh";
  check("the parent's effort left as it is is not sent",
        ctx.fields(form, {}).effort, undefined);
  check("a child's workflows are re-read for where the child will stand",
        wfRefreshes > 0, true);
  /* The worktree picker is read from that same directory, so the report's
     arrival has to re-ask it too. Without this the list fetched while the
     report was in flight stands for the rest of the modal's life, and the
     row it was read from is exactly what the report settles. */
  check("...and so is the worktree list",
        wtRefreshes > 0, true);
  check("the profile row gains an inherit entry, and starts on it",
        [form.profile.options[0].label, form.profile.value],
        ["(inherit the parent's profile)", ""]);
  check("Harness gains its own inherit entry under the same profile unlock",
        [form.harness.options[0].textContent, form.harness.value],
        ["(inherit the parent's harness: claude)", ""]);
  /* The profile entry names the profile it inherits, and a parent whose
     record carries none keeps the bare words. A changed answer relabels the
     entry in place rather than re-selecting it. */
  SESSIONS[0].profile = "work";
  ctx.sync();
  check("the profile inherit entry names the parent's profile",
        [form.profile.options[0].textContent, form.profile.value],
        ["(inherit the parent's profile: work)", ""]);
  delete SESSIONS[0].profile;
  ctx.sync();
  check("...and a parent with no recorded profile keeps the bare entry",
        form.profile.options[0].textContent, "(inherit the parent's profile)");

  /* Asking twice for the same parent does not ask the daemon twice. */
  await ctx.policy();
  check("the report is fetched once per parent", fetched, ["lead"]);

  /* The payload: only what the policy left open AND the operator filled in. */
  /* What each model choice reaches, beside it. The form never works this out:
     the id behind an alias is written by config it does not read, so the
     daemon resolves it per profile and the row carries the daemon's answer. */
  form.profile.value = "work";
  ctx.sync();
  check("the model row names the id each alias reaches",
        form.model.options.map((o) => `${o.value}=${o.textContent}`),
        ["=(harness default)", "haiku=haiku", "sonnet=sonnet (work-sonnet)",
         "opus=opus (work-opus)", "fable=fable"]);
  /* A borrow by ANOTHER profile moves the backend those ids describe: the row
     keeps the alias and stops naming an id that is no longer its own. */
  form.borrow.value = "home";
  ctx.sync();
  check("a borrow by another profile drops the ids",
        form.model.options.map((o) => o.textContent),
        ["(harness default)", "haiku", "sonnet", "opus", "fable"]);
  form.borrow.value = "work";
  ctx.sync();
  check("...and the profile's own token keeps them",
        form.model.options.map((o) => o.textContent)[2], "sonnet (work-sonnet)");

  /* A borrow the parent holds is in play only while the child could inherit
     it. spawn.check drops an inherited borrow as soon as the profile override
     changes the harness, so a row greyed by what the child RUNS leaves the
     selected profile's own auth — reading the parent's lender there put the
     parent's borrowed pool in the usage block of a codex child
     (claunch-w1cqt). A row the POLICY shuts is the other fact: the borrow is
     still inherited, and the empty row means so. */
  SESSIONS[0].borrow = "work";
  form.borrow.value = "";
  form.profile.value = "";
  form.harness.value = "";
  ctx.sync();
  check("a child on its parent's profile keeps the parent's borrow",
        [form.borrow.disabled, ctx.borrow()], [false, "work"]);
  PROFILE_DETAILS.home.borrow_allowed = false;
  PROFILE_DETAILS.home.borrow_mode = "none";
  form.profile.value = "home";
  form.harness.value = "codex";
  ctx.sync();
  check("a child whose profile changes the harness inherits none of it",
        [form.borrow.disabled, ctx.borrow()], [true, ""]);
  PROFILE_DETAILS.home.borrow_allowed = true;
  PROFILE_DETAILS.home.borrow_mode = "provider-token";
  reports.lead.may_choose = reports.lead.may_choose.filter((k) => k !== "borrow");
  form.profile.value = "";
  form.harness.value = "";
  ctx.sync();
  check("...while a borrow the policy keeps shut is still the parent's",
        [form.borrow.disabled, ctx.borrow()], [true, "work"]);
  reports.lead.may_choose = ["args", "model", "effort", "borrow", "null_token",
                             "profile", "worktree"];
  delete SESSIONS[0].borrow;
  form.borrow.value = "";
  form.profile.value = "work";
  form.harness.value = "claude";
  ctx.sync();
  form.profile.value = "home";
  form.harness.value = "claude";
  ctx.sync();
  form.model.value = "sonnet";
  form.borrow.value = "work";
  form.args.value = "--verbose  --trace x";
  form.cwd.value = "F:/repo";
  check("a child sends what was opened, spelt in the API's keys",
        ctx.fields(form, { name: "kid" }),
        { name: "kid", profile: "home:claude", borrow: "work", model: "sonnet",
          args: ["--verbose", "--trace", "x"], workspace: "repo" });
  check("...and the directory travels as a registry name, never a path",
        ctx.fields(form, {}).cwd, undefined);

  /* A path the registry no longer names (edited under the form): the pick is
     sent as a path so the daemon says why, rather than dropped here. */
  form.cwd.value = "F:/elsewhere";
  check("an unregistered directory is sent for the daemon to refuse",
        ctx.fields(form, {}).cwd, "F:/elsewhere");
  form.cwd.value = "F:/repo";

  /* --null is ungated (it takes a credential away), and ticking it takes the
     borrow row down rather than provoking the daemon's refusal of the pair. */
  form.null_token.checked = true;
  ctx.sync();
  check("--null greys the borrow row and empties it",
        [form.borrow.disabled, form.borrow.value], [true, ""]);
  check("and the payload carries the tick, not the emptied borrow",
        [ctx.fields(form, {}).null_token, ctx.fields(form, {}).borrow],
        [true, undefined]);
  form.null_token.checked = false;
  form.borrow.value = "work";
  ctx.sync();

  /* The compatibility spawnable_harnesses field does not widen the
     policy-filtered Harness options. */
  reports.lead.spawnable_harnesses = ["codex"];
  await reread("lead");
  check("an old spawnable_harnesses field adds no Harness option",
        form.harness.options.some((o) => o.value === "codex"), false);

  /* An OAuth child has no shared token route. Role remains a mesh field. */
  PROFILE_DETAILS.home.harness = "codex";
  PROFILE_DETAILS.home.borrow_allowed = false;
  PROFILE_DETAILS.home.borrow_mode = "none";
  form.profile.value = "home";
  form.harness.value = "codex";
  form.args.value = "";
  ctx.sync();
  check("a non-claude child has no token rows and keeps role available",
        [form.null_token.disabled, form.borrow.disabled, form.role.disabled,
         form.borrow.value, form.role.value],
        [true, true, false, "", ""]);
  /* The two reasons a row is shut, kept apart. The policy above opened
     borrow and null_token; the codex harness is what closed them again. One
     sentence for both told the operator who HAS unlocked those rows in
     ~/.claude-launcher/.claunch.yaml that the unlock did not take. */
  check("a row the policy opened and the child then shut is not blamed on the policy",
        [box_["parent-hint"].textContent.includes("stay its parent's"),
         box_["parent-hint"].textContent.includes(
           "borrow, null_token are closed by what this child runs, not by " +
           "the policy — an unlock does not reopen them")],
        [false, true]);
  check("Codex gets its own runtime panel",
        [box_["new-codex-runtime"].classList.contains("hidden"),
         form.codex_yolo.checked, form.codex_sandbox.checked],
        [false, true, false]);
  check("the Claude layout is removed when the child is Codex",
        box_["new-claude-runtime"].classList.contains("hidden"), true);
  check("...and the Pi tools panel stays down for Codex",
        box_["new-pi-runtime"].classList.contains("hidden"), true);
  check("an unchanged Codex mode inherits without replacing parent args",
        ctx.fields(form, {}).args, undefined);
  form.codex_sandbox.checked = true;
  check("changing the Codex sandbox preserves the two-axis YOLO choice",
        ctx.fields(form, {}).args,
        ["-a", "never", "--sandbox", "workspace-write"]);
  form.codex_sandbox.checked = false;
  check("changing harness does not rewrite the membership stance",
        stances, 0);
  /* An API-key child keeps Borrow and the harness-neutral role. */
  PROFILE_DETAILS.home.harness = "pi";
  PROFILE_DETAILS.home.borrow_allowed = true;
  PROFILE_DETAILS.home.borrow_mode = "token";
  form.profile.value = "home";
  form.harness.value = "pi";
  ctx.sync();
  check("another harness does not reuse the Codex runtime layout",
        box_["new-codex-runtime"].classList.contains("hidden"), true);
  check("an API-key child can borrow, cannot use null, and can use role",
        [form.null_token.disabled, form.borrow.disabled, form.role.disabled],
        [true, false, false]);

  /* Pi's builtin tools: one generated row per declared tool. The parent is
     claude, so there is nothing to inherit — the ticks start from the
     profile's default (profile_details[].tools), and the policy's args
     unlock is what leaves them open. */
  check("Pi gets its own tools panel, one row per declared tool",
        [box_["new-pi-runtime"].classList.contains("hidden"),
         piList.kids.length, form._piToolInputs.map((t) => t.input.name)],
        [false, 1, ["pi_tool_full_read"]]);
  check("a child on another harness than its parent starts from the profile default",
        [form._piToolInputs[0].input.checked, form._piToolInputs[0].input.disabled],
        [true, false]);
  check("...which the hint reads as the Pi default, not the parent's",
        box_["new-pi-runtime-hint"].textContent, "builtin tools: full_read");
  check("ticks that still say the default send no tools key",
        "tools" in ctx.fields(form, {}), false);
  form._piToolInputs[0].input.checked = false;
  check("unticking every tool sends the empty list, not nothing",
        ctx.fields(form, {}).tools, []);
  form._piToolInputs[0].input.checked = true;
  /* The same profile, with the daemon saying its switches turn the tool off:
     a different default is a different seeding. */
  PROFILE_DETAILS.home.tools = [];
  form.profile.value = "work";
  ctx.sync();
  form.profile.value = "home";
  form.harness.value = "pi";  // the profile switch rebuilt the harness row
  ctx.sync();
  check("a profile whose switches turn a tool off seeds it unticked",
        form._piToolInputs[0].input.checked, false);
  form._piToolInputs[0].input.checked = true;
  check("...and ticking it then is the answer that travels",
        ctx.fields(form, {}).tools, ["full_read"]);
  /* A re-sync on the same parent and profile — the two-second poll — must
     not put the seeding back over that tick. */
  ctx.sync();
  check("a poll leaves the operator's tick alone",
        form._piToolInputs[0].input.checked, true);
  delete PROFILE_DETAILS.home.tools;

  /* A Pi parent: the child runs the parent's harness, so what an absent key
     inherits is the parent's own choice — and with no report yet the rows
     are the parent's, greyed with the ticks showing that choice. */
  form.parent.value = "pilot";
  ctx.sync();
  // A parent switch rebuilds the harness row onto the profile's default;
  // the child that runs the parent's harness is the one on the inherit pair.
  form.profile.value = "";
  form.harness.value = "";
  ctx.sync();
  check("a Pi child of a Pi parent starts from the parent's own choice, locked",
        [box_["new-pi-runtime"].classList.contains("hidden"),
         form._piToolInputs[0].input.checked, form._piToolInputs[0].input.disabled],
        [false, false, true]);
  check("...and the hint says whose choice it is",
        box_["new-pi-runtime-hint"].textContent,
        "no builtin tools · inherited from pilot (spawn.allow_args)");
  check("a locked panel sends no tools key", "tools" in ctx.fields(form, {}), false);
  reports.pilot = { may_choose: ["args"], spawnable_harnesses: [],
                    soft_blocked_by: [] };
  await ctx.policy();
  check("the args unlock hands the rows back",
        form._piToolInputs[0].input.disabled, false);
  check("...still saying the parent's choice, so nothing travels yet",
        [form._piToolInputs[0].input.checked, "tools" in ctx.fields(form, {})],
        [false, false]);
  form._piToolInputs[0].input.checked = true;
  check("a tick away from the parent's choice travels as the list",
        ctx.fields(form, {}).tools, ["full_read"]);
  form.parent.value = "lead";
  form.profile.value = "home";
  form.harness.value = "pi";
  ctx.sync();
  await ctx.policy();
  PROFILE_DETAILS.home.harness = "claude";
  PROFILE_DETAILS.home.borrow_allowed = true;
  PROFILE_DETAILS.home.borrow_mode = "provider-token";
  form.harness.value = "claude";
  ctx.sync();
  check("back on claude the rows come back",
        [form.null_token.disabled, form.borrow.disabled, form.role.disabled],
        [false, false, false]);
  check("...and the Pi tools panel goes down with the harness",
        box_["new-pi-runtime"].classList.contains("hidden"), true);

  /* The soft child cap: shown, PRE-TICKED, and only while the daemon says
     the cap is reached. The cap warns rather than refusing, so the row is
     there to report the crossing and to let anyone who wants the strict
     reading untick it — not to collect a permission the daemon no longer
     asks for. */
  check("no cap reached, no over-limit row",
        box_["new-over-row"].classList.contains("hidden"), true);
  reports.lead.soft_blocked_by = ["child limit reached (4 running/4)"];
  await reread("lead");
  check("a parent at its limit is told, and the crossing is pre-answered",
        [box_["new-over-row"].classList.contains("hidden"),
         box_["new-over-text"].textContent
           .startsWith("child limit reached (4 running/4)"),
         form.over_limit.checked],
        [false, true, true]);
  check("the pre-tick travels", ctx.fields(form, {}).over_limit, true);
  /* Untick = "hold me to the cap", and THAT has to travel too: it is the one
     answer that changes what the daemon does, and a falsy-dropping payload
     builder would swallow it into "you did not say", which crosses. */
  form.over_limit.checked = false;
  check("an untick travels as a false, not as nothing",
        ctx.fields(form, {}).over_limit, false);
  /* A re-sync on the SAME parent must not put the tick back over that
     untick: the row is synced by more than the parent changing under it (the
     session list refreshing does it too), and re-answering yes on every
     sync would quietly undo the one answer that changes anything.
     Deliberately not `reread`, which clears the parent first: that hides the
     row, and a hidden row's answer is cleared on purpose — see below. */
  ctx.sync();
  await ctx.policy();
  check("a re-sync on the same parent leaves the untick alone",
        [box_["new-over-row"].classList.contains("hidden"),
         form.over_limit.checked],
        [false, false]);
  /* ...and a slot freed while the form stood open takes the row and every
     answer with it: an answer to a question no longer asked must not travel
     as a silent override, in either direction. */
  reports.lead.soft_blocked_by = [];
  await reread("lead");
  check("a freed slot takes the row and the answer with it",
        [box_["new-over-row"].classList.contains("hidden"),
         form.over_limit.checked, ctx.fields(form, {}).over_limit],
        [true, false, undefined]);

  /* The fork: offered here, because this parent is claude and has a
     conversation pinned. */
  check("the fork row appears with the parent",
        box_["new-fork-row"].classes.has("hidden"), false);
  check("a claude parent with a conversation can be forked",
        form.fork_parent.disabled, false);
  form.fork_parent.checked = true;

  /* A parent with nothing pinned cannot be forked, and a tick already given
     is taken back rather than sent into a refusal. Its policy is its own, so
     the rows go back to inherited until that report arrives. */
  form.parent.value = "quiet";
  ctx.sync();
  check("a parent with no conversation cannot be forked",
        [form.fork_parent.disabled, form.fork_parent.checked], [true, false]);
  check("...and the row says why",
        box_["new-fork-row"].title,
        "the parent has no Claude or Codex conversation to copy");
  check("another parent is another policy — nothing is carried over",
        greyed(), [true, true, true, true, true, true, true, true, true, true, true, true]);

  /* A report that arrives after the pick moved on is dropped: it describes a
     parent this form is no longer building a child of. */
  reports.quiet = { may_choose: ["profile"], spawnable_harnesses: [],
                    soft_blocked_by: [] };
  const late = ctx.policy();
  form.parent.value = "pi";
  ctx.sync();
  check("a Codex parent with a pinned conversation can be forked",
        form.fork_parent.disabled, false);
  await late;
  check("a late report for an abandoned parent opens nothing",
        form.profile.disabled, true);

  check("the Codex fork offer survives an unrelated late policy response",
        form.fork_parent.disabled, false);

  /* Back to no parent: every row is handed back, and the create form's own
     rules decide them again. */
  const before = forkSyncs;
  form.parent.value = "";
  ctx.sync();
  check("clearing the parent hands the rows back",
        ["profile", "harness", "model", "cwd", "args"].map((k) => form[k].disabled),
        [false, false, false, false, false]);
  check("the inherit entries go with it, leaving a concrete pair",
        [form.profile.options[0].value, !!form.profile.value,
         form.harness.options[0].value, !!form.harness.value],
        ["work", true, "claude", true]);
  check("the blank directory entry is the daemon's own again",
        form.cwd.options[0].textContent, "(daemon cwd)");
  check("the root form keeps Profile and Harness as separate controls",
        form.profile === form.harness, false);
  check("the fork row goes with it",
        box_["new-fork-row"].classes.has("hidden"), true);
  check("and the create form re-derives its own greying",
        forkSyncs > before, true);

  /* A parent that vanishes between polls (killed, cleared) takes the spawn
     with it rather than posting a child to a session that is not there. */
  form.parent.value = "lead";
  ctx.sync();
  check("the parent resolves while it is live", ctx.parentOf().name, "lead");
  ctx.setSessions(SESSIONS.filter((s) => s.name !== "lead"));
  ctx.refresh();
  check("a parent that vanished falls back to a session of its own",
        [form.parent.value, ctx.parentOf()], ["", null]);

  /* ---- the project row ----
     A child is filed under its parent's project when the request says
     nothing about one (spawn.py's `_file_under_project`: `asked or
     inherited`). Naming one is also what asks for the move that follows it:
     with no directory sent, the daemon then starts the child in that
     project's default workspace. So the row's untouched answer has to travel
     as NOTHING. Sending the parent's own name would file the child exactly
     where it was already going and move it out of its parent's directory on
     the way — the operator having chosen neither. */
  ctx.setSessions(SESSIONS);
  ctx.refresh();
  form.parent.value = "";
  ctx.sync();
  form.parent.value = "lead";
  ctx.sync();
  check("a child's project row opens on an entry that travels as nothing",
        [form.project.options[0].value, form.project.value], ["", ""]);
  check("that entry names the project the child would be filed under",
        form.project.options[0].textContent, "(the parent's: default)");
  /* The payload rule this row is written for lives in the create form's
     submit handler (`if (f.project && f.project.value) body.project = ...`),
     which is not a function this harness can slice. What it reads is exactly
     the value above, so the rule is spelled out here against it. */
  const projectSent = () => (form.project.value ? form.project.value : undefined);
  check("so an untouched row sends no project at all", projectSent(), undefined);

  /* The label follows the parent, because "" means "the parent's" whichever
     parent is named — and a parent filed elsewhere says so. */
  SESSIONS[1].project = "repo";
  ctx.setSessions(SESSIONS);
  ctx.refresh();
  form.parent.value = "quiet";
  ctx.sync();
  check("a parent filed elsewhere names that project on the row",
        [form.project.options[0].textContent, form.project.value],
        ["(the parent's: repo)", ""]);

  /* A pick is an answer, and the two-second poll must not take it back —
     which is what the old seed needed a once-per-parent flag to avoid. */
  form.project.value = "default";
  ctx.sync();
  ctx.sync();
  check("a picked project survives the poll", form.project.value, "default");
  check("and it is what travels", projectSent(), "default");
  form.parent.value = "lead";
  ctx.sync();
  check("a change of parent relabels the entry without taking the pick back",
        [form.project.options[0].textContent, form.project.value],
        ["(the parent's: default)", "default"]);

  /* Ungated: filing a child under a project is a label on the roster, not a
     change to what runs (spawn.py: "Always listed"). A report that opens
     nothing greys every other inherited row and leaves this one alone. */
  form.parent.value = "";
  ctx.sync();
  form.parent.value = "pi";
  ctx.sync();
  check("no report greys the inherited rows but not the project",
        [form.cwd.disabled, form.args.disabled, form.project.disabled],
        [true, true, false]);

  /* Back to a session of its own, "" would mean the default project rather
     than an inherited one, so the entry goes — and the row lands on where
     the rail is looking rather than on nothing. */
  ctx.setProject("repo");
  form.parent.value = "";
  ctx.sync();
  check("its own session's form has no inherit entry",
        form.project.options.some((o) => o.value === ""), false);
  check("and the row falls back to the rail's project",
        form.project.value, "repo");
  ctx.setProject("");
  SESSIONS[1].project = undefined;

  /* ---- the Model row remembers the last pick, per parent profile ----
     The row starts on the parent's own model, so a parent launched on
     `sonnet` used to hand every child `sonnet` however often the operator
     picked something else (claunch-pg64g). The last pick is kept per parent
     PROFILE and child harness, and put back only on a row the policy has
     opened. */
  SESSIONS.push(
    { name: "rec", status: "idle", harness: "claude", profile: "work:claude",
      model: "sonnet", cwd: "F:/repo" },
    { name: "rec2", status: "idle", harness: "claude", profile: "home:claude",
      model: "sonnet", cwd: "F:/repo" },
    { name: "shut", status: "idle", harness: "claude", profile: "work:claude",
      model: "sonnet", cwd: "F:/repo" });
  ctx.setSessions(SESSIONS);
  ctx.refresh();
  const modelOpen = { may_choose: ["model"], spawnable_harnesses: [],
                      soft_blocked_by: [] };
  reports.rec = modelOpen;
  reports.rec2 = modelOpen;
  reports.shut = { may_choose: [], spawnable_harnesses: [], soft_blocked_by: [] };
  await reread("rec");
  check("nothing remembered: the row starts on the parent's model",
        [form.model.disabled, form.model.value], [false, "sonnet"]);

  ctx.saveModel(ctx.parentOf(), "claude", "opus");
  check("the pick is stored under the parent's profile and the child harness",
        JSON.parse(stored["claunch_spawn_model:t"]), { "work:claude": "opus" });
  form.parent.value = "";
  ctx.sync();
  ctx.policy();
  form.parent.value = "rec";
  // What applySessionParentChange does on every pick of a parent: the row is
  // not rebuilt for a parent picked again, so the recall is asked out loud.
  form._modelRecallPending = true;
  ctx.sync();
  check("while the policy is unknown the greyed row keeps the parent's model",
        [form.model.disabled, form.model.value], [true, "sonnet"]);
  await ctx.policy();
  check("once the row opens, the remembered pick is put back",
        form.model.value, "opus");
  check("...and it travels, since it differs from what the child inherits",
        ctx.fields(form, {}).model, "opus");

  form.model.value = "haiku";
  ctx.sync();
  ctx.sync();
  check("a pick made in this opening survives the poll", form.model.value, "haiku");

  /* A fresh opening over a row that was not rebuilt: the close put back the
     page's value, and the recall is asked again (applySessionModalRecall). */
  form.model.value = "sonnet";
  form._modelRecallPending = true;
  ctx.modelRecall(form);
  check("a new opening asks the recall again without a rebuild",
        form.model.value, "opus");

  await reread("rec2");
  check("another parent profile has its own memory",
        form.model.value, "sonnet");

  await reread("shut");
  check("a row the policy keeps shut is not written",
        [form.model.disabled, form.model.value], [true, "sonnet"]);

  ctx.saveModel({ profile: "work:claude" }, "claude", "");
  form._modelRecallPending = true;
  await reread("rec");
  check("\"(harness default)\" is a pick of its own and is put back",
        form.model.value, "");
  ctx.saveModel({ profile: "work:claude" }, "claude", "gpt-9");
  form.model.value = "sonnet";     // what the close put back
  form._modelRecallPending = true;
  await reread("rec");
  check("a remembered model the harness no longer offers is not restored",
        form.model.value, "sonnet");

  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("spawnform_check: ok");
}

main();
