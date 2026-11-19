/* The Worktree row's Reuse picker, driven against the real functions from
   app.js.

   The list is the daemon's answer about ONE directory, and the row does not
   name it — so four things can go wrong without anything on screen saying
   so, and all four have:

   - **The source.** `newSessionCwd()` is "where this session will stand":
     the directory the operator picked, or the parent's own while the row is
     unanswered. A directory of "" reaches the daemon as `resolve_cwd(None)`,
     which is the daemon's OWN process directory — so a fallback taken for
     the wrong reason silently lists another repository's checkouts.
   - **When it is read.** The spawn policy report is what settles the
     Directory row, and it arrives after the modal is on screen. A list
     fetched before it landed was fetched from wherever the row pointed while
     the answer was in flight, and nothing re-read it afterwards.
   - **The narrowing.** A filter written against one repository's checkouts
     means nothing against another's, and a pick the filter hides must not
     stay selected behind it — a hidden <option> is still what
     `select.value` holds, and Reuse would then cut a checkout the operator
     cannot see they chose.
   - **The branch the rebase aims at.** `master` and `main` are both in the
     wild; the button has to name the one THIS repository has, and offer
     nothing where it has neither.

   The hint line is pinned with them, because it is the only part of the row
   that says which directory the names came from. */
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
function sliceLet(name) {
  const start = src.indexOf(`let ${name} =`);
  if (start < 0) throw new Error(`cannot locate let ${name} in app.js`);
  return src.slice(start, src.indexOf(";", start) + 1);
}

function sliceConst(name) {
  const start = src.indexOf(`const ${name} =`);
  if (start < 0) throw new Error(`cannot locate const ${name} in app.js`);
  return src.slice(start, src.indexOf("};", start) + 2);
}

function sliceLine(name) {
  const start = src.indexOf(`const ${name} =`);
  if (start < 0) throw new Error(`cannot locate const ${name} in app.js`);
  return src.slice(start, src.indexOf(";", start) + 1);
}

/* ---- stub DOM ---- */
function control(value = "") {
  return { value, checked: false, disabled: false, options: [] };
}
function option(label, value) {
  return { label, value, textContent: label, disabled: false };
}
function picker(pairs = []) {
  const sel = {
    value: "", disabled: false,
    options: pairs.map(([l, v]) => option(l, v)),
    appendChild(o) { sel.options.push(o); return o; },
    get innerHTML() { return ""; },
    set innerHTML(v) { if (v === "") sel.options.length = 0; },
  };
  return sel;
}
const box_ = {};
function box(id) {
  return {
    id, textContent: "", title: "", disabled: false,
    classes: new Set(), attrs: {},
    setAttribute(k, v) { box_[id].attrs[k] = String(v); },
    getAttribute(k) { return box_[id].attrs[k]; },
    classList: {
      add: (c) => box_[id].classes.add(c),
      remove: (c) => box_[id].classes.delete(c),
      contains: (c) => box_[id].classes.has(c),
      toggle: (c, on) => (on ? box_[id].classes.add(c) : box_[id].classes.delete(c)),
    },
  };
}
for (const id of ["new-worktree", "new-worktree-name-row",
                  "new-worktree-existing-row", "new-worktree-rebase-row",
                  "new-worktree-from-row",
                  "new-worktree-session-row",
                  "new-worktree-parent-row", "new-worktree-parent-label",
                  "worktree-hint", "worktree-rebase-trunk", "cwd-hint",
                  "worktree-create-mode"]) {
  box_[id] = box(id);
}

const form = {
  // The picker's values are PATHS — that is what the create form sends.
  cwd: picker([["(daemon cwd)", ""], ["repo — F:/repo", "F:/repo"],
               ["other — F:/other", "F:/other"]]),
  parent: picker([["(none — a session of its own)", ""], ["lead — idle", "lead"]]),
  // The four radios the markup ships, with the values it gives them: the
  // sync greys each one separately, and the parent's has a reason of its own.
  worktree_mode: Object.assign(
    [control("parent"), control(""), control("new"), control("existing")],
    { value: "" }),
  worktree_name: control(""),
  worktree_filter: control(""),
  worktree_existing: picker(),
  worktree_session: picker(),
  worktree_rebase: control(""),
  worktree_from: picker(),
  worktree_from_filter: control(""),
};

let sessions = [];
let registry = [];
const asked = [];
/* The daemon's answer per directory. Three repositories are enough to tell
   the sources apart: the picked one, the parent's, and the daemon's own. */
const REPOS = {
  "F:/repo": { repo: true, root: "F:/repo", branch: "master",
               root_branch: "master",
               branches: ["master", "feature", "loose"],
               worktrees: ["w-alpha", "w-beta"],
               worktree_branches: { "w-alpha": "w-alpha", "w-beta": "feature" },
               create: { mode: "cow", config: "F:/repo/.claunch/worktree.yaml",
                         summary: "block-cloned on ReFS by pwsh x.ps1" } },
  "F:/other": { repo: true, root: "F:/other", branch: "main",
                branches: ["main"], worktrees: ["o-one"] },
};
function answer(cwd) {
  asked.push(cwd);
  return REPOS[cwd] || { repo: false, root: "", branch: "", branches: [],
                         worktrees: [] };
}

const ctx = {};
new Function(
  "exports", "$", "document", "Option", "sessionsCache", "api",
  "workspacesCache", "renderWorkspaces", "renderHome", "syncSpawnMode",
  "refreshWorkflowChoices", "beadsMode", "refreshIssueChoices",
  [`let newSpawnReport = null, newSpawnReportFor = null;`,
   sliceLet("newWorktreeFor"), sliceLet("newWorktreeGit"),
   sliceLet("newWorktreeFilter"), sliceLet("newWorktreeFromFilter"),
   sliceLine("WORKTREE_FROM_BRANCH_LIMIT"), sliceLet("pendingWorktreeMode"),
   // A seeded checkout name waits for this same list (claunch-8x6v2).
   sliceLet("pendingWorktreeSeed"),
   slice("cwdSplit"), slice("shortenPath"), slice("cwdShort"),
   slice("spawnParent"), slice("spawnParentName"),
   slice("newSessionCwd"), slice("newWorktreeMode"),
   slice("worktreeTrunkBranch"), slice("syncWorktreeTrunkButton"),
   slice("updateWorktreeOptions"),
   slice("renderWorktreeOptions"), slice("worktreeRowUsable"),
   slice("worktreeWhy"),
   // Why the parent's own checkout is missing, which the row's caption reads
   // (claunch-36kwf.1): "waiting for the list" and "sent elsewhere" are two
   // facts, and a single caption for both is what this check pins apart.
   slice("worktreeParentWhy"),
   `const PARENT_WORKTREE = "@parent";`,
   slice("worktreePathKey"), slice("worktreeParentOffer"),
   slice("worktreeSessions"), slice("worktreeOfSession"),
   slice("renderWorktreeSessionOptions"), slice("pickWorktreeSession"),
   slice("renderWorktreeFromOptions"), slice("worktreeFromBranch"),
   slice("syncNewWorktree"),
   sliceConst("WORKTREE_CREATE_TAG"), slice("renderWorktreeCreateMode"),
   // The pack offer rides the same directory edges; its own check is
   // prompt_packs_check.js.
   `function refreshPromptPackOffer() {}`,
   slice("refreshNewWorktree"),
   // The registry poll, which rebuilds the Directory row behind the form's
   // back. Everything it closes over that is a function arrives as a
   // parameter; the module state it reads is declared here.
   sliceLet("workspacesRendered"),
   sliceLet("workspacesFormRendered"),
   `let wsOpen = false, currentPage = "home";`,
   slice("refreshWorkspaces"),
   slice("applySessionCwdChange"),
   `exports.refresh = refreshNewWorktree;
    exports.render = renderWorktreeOptions;
    exports.sync = syncNewWorktree;
    exports.trunk = worktreeTrunkBranch;
    exports.pickSession = pickWorktreeSession;
    exports.trunkSync = syncWorktreeTrunkButton;
    exports.setSessions = (s) => { sessionsCache = s; };
    exports.filter = (q) => { newWorktreeFilter = q; };
    exports.fromFilter = (q) => { newWorktreeFromFilter = q; };
    exports.fromLimit = WORKTREE_FROM_BRANCH_LIMIT;
    exports.renderFrom = renderWorktreeFromOptions;
    // The daemon's answer, applied the way refreshSpawnPolicy applies it —
    // the row is only usable once THIS parent's report says so.
    exports.policy = (name, report) => {
      newSpawnReportFor = name; newSpawnReport = report;
    };
    // The recall parks its answer here and the sync spends it, so a check
    // needs both ends: what was parked, and what is left after a sync.
    exports.park = (m) => { pendingWorktreeMode = m; };
    exports.parked = () => pendingWorktreeMode;
    // A seeded checkout name (a spawn request's Manual form) is parked the
    // same way and spent by the same sync, but answers NEW or REUSE from
    // the list (claunch-8x6v2).
    exports.seed = (n) => { pendingWorktreeSeed = n; };
    exports.seeded = () => pendingWorktreeSeed;
    exports.pollRegistry = refreshWorkspaces;
    exports.setRegistry = (list) => { registry = list; };`].join("\n")
)(ctx,
   (id) => (id === "new-session" ? form : box_[id] || null),
   // refreshWorkspaces reaches the row the way the page does, by selector.
   { querySelector: (sel) => (sel.includes("name=cwd") ? form.cwd : null),
     createElement: () => option("", "") },
   function Option(label, value) { return option(label, value); },
   sessions,
   async (url) => {
     if (String(url) === "/api/workspaces") return { ok: true, json: async () => ({ workspaces: registry }) };
     const cwd = decodeURIComponent(String(url).replace(/^.*cwd=/, ""));
     return { ok: true, json: async () => answer(cwd) };
   },
   // workspacesCache starts empty; the poll fills it from the registry the
   // api stub above serves.
   [],
   // renderWorkspaces and renderHome belong to other pages this check does
   // not open; syncSpawnMode is the form's own gating.
   () => {}, () => {}, () => {},
   // applySessionCwdChange is sliced for real, so its own dependencies have
   // to exist — what it does to the worktree list is the point of the case.
   () => {}, () => "", () => {});

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}
/* The checkouts on the picker. The entry at the top -- "(pick a worktree)"
   for a session of its own, the parent's checkout for a child -- is read
   apart, by `head()`. */
const names = () => form.worktree_existing.options
  .map((o) => o.value).filter((v) => v !== "" && v !== "@parent");
const head = () => form.worktree_existing.options[0] &&
  form.worktree_existing.options[0].value;
/* The poll reaches the pickers through applySessionCwdChange, which calls
   refreshNewWorktree without awaiting it — one macrotask turn lets the fetch
   it started settle, the way it would on a live page before the next frame. */
const settle = () => new Promise((r) => setTimeout(r, 0));
/* The parent's-checkout radio: whether its row is on screen, and the control
   the sync greys. Read by several cases, so defined with the other helpers. */
const parentRadioShown = () =>
  !box_["new-worktree-parent-row"].classes.has("hidden");
const parentRadio = () =>
  form.worktree_mode.find((r) => r.value === "parent");

async function main() {
  ctx.setSessions([{ name: "lead", status: "idle", cwd: "F:/repo" }]);

  /* -- the source is the directory the row points at -------------------- */
  form.parent.value = "";
  form.cwd.value = "F:/other";
  await ctx.refresh();
  check("the list is read from the directory the row points at",
        asked[asked.length - 1], "F:/other");
  check("...and it is that directory's checkouts that are offered",
        names(), ["o-one"]);

  /* -- an unanswered Directory row means the parent's own directory ------ */
  form.parent.value = "lead";
  form.cwd.value = "";                    // "(inherit the parent's directory)"
  await ctx.refresh();
  check("an unanswered row is the parent's directory, not the daemon's",
        asked[asked.length - 1], "F:/repo");
  check("...and the parent's checkouts are what it offers",
        names(), ["w-alpha", "w-beta"]);

  /* -- the list is re-read when the source moves ------------------------- */
  form.cwd.value = "F:/other";
  await ctx.refresh();
  check("moving the directory re-reads the list",
        asked[asked.length - 1], "F:/other");

  /* -- the hint names the directory the names came from ------------------ */
  ctx.policy("lead", { may_choose: ["worktree"] });
  form.worktree_mode.value = "existing";
  ctx.sync();
  const hint = box_["worktree-hint"];
  check("the hint names the directory the list was read from",
        [hint.textContent, hint.classes.has("hidden"), hint.classes.has("info")],
        ["checkouts of F:/other", false, true]);

  /* -- a NEW checkout says how it will be made, before it is ------------- */
  const how = box_["worktree-create-mode"];
  check("an existing checkout carries no creation line",
        how.classes.has("hidden"), true);
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.worktree_mode.value = "new";
  ctx.sync();
  check("copy-on-write is said before Create, with the config as its title",
        [how.textContent, how.classes.has("create-cow"), how.classes.has("hidden"),
         how.title],
        ["copy-on-write: block-cloned on ReFS by pwsh x.ps1",
         true, false, "F:/repo/.claunch/worktree.yaml"]);
  form.cwd.value = "F:/other";
  await ctx.refresh();
  ctx.sync();
  check("a repository whose answer has no mode hides the line again",
        [how.classes.has("hidden"), how.classes.has("create-cow")], [true, false]);
  form.worktree_mode.value = "existing";
  ctx.sync();

  /* -- a filter written against one repository does not outlive it ------- */
  ctx.filter("o-one");
  form.worktree_filter.value = "o-one";
  form.worktree_existing.value = "o-one";
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  check("a narrowing is dropped when the directory moves, box and all",
        [form.worktree_filter.value, names()], ["", ["w-alpha", "w-beta"]]);

  /* -- the narrowing narrows, and does not leave a hidden pick ---------- */
  form.worktree_mode.value = "existing";
  form.worktree_existing.value = "w-alpha";
  ctx.filter("beta");
  form.worktree_filter.value = "beta";
  ctx.render();
  check("the box narrows the same list", names(), ["w-beta"]);
  // A child's picker falls back to the parent's checkout, which is where
  // an untouched picker stands -- never to a hidden row.
  check("a pick the narrowing hides does not stay selected",
        form.worktree_existing.value, "@parent");

  ctx.filter("");
  ctx.render();
  check("an empty narrowing is the whole list",
        names(), ["w-alpha", "w-beta"]);
  form.worktree_existing.value = "w-beta";
  ctx.filter("w-b");
  ctx.render();
  check("a pick that survives the narrowing is kept",
        [names(), form.worktree_existing.value], [["w-beta"], "w-beta"]);
  ctx.filter("");
  ctx.render();

  /* -- a seeded checkout name: new or reuse, by the list ---------------- */
  ctx.policy("lead", { may_choose: ["worktree"] });
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.worktree_mode.value = "";
  form.worktree_name.value = "";
  ctx.seed("w-beta");
  ctx.sync();
  check("a seeded name the repository already has is the REUSE answer",
        [form.worktree_mode.value, form.worktree_existing.value, ctx.seeded()],
        ["existing", "w-beta", ""]);
  form.worktree_mode.value = "";
  ctx.seed("kid-wt");
  ctx.sync();
  check("...and one it does not is a NEW checkout of that name",
        [form.worktree_mode.value, form.worktree_name.value, ctx.seeded()],
        ["new", "kid-wt", ""]);

  /* -- the trunk button names THIS repository's trunk -------------------- */
  form.worktree_rebase.disabled = false;
  form.worktree_rebase.value = "";
  ctx.sync();
  check("the button names the trunk this repository has, not one assumed",
        box_["worktree-rebase-trunk"].textContent, "master");

  form.cwd.value = "F:/other";
  await ctx.refresh();
  ctx.sync();
  check("...and it follows the branch list when the directory moves",
        box_["worktree-rebase-trunk"].textContent, "main");

  /* A repository with neither is offered no button at all, rather than a
     button naming a branch that is not there. */
  const saved = REPOS["F:/other"];
  REPOS["F:/other"] = { ...saved, branch: "trunk", branches: ["trunk"] };
  // Away and back, so the memo does not answer for a directory whose branch
  // list has since been re-read.
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.cwd.value = "F:/other";
  await ctx.refresh();
  ctx.sync();
  const btn = box_["worktree-rebase-trunk"];
  check("a repository with no master or main gets no trunk to aim at",
        [btn.textContent, btn.disabled], ["trunk", true]);
  REPOS["F:/other"] = saved;

  /* -- and one press of it fills or clears the box ----------------------- */
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.worktree_rebase.value = "";
  ctx.sync();
  check("the box is not pressed while it holds something else",
        btn.getAttribute("aria-pressed"), "false");
  form.worktree_rebase.value = "master";
  ctx.trunkSync();
  check("a box already holding the trunk reads as pressed",
        btn.getAttribute("aria-pressed"), "true");

  /* -- the registry poll can move the row without a change event -------- */
  // A workspace whose directory went missing is dropped from the registry,
  // and the poll puts the Directory row back on "(daemon cwd)" from inside
  // itself. A programmatic `.value` fires no `change` event, so unless the
  // poll re-reads them the pickers below go on showing the repository the
  // row has already stopped naming — and a name taken from that list would
  // cut a checkout of the NEW repository.
  form.parent.value = "";
  ctx.policy("", null);
  registry = [{ name: "repo", path: "F:/repo", exists: true },
              { name: "other", path: "F:/other", exists: true }];
  await ctx.pollRegistry();
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  check("with the workspace registered, the row and the list agree",
        [form.cwd.value, names()], ["F:/repo", ["w-alpha", "w-beta"]]);

  registry = [{ name: "other", path: "F:/other", exists: true }];
  await ctx.pollRegistry();
  await settle();
  check("a workspace that went missing drops the row to the daemon's cwd",
        form.cwd.value, "");
  check("...and the worktree list is re-read from where the row now points",
        asked[asked.length - 1], "");
  check("...so the old repository's checkouts are off the picker",
        names(), []);

  /* -- a locked row says so instead of captioning ------------------------ */
  // The same parent, with spawn.allow_worktree shut: the row is not merely
  // unusable, it is unusable for a reason the operator can act on.
  form.parent.value = "lead";
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  ctx.policy("lead", { may_choose: [] });
  ctx.sync();
  const locked = box_["worktree-hint"];
  check("a locked row keeps its warning rather than a caption",
        [locked.textContent, locked.classes.has("info")],
        ["worktree selection is locked by spawn.allow_worktree", false]);
  // …and the parent's radio stays on the row with that reason on it, rather
  // than vanishing with the rest of the locked controls (claunch-36kwf).
  check("a locked row still shows the parent's radio, disabled, with why",
        [parentRadioShown(), parentRadio().disabled,
         box_["new-worktree-parent-label"].textContent],
        [true, true,
         "parent's checkout — unavailable: " +
         "worktree selection is locked by spawn.allow_worktree"]);

  /* -- a parent whose policy has not landed yet ------------------------- */
  // The form is open, the parent is picked, and the report is still in
  // flight: the row is on screen and says what it is waiting for. A row that
  // hid here is what made the option un-findable on a fresh spawn open.
  ctx.policy("", null);                   // no report for this parent
  ctx.sync();
  check("a row waiting on the policy still shows the radio and names the wait",
        [parentRadioShown(), parentRadio().disabled,
         box_["new-worktree-parent-label"].textContent],
        [true, true,
         "parent's checkout — unavailable: waiting for lead's spawn policy"]);
  // The caption under the group reads the same reason off the same function
  // (worktreeWhy): two spellings of it would drift, and the row and the
  // caption are read side by side.
  check("...and the caption under it says the same thing",
        box_["worktree-hint"].textContent, "waiting for lead's spawn policy");
  ctx.policy("lead", { may_choose: ["worktree"] });
  ctx.sync();
  check("...and the same row turns usable the moment the policy lands",
        [parentRadioShown(), parentRadio().disabled], [true, false]);

  /* -- a parent NAMED before the poll has carried its record ------------- */
  // The spawn box can open on a pinned parent while the session list is a
  // tick behind it: the row names a parent, `spawnParent()` finds no record.
  // Keying the row's visibility on the RECORD is what hid it outright
  // (claunch-36kwf) — the identity is the row's own value, not the cache.
  ctx.setSessions([]);                    // named, not (yet) in hand
  form.parent.value = "lead";
  ctx.sync();
  check("a parent named but not yet polled still shows the radio, and says " +
        "what it is waiting for",
        [parentRadioShown(), parentRadio().disabled,
         box_["new-worktree-parent-label"].textContent],
        [true, true,
         "parent's checkout — unavailable: waiting for lead's session record"]);
  ctx.setSessions([{ name: "lead", status: "idle", cwd: "F:/repo" }]);
  ctx.sync();
  check("...and the record landing turns it usable",
        [parentRadioShown(), parentRadio().disabled], [true, false]);

  /* -- a remembered mode waits for a row that can carry it ------------- */
  // Back to the locked parent from the case above. A remembered answer put
  // on the radios here would be sent at submit as a worktree the policy
  // refused, so it stays parked until the row can say otherwise.
  form.worktree_mode.value = "";
  ctx.policy("lead", { may_choose: [] });   // the locked parent again
  ctx.park("new");
  ctx.sync();
  check("a locked row does not take the remembered answer, and holds it",
        [form.worktree_mode.value, ctx.parked()], ["", "new"]);

  ctx.policy("lead", { may_choose: ["worktree"] });
  ctx.sync();
  check("the first sync that may carry it applies the remembered answer",
        [form.worktree_mode.value, ctx.parked()], ["new", ""]);
  // Spent, so a sync that runs later cannot put it back over a pick the
  // operator made in the meantime.
  form.worktree_mode.value = "";
  ctx.sync();
  check("...and it is spent, so a later sync leaves the row alone",
        form.worktree_mode.value, "");

  /* -- "existing" needs a checkout to name ----------------------------- */
  // A directory that offers none cannot carry that answer: taking it would
  // leave the row reading "existing" while the launch sends no worktree.
  form.parent.value = "";
  ctx.policy("", null);
  const bare = REPOS["F:/other"];
  REPOS["F:/other"] = { ...bare, worktrees: [] };
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.cwd.value = "F:/other";
  await ctx.refresh();
  form.worktree_mode.value = "";
  ctx.park("existing");
  ctx.sync();
  check("a remembered \"existing\" is dropped where no checkout is offered",
        [form.worktree_mode.value, ctx.parked()], ["", ""]);
  REPOS["F:/other"] = bare;

  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.worktree_mode.value = "";
  ctx.park("existing");
  ctx.sync();
  check("...and is taken where the directory has one to name",
        form.worktree_mode.value, "existing");

  /* -- the parent's own checkout is an entry, picked and read back ------ */
  // The parent stands in one of the repository's worktrees. The session
  // record spells the path the way Windows hands it back (backslashes, a
  // different case), and git spells it with slashes: the join must not care.
  const WT = "F:/repo/.claude/worktrees";
  const inRepo = { ...REPOS["F:/repo"],
    paths: { "w-alpha": `${WT}/w-alpha`, "w-beta": `${WT}/w-beta` } };
  REPOS["F:/repo"] = inRepo;
  REPOS[`${WT}/w-alpha`] = inRepo;
  ctx.setSessions([
    { name: "lead", status: "idle", cwd: "f:\\repo\\.claude\\worktrees\\w-alpha" },
    { name: "s9", status: "exited", cwd: `${WT}/w-beta` },
    { name: "s11", status: "exited", cwd: `${WT}/w-beta`, archived_at: "x" },
    { name: "s10", status: "idle", cwd: "F:/other/.claude/worktrees/o-one" },
    { name: "s12", status: "idle", cwd: "F:/repo" },
  ]);
  form.parent.value = "lead";
  form.cwd.value = `${WT}/w-alpha`;       // where the parent stands
  ctx.policy("lead", { may_choose: ["worktree"] });
  await ctx.refresh();
  form.worktree_mode.value = "existing";
  ctx.sync();
  check("a child's picker leads with the parent's checkout, picked",
        [head(), form.worktree_existing.value], ["@parent", "@parent"]);
  check("...named after the worktree and the parent",
        form.worktree_existing.options[0].label,
        "parent's checkout — w-alpha (lead)");
  check("...and the parent's worktree is not offered a second time by name",
        names(), ["w-beta"]);
  check("the parent's checkout takes no rebase: row hidden, box greyed",
        [box_["new-worktree-rebase-row"].classes.has("hidden"),
         form.worktree_rebase.disabled], [true, true]);
  check("the hint says the child shares the parent's checkout",
        box_["worktree-hint"].textContent.endsWith(
          "the child works in lead's checkout; no worktree is sent"), true);

  /* -- the parent's checkout radio: one click into it (claunch-r6m9v) ---- */
  check("a child in its parent's directory is offered the parent's radio",
        [parentRadioShown(), box_["new-worktree-parent-label"].textContent],
        [true, "parent's checkout — w-alpha (lead)"]);
  form.worktree_mode.value = "parent";
  ctx.sync();
  check("...picked, it asks nothing more: no picker, no rebase, no name",
        ["new-worktree-existing-row", "new-worktree-session-row",
         "new-worktree-rebase-row", "new-worktree-name-row",
         "new-worktree-from-row"].map((id) => box_[id].classes.has("hidden"))
          .concat([form.worktree_rebase.disabled]),
        [true, true, true, true, true, true]);
  check("...and the hint says the child shares the parent's checkout",
        box_["worktree-hint"].textContent.endsWith(
          "the child works in lead's checkout; no worktree is sent"), true);
  form.worktree_mode.value = "";
  ctx.park("parent");
  ctx.sync();
  check("a remembered parent's-checkout answer is applied while it is offered",
        [form.worktree_mode.value, ctx.parked()], ["parent", ""]);
  form.worktree_mode.value = "existing";
  ctx.sync();

  /* -- the From session row: this repository's checkouts, by session ----- */
  const sessionRows = () => form.worktree_session.options
    .map((o) => o.value).filter((v) => v !== "");
  check("only sessions in this repository's worktrees are offered " +
        "(not another repository, not the main checkout, not archived)",
        sessionRows(), ["lead", "s9"]);
  check("...labelled with the worktree, and an exited one says so",
        form.worktree_session.options.map((o) => o.label).slice(1),
        ["lead — w-alpha", "s9 — w-beta, exited"]);
  check("...and the row is on screen with the picker",
        box_["new-worktree-session-row"].classes.has("hidden"), false);

  ctx.pickSession("s9");
  check("picking a session puts its checkout on the picker",
        [form.worktree_existing.value, form.worktree_session.value],
        ["w-beta", "s9"]);
  check("...and a reused checkout takes a rebase again",
        [box_["new-worktree-rebase-row"].classes.has("hidden"),
         form.worktree_rebase.disabled], [false, false]);
  check("an exited session's checkout is not called in use",
        box_["worktree-hint"].textContent.includes("in use"), false);

  ctx.pickSession("lead");
  check("picking the parent is picking the parent's checkout",
        form.worktree_existing.value, "@parent");

  // The box above the picker matches session names too.
  ctx.filter("s9");
  form.worktree_filter.value = "s9";
  ctx.render();
  check("the box finds a checkout by the session standing in it",
        names(), ["w-beta"]);
  ctx.filter("zzz");
  form.worktree_filter.value = "zzz";
  ctx.render();
  ctx.pickSession("s9");
  check("a session pick the narrowing would hide clears the narrowing",
        [form.worktree_filter.value, form.worktree_existing.value],
        ["", "w-beta"]);

  // A live session in the checkout is named, since reusing it shares files.
  ctx.setSessions([
    { name: "lead", status: "idle", cwd: `${WT}/w-alpha` },
    { name: "s13", status: "busy", cwd: `${WT}/w-beta` },
  ]);
  ctx.render();
  form.worktree_existing.value = "w-beta";
  ctx.sync();
  check("a checkout a live session stands in is named in the hint",
        box_["worktree-hint"].textContent.endsWith("w-beta is in use by s13"),
        true);
  // A manual pick on the picker drops a session pick naming another one.
  form.worktree_session.value = "lead";
  ctx.render();
  check("the session row never names another checkout than the picker",
        form.worktree_session.value, "");

  /* -- the same directory without a parent has no parent's entry --------- */
  form.parent.value = "";
  ctx.policy("", null);
  await ctx.refresh();                    // same directory: no fetch
  check("a session of its own gets no parent's entry, only the prompt",
        [head(), names()], ["", ["w-alpha", "w-beta"]]);
  check("...and no parent's checkout radio", parentRadioShown(), false);
  ctx.park("parent");
  ctx.sync();
  check("a remembered parent's-checkout answer with no parent falls back",
        [form.worktree_mode.value, ctx.parked()], ["existing", ""]);

  /* -- another directory than the parent's has no parent's entry --------- */
  form.parent.value = "lead";
  ctx.policy("lead", { may_choose: ["worktree"] });
  form.cwd.value = `${WT}/w-alpha`;
  await ctx.refresh();
  form.worktree_mode.value = "parent";
  ctx.sync();
  form.cwd.value = "F:/other";
  await ctx.refresh();
  check("a child sent elsewhere has no parent's checkout on offer",
        [head(), names()], ["", ["o-one"]]);
  // The radio stays on screen and says why it cannot be taken: a child in
  // another directory has no parent's checkout among the ones listed
  // (claunch-36kwf). A row that vanished was the report this replaces.
  check("...the radio stays, disabled, and names the reason, and an answer " +
        "on it goes back to the default",
        [parentRadioShown(), parentRadio().disabled,
         box_["new-worktree-parent-label"].textContent,
         form.worktree_mode.value],
        [true, true,
         "parent's checkout — unavailable: " +
         "the child is sent to another directory than its parent's", ""]);

  /* -- the list a tick behind is a wait, not a destination ---------------- */
  // The other way the offer reads null while the row is usable: the list on
  // screen still describes the directory the row just moved OFF, and the
  // parent's own directory has not been read yet. Nothing has been sent
  // anywhere — the child is going exactly where the parent stands. Telling
  // an operator "another directory" here is the defect claunch-36kwf.1
  // reports: the same caption stood for two different facts.
  form.cwd.value = "";                    // unanswered: the parent's directory
  ctx.sync();                             // list still F:/other (no refresh)
  check("a list read from the previous directory says it is waiting, and " +
        "does not claim the child went elsewhere",
        [parentRadioShown(), parentRadio().disabled,
         box_["new-worktree-parent-label"].textContent],
        [true, true,
         "parent's checkout — unavailable: waiting for the list of lead's " +
         "directory"]);
  check("...and that caption is not the other fact's wording",
        box_["new-worktree-parent-label"].textContent
          .includes("another directory"), false);
  // The wait ends with the read it is waiting for, and the answer is the
  // parent's checkout — not a caption that lingers.
  await ctx.refresh();
  check("...and the read landing offers the checkout instead of a reason",
        [box_["new-worktree-parent-label"].textContent, parentRadio().disabled],
        ["parent's checkout — w-alpha (lead)", false]);
  // Back to a destination that really is another one, so the two captions
  // are read against the same form: whichever fact is true is what is said.
  form.cwd.value = "F:/other";
  await ctx.refresh();
  ctx.sync();
  check("...while a genuinely other directory keeps its own wording",
        box_["new-worktree-parent-label"].textContent,
        "parent's checkout — unavailable: " +
        "the child is sent to another directory than its parent's");
  check("...and neither reading borrows the other's phrase",
        [box_["new-worktree-parent-label"].textContent
           .includes("waiting for the list"),
         box_["new-worktree-parent-label"].textContent
           .includes("another directory")],
        [false, true]);

  /* -- a parent record with no directory has nothing to read ------------- */
  // Third branch of the same null: the record landed, but it carries no
  // directory, so there is no checkout list to read at all. This is not a
  // wait (the answer is in hand) and not a destination (nothing was moved).
  ctx.setSessions([{ name: "lead", status: "idle" }]);
  form.cwd.value = "";
  ctx.sync();
  check("a parent with no directory on its record says so",
        box_["new-worktree-parent-label"].textContent,
        "parent's checkout — unavailable: " +
        "lead's session record carries no directory");
  ctx.setSessions([
    { name: "lead", status: "idle", cwd: `${WT}/w-alpha` },
    { name: "s13", status: "busy", cwd: `${WT}/w-beta` },
  ]);
  form.cwd.value = "F:/other";
  await ctx.refresh();
  form.worktree_mode.value = "existing";
  ctx.sync();

  // A spawn open: the list still describes F:/other while the parent's own
  // directory is being read, and the spawn policy report lands first. The
  // remembered "parent" must wait for the parent's list rather than be
  // spent against the old one (claunch-r6m9v review, s7368-a).
  form.cwd.value = "";                    // unanswered: the parent's directory
  form.worktree_mode.value = "";
  const inFlight = ctx.refresh();         // not awaited: the fetch is in flight
  ctx.park("parent");
  ctx.policy("lead", { may_choose: ["worktree"] });
  ctx.sync();
  check("a remembered parent's-checkout answer waits while the list " +
        "describes another directory",
        [ctx.parked(), form.worktree_mode.value], ["parent", ""]);
  await inFlight;
  check("...and is applied once the parent's list lands",
        [form.worktree_mode.value, ctx.parked(), parentRadioShown()],
        ["parent", "", true]);
  form.worktree_mode.value = "";
  ctx.sync();

  // The same answer, synced before the refresh has even set out: the form
  // already points at another directory while the list (and the memo) still
  // describe this one. The answer waits for the new list there too.
  form.cwd.value = "F:/other";
  await ctx.refresh();
  form.cwd.value = "";                    // back to the parent's directory
  ctx.park("parent");
  ctx.sync();                             // before refreshNewWorktree
  check("a parent's-checkout answer synced before the refresh starts waits",
        [ctx.parked(), form.worktree_mode.value], ["parent", ""]);
  await ctx.refresh();
  check("...and is applied once the refresh brings the parent's list",
        [form.worktree_mode.value, ctx.parked()], ["parent", ""]);
  form.worktree_mode.value = "";
  ctx.sync();

  /* -- Branch from: a NEW checkout's start, never beside Rebase onto ----- */
  form.parent.value = "";
  ctx.policy("", null);
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.worktree_mode.value = "new";
  ctx.sync();
  const fromRows = () => form.worktree_from.options.map((o) => [o.label, o.value]);
  check("a new worktree is asked where it starts, and not asked to rebase",
        [box_["new-worktree-from-row"].classes.has("hidden"),
         form.worktree_from.disabled,
         box_["new-worktree-rebase-row"].classes.has("hidden"),
         form.worktree_rebase.disabled], [false, false, true, true]);
  check("Branch from offers HEAD, each worktree as its branch, then the " +
        "branches no worktree stands on (spelled refs/heads/)",
        fromRows(),
        [["repository HEAD — master", ""],
         ["worktree w-alpha on w-alpha — lead", "w-alpha"],
         ["worktree w-beta on feature — s13", "w-beta"],
         ["branch master", "refs/heads/master"],
         ["branch loose", "refs/heads/loose"]]);
  check("the hint says where the new branch starts",
        box_["worktree-hint"].textContent,
        "the new branch starts at master (committed work only)");
  form.worktree_from.value = "w-beta";
  ctx.sync();
  check("...and follows the pick: a worktree starts on the branch it has",
        box_["worktree-hint"].textContent,
        "the new branch starts at feature (committed work only)");
  ctx.render();
  check("a re-render keeps a pick that is still offered",
        form.worktree_from.value, "w-beta");
  REPOS["F:/repo"].root_branch = "feature";
  form.cwd.value = "F:/other";
  await ctx.refresh();
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  form.worktree_mode.value = "new";
  ctx.sync();
  check("a main checkout off the trunk is said out loud for the default",
        box_["worktree-hint"].textContent,
        "the new branch starts at feature (committed work only) — " +
        "the main checkout is not on master");
  REPOS["F:/repo"].root_branch = "master";
  form.worktree_mode.value = "existing";
  form.worktree_existing.value = "w-beta";
  ctx.sync();
  check("an existing worktree is asked to rebase, and not where it starts",
        [box_["new-worktree-from-row"].classes.has("hidden"),
         form.worktree_from.disabled,
         box_["new-worktree-rebase-row"].classes.has("hidden"),
         form.worktree_rebase.disabled], [true, true, false, false]);
  form.worktree_mode.value = "";
  ctx.sync();
  check("no worktree asks neither",
        [box_["new-worktree-from-row"].classes.has("hidden"),
         box_["new-worktree-rebase-row"].classes.has("hidden")], [true, true]);
  // A child: the parent's own checkout leads, named as such.
  form.parent.value = "lead";
  ctx.policy("lead", { may_choose: ["worktree"] });
  form.cwd.value = `${WT}/w-alpha`;       // where the parent stands
  await ctx.refresh();
  form.worktree_mode.value = "new";
  ctx.sync();
  check("a child's Branch from leads with the parent's checkout",
        fromRows()[1],
        ["worktree w-alpha on w-alpha — parent's checkout (lead)", "w-alpha"]);

  // Background refreshes must retain native option nodes while the operator
  // is using the form, including when unrelated session fields change.
  const pickers = [form.worktree_existing, form.worktree_session, form.worktree_from];
  const before = pickers.map((sel) => sel.options.slice());
  form.worktree_from.value = "w-beta";
  await ctx.refresh();
  check("unchanged poll preserves all option identities",
        pickers.every((sel, i) => sel.options.length === before[i].length &&
          sel.options.every((o, j) => o === before[i][j])), true);
  check("unchanged poll preserves branch selection", form.worktree_from.value, "w-beta");

  ctx.setSessions([
    { name: "lead", status: "working", cwd: `${WT}/w-alpha`, task: "new task" },
    { name: "s13", status: "exited", cwd: `${WT}/w-beta` },
  ]);
  await ctx.refresh();
  check("session exit updates its label",
        form.worktree_session.options.some((o) => o.label === "s13 — w-beta, exited"), true);
  check("session exit leaves unchanged branch nodes in place",
        form.worktree_from.options.every((o, j) => o === before[2][j]), true);
  const afterExit = pickers.map((sel) => sel.options.slice());
  ctx.setSessions([
    { name: "lead", status: "idle", cwd: `${WT}/w-alpha`, task: "other task" },
    { name: "s13", status: "exited", cwd: `${WT}/w-beta`, note: "updated" },
  ]);
  await ctx.refresh();
  check("unrelated session updates retain option nodes",
        pickers.every((sel, i) => sel.options.every((o, j) => o === afterExit[i][j])), true);

  /* -- Branch from in a repository with many branches (claunch-mu5ex) ---- */
  // Every branch used to be an <option>; with over a thousand of them each
  // rebuild held the page for about a second. Newest first is the daemon's
  // order, so the empty box lists the head of it and says how many are left.
  const LIMIT = ctx.fromLimit;
  const many = Array.from({ length: LIMIT + 10 },
    (_, i) => `b${String(i).padStart(2, "0")}`);
  REPOS["F:/many"] = { repo: true, root: "F:/many", branch: "master",
    root_branch: "master", branches: many, worktrees: ["w-one"],
    worktree_branches: { "w-one": "b00" } };
  form.parent.value = "";
  ctx.policy("", null);
  form.cwd.value = "F:/many";
  await ctx.refresh();
  form.worktree_mode.value = "new";
  ctx.sync();
  const branchRows = () => form.worktree_from.options
    .filter((o) => o.value.startsWith("refs/heads/")).map((o) => o.value);
  const lastRow = () =>
    form.worktree_from.options[form.worktree_from.options.length - 1];
  check("an empty box lists only the newest branches",
        branchRows(), many.slice(1, LIMIT + 1).map((b) => `refs/heads/${b}`));
  check("...and a greyed last row says how many more the box can find",
        [lastRow().label, lastRow().disabled],
        ["… 9 more branches — type in the box above to find one", true]);
  check("...while HEAD and the worktree rows stay",
        form.worktree_from.options.slice(0, 2).map((o) => o.value),
        ["", "w-one"]);
  check("the filter box is usable with the row",
        form.worktree_from_filter.disabled, false);

  ctx.fromFilter("b3");
  ctx.renderFrom();
  check("the box narrows the branch rows by name, with no more-row",
        [branchRows(), lastRow().disabled],
        [many.filter((b) => b.includes("b3")).map((b) => `refs/heads/${b}`),
         false]);
  check("...and the worktree rows by name or branch",
        form.worktree_from.options.some((o) => o.value === "w-one"), false);
  ctx.fromFilter("b0");
  ctx.renderFrom();
  check("a worktree whose branch matches stays",
        form.worktree_from.options.some((o) => o.value === "w-one"), true);

  const late = `refs/heads/${many[many.length - 1]}`;
  ctx.fromFilter(many[many.length - 1]);
  ctx.renderFrom();
  form.worktree_from.value = late;
  ctx.fromFilter("");
  ctx.renderFrom();
  check("a pick past the cut stays offered and picked when the box empties",
        [form.worktree_from.value, branchRows().includes(late),
         lastRow().label],
        [late, true, "… 8 more branches — type in the box above to find one"]);

  form.worktree_from_filter.value = "b3";
  ctx.fromFilter("b3");
  form.cwd.value = "F:/repo";
  await ctx.refresh();
  check("moving the directory empties the Branch from box",
        form.worktree_from_filter.value, "");
  form.worktree_mode.value = "existing";
  ctx.sync();
  check("the box is greyed with its picker", form.worktree_from_filter.disabled,
        true);

  if (failures) process.exit(1);
  console.log("worktreepicker_check: ok");
}
main().catch((e) => { console.error(e); process.exit(1); });
