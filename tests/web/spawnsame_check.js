/* The detail head's "Spawn same setup" (claunch-z6ltt).

   The plain Spawn opens the spawn wizard under a session and fills it from
   what the browser last used. This button opens the same wizard under the
   same session, filled instead with what that session was itself created
   with, so "another one like this" is one press.

   What must hold:

   1. the head carries the button, it opens the spawn tab under THIS session
      with spawnSameSeed's answer and the New session tab beside it (with
      the repository as the directory), and an exited session gets the New
      session tab alone (claunch-vg6bv);
   2. spawnSameSeed carries the mesh and roles the session holds, the
      workflow its run follows (v2 marked), its task, whether it stands in a
      launcher worktree, and the prompt packs it was given by tick — and
      never its name, handle or issue;
   3. applySessionModalSeed writes the mesh, subroles and a v2 workflow, and
      holds pack ticks until the offer for the form's directory is on hand,
      then ticks exactly the seeded packs. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.search(new RegExp(`(?:async )?function ${name}\\(`));
  if (start < 0) throw new Error("missing " + name);
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

let failures = 0;
const check = (name, cond, extra) => {
  if (cond) return;
  failures++;
  console.log(`FAIL ${name}${extra === undefined ? "" : " — " + JSON.stringify(extra)}`);
};
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);

/* ---- 1. the head ------------------------------------------------------- */
const head = slice("sessHead");
check("the head builds a 'Spawn same setup' button",
      head.includes('el("button", "wf-btn", "Spawn same setup")'));
// Wider than a phone the box it goes into is `display: contents`, so the row
// still reads Spawn, Spawn same setup, ... (claunch-0a5nk.5).
const afterSpawn = head.indexOf("extra.appendChild(same)", head.indexOf("head.appendChild(spawn)"));
check("...appended right after the plain Spawn, before Open PR",
      afterSpawn > 0 && afterSpawn < head.indexOf('"Open PR"'));
const docked = head.slice(head.indexOf("if (mine && terminalOnScreen()"));
check("...and kept when the panel is docked beside its own terminal (claunch-b6ril)",
      /^if \(mine && terminalOnScreen\(\) && !MOBILE_MQ\.matches\) \{\s*head\.appendChild\(same\);/
        .test(docked));
check("...which opens the wizard through openSpawnSame",
      /same\.addEventListener\("click", \(\) => openSpawnSame\(s\)\)/.test(head));
check("...and stays pressable on an exited session (it opens New session only)",
      !/same\.disabled = true/.test(head));
const opener = slice("openSpawnSame");
check("openSpawnSame offers both tabs, Child session first, pinned to s (claunch-vg6bv)",
      /tab: "spawn", parent: s\.name, seed,\s*modes: \["spawn", "new"\], newSeed/.test(opener));
check("...an exited session opens on New session alone",
      /s\.status === "exited"[\s\S]*tab: "new", seed, newSeed/.test(opener));
check("the dialog view takes the modes it is given",
      /options\.modes \|\| \[mode\]/.test(slice("createSessionFormView")));
check("switching to New session spends the held directory",
      /if \(want === "new"\) spendSpawnSameDirectory\(f, view\);/.test(slice("setSessionModalTab")));
// After the awaited option fills, wherever the rest of the opener settles:
// the point is the order against the fills, not that the call is the last
// statement before the closing brace.
{
  const openerSrc = slice("openSessionModal");
  const fills = openerSrc.search(/await (Promise\.all|optionSets)/);
  check("...and openSessionModal asks again once the workspace list has landed",
        fills >= 0 &&
        openerSrc.indexOf("spendSpawnSameDirectory(f, f._sessionView)") > fills);
}
{
  const rctx = {};
  vm.createContext(rctx);
  vm.runInContext(slice("spawnSameRoot") + "\nthis.f = spawnSameRoot;", rctx);
  check("the root of a launcher worktree is its repository",
        rctx.f("F:\\works\\repo\\.claude\\worktrees\\wt-1") === "F:\\works\\repo"
        && rctx.f("C:/r/.claude/worktrees/x/") === "C:/r");
  check("...and a main checkout is itself", rctx.f("C:/repo") === "C:/repo");
}
{
  const dctx = { calls: 0, applySessionCwdChange() { dctx.calls++; } };
  vm.createContext(dctx);
  vm.runInContext(slice("worktreePathKey") + "\n" + slice("spendSpawnSameDirectory")
    + "\nthis.f = spendSpawnSameDirectory;", dctx);
  const form = { cwd: { value: "D:/other", options: [] } };
  const view = { mode: "new", newSeed: { cwd: "F:\\Works\\Repo" } };
  dctx.f(form, view);
  check("a directory the row does not offer yet is held", !!view.newSeed && dctx.calls === 0);
  form.cwd.options = [{ value: "D:/other" }, { value: "f:/works/repo" }];
  dctx.f(form, view);
  check("...and written once it is offered, matched by path key",
        form.cwd.value === "f:/works/repo" && view.newSeed === null && dctx.calls === 1);
  const spawnView = { mode: "spawn", newSeed: { cwd: "f:/works/repo" } };
  form.cwd.value = "D:/other";
  dctx.f(form, spawnView);
  check("...never on the Child session tab", form.cwd.value === "D:/other" && !!spawnView.newSeed);
}

/* ---- 2. the seed ------------------------------------------------------- */
const ctx = {
  meshes: {}, runs: {}, cflow2RailCache: {},
  sessMeshes(name) { return ctx.meshes[name] || []; },
  sessCflowRun(name) { return ctx.runs[name] || null; },
};
vm.createContext(ctx);
vm.runInContext(slice("worktreePathKey") + "\n" + slice("spawnSameSeed")
  + "\nthis.spawnSameSeed = spawnSameSeed;", ctx);

ctx.meshes.s9 = [{ mesh: "mesh-1", handle: "s9", role: "worker",
                   roles: ["worker", "reviewer"] }];
ctx.runs.s9 = { workflow: "improv-worker-v2", version: 2 };
const full = ctx.spawnSameSeed({
  name: "s9", issue: "claunch-abc", task: "do the thing\nissue: claunch-xyz",
  cwd: "F:\\works\\repo\\.claude\\worktrees\\wt-1",
  prompt_packs: [
    { id: "house-style", text: "…" },
    { id: "role-worker", text: "…", source: "package", required_by: ["worker"] },
  ],
});
check("the mesh and the primary role the session holds",
      full.mesh === "mesh-1" && full.role === "worker", full);
check("the other roles it holds become subroles", eq(full.subroles, ["reviewer"]), full);
check("the run's workflow, marked v2",
      full.workflow === "improv-worker-v2" && full.workflow_version === 2, full);
check("the task it was opened with, verbatim", full.task === "do the thing\nissue: claunch-xyz");
check("a launcher worktree asks for a fresh one", full.worktree === true, full);
check("only the ticked packs; a role's required pack comes back with the role",
      eq(full.prompt_packs, ["house-style"]), full);
check("the name is blanked rather than copied", full.name === "", full);
check("no handle and no issue are carried",
      !("handle" in full) && !("issue" in full), full);

const bare = ctx.spawnSameSeed({ name: "lone", cwd: "C:/repo" });
check("a session in no mesh seeds no mesh or role",
      !("mesh" in bare) && !("role" in bare), bare);
check("...no run, no workflow", !("workflow" in bare), bare);
check("...its own checkout, no worktree", bare.worktree === false, bare);
check("...no task, no task row", !("task" in bare), bare);
check("...no packs recorded seeds an empty tick list", eq(bare.prompt_packs, []), bare);
check("a directory that merely contains 'worktrees' is not a launcher worktree",
      ctx.spawnSameSeed({ name: "x", cwd: "/home/u/worktrees/a" }).worktree === false);

/* ---- 2b. the v2 run's start inputs (claunch-76iqh) ---------------------- */
/* A v2 run lives on its own rail poll (cflow2RailCache), which the v1 cache
   does not see: the workflow comes from there when sessCflowRun is silent,
   and the start inputs come with it -- minus the issue, which is `s`'s
   record; the child settles its own on the Board. */
ctx.cflow2RailCache.s9 = {
  workflow: "improv-worker-v2", status: "running",
  inputs: { goal: "carry the variables", issue: "claunch-parent",
            relation: "stacked", scope: ["src/a"], max_rounds: 5 },
};
const seededInputs = ctx.spawnSameSeed({
  name: "s9", cwd: "C:/repo", issue: "claunch-abc",
});
check("a v2 rail row's start inputs come over as cflow_inputs",
      eq(seededInputs.cflow_inputs,
         { goal: "carry the variables", relation: "stacked",
           scope: ["src/a"], max_rounds: 5 }),
      seededInputs.cflow_inputs);
check("...the issue input does not (the child settles its own)",
      !("issue" in (seededInputs.cflow_inputs || {})), seededInputs.cflow_inputs);

ctx.cflow2RailCache.s11 = { workflow: "improv-worker-v2", status: "running",
                            inputs: null };
const fromRailOnly = ctx.spawnSameSeed({ name: "s11", cwd: "C:/repo" });
check("a v2 run the v1 cache does not see still seeds the workflow",
      fromRailOnly.workflow === "improv-worker-v2"
      && fromRailOnly.workflow_version === 2, fromRailOnly);
check("...a run with no inputs seeds none",
      !("cflow_inputs" in fromRailOnly), fromRailOnly);

/* ---- 2c. syncCflowInputs spends the parked seed ------------------------- */
/* The box is built when the workflow pick's fields are on hand; the seed is
   spent on that build, and only then -- a pick with no v2 fields leaves the
   seed held, and a second build of the same pick does not re-spend it. */
{
  const classList2 = () => {
    const set = new Set();
    return { add: (c) => set.add(c), remove: (c) => set.delete(c),
             contains: (c) => set.has(c),
             toggle: (c, on) => { if (on === undefined ? !set.has(c) : on)
               set.add(c); else set.delete(c); } };
  };
  const sctx = {
    workflowsCache: [{ name: "improv-worker-v2", version: 2,
      inputs: [{ name: "goal", type: "text", default: "" },
               { name: "relation", type: "enum", choices: ["stacked"],
                 default: "stacked" }] }],
    newInputsFor: null, pendingSeedInputs: null,
    newSessionCwd: () => "C:/repo",
    cflowPickEntry: (v, cache) => cache.find((e) => e.name === v) || null,
    cflowInputsLive() {},
    syncCflowForkInputs() {},
    el: (tag, cls, text) => ({ tag, className: cls || "", textContent: text,
                               children: [], appendChild() {} }),
  };
  const forms = [];
  sctx.forms = forms;
  sctx.cflowInputsForm = (box, fields, constraints, seeded) => {
    forms.push({ fields, seeded });
  };
  sctx.swf = { workflow: { value: "improv-worker-v2" } };
  sctx.sbox = { innerHTML: "", hidden: true, classList: classList2(),
                appendChild() {}, querySelector: () => null };
  sctx.$ = (id) => (id === "new-session" ? sctx.swf : sctx.sbox);
  vm.createContext(sctx);
  vm.runInContext(slice("syncCflowInputs")
    + "\nthis.sync = syncCflowInputs;"
    + "\nthis.parked = () => pendingSeedInputs;"
    + "\nthis.formSeeds = () => forms.map((f) => f.seeded);"
    + "\nthis.pick = (v) => { swf.workflow.value = v; };", sctx);

  sctx.pendingSeedInputs = { goal: "g" };
  sctx.sync();
  check("the box is built with the seeded values, and the seed is spent",
        eq(sctx.formSeeds(), [{ goal: "g" }]) && sctx.parked() === null,
        sctx.formSeeds());
  sctx.pendingSeedInputs = { goal: "g2" };
  sctx.sync();
  check("the same pick again does not rebuild -- the seed stays held",
        sctx.formSeeds().length === 1 && eq(sctx.parked(), { goal: "g2" }));
  sctx.pick("");
  sctx.sync();
  check("a pick with no v2 fields builds nothing and holds the seed",
        sctx.formSeeds().length === 1 && eq(sctx.parked(), { goal: "g2" }));
  sctx.pick("improv-worker-v2");
  sctx.sync();
  check("the fields' return spends it", eq(sctx.formSeeds().length, 2)
        && sctx.parked() === null);
}

/* ---- 3. applying it ---------------------------------------------------- */
function select(values) {
  return {
    value: "", disabled: false,
    options: values.map((v) => ({ value: v })),
    appendChild(o) { this.options.push(o); },
  };
}
const attachCalls = [];
const actx = {
  pendingNewMesh: "", newWfPicked: false, newSubroleTicks: new Set(),
  pendingSeedIssue: "", pendingSeedPacks: null, newPackOffer: null,
  newPackOfferFor: null, newPackTicks: new Map(), cwd: "C:/repo", renders: 0,
  pendingSeedInputs: null, newInputsFor: null,
  workspacesCache: [],
  Option: function (label, value) { this.text = label; this.value = value; },
  renderRoleStance() {}, renderSubroles() { actx.renders++; },
  renderPromptPackRow() {}, syncNewWorktree() {}, applySessionCwdChange() {},
  syncBeadsRow() {}, refreshIssueChoices() {},
  newSessionCwd() { return actx.cwd; },
  setOpeningImages: (items) => attachCalls.push(["images", items]),
  setOpeningFiles: (items) => attachCalls.push(["files", items]),
  openingImagesNote: (text) => attachCalls.push(["imagesNote", text]),
  openingFilesNote: (text) => attachCalls.push(["filesNote", text]),
};
vm.createContext(actx);
vm.runInContext(
  [slice("ensureOption"), slice("applySessionModalSeed"), slice("applyPendingPackSeed"),
   slice("newPackDefaults")]
    .join("\n")
  + "\nthis.apply = applySessionModalSeed; this.applyPacks = applyPendingPackSeed;"
  + "\nthis.state = () => ({ pendingNewMesh, newWfPicked, newSubroleTicks,"
  + " pendingSeedPacks, newPackTicks, pendingSeedInputs });"
  + "\nthis.setOffer = (o, f) => { newPackOffer = o; newPackOfferFor = f; };",
  actx);
// The slices read these as bare globals; vm keeps `let`-less names on ctx.
const f = {
  name: { value: "old" }, task: { value: "" },
  mesh: select(["", "mesh-1"]), role: select(["", "worker"]),
  workflow: select(["", "improv-worker-v2", "v2:improv-worker-v2"]),
  cwd: select([]), args: { value: "" }, null_token: { checked: false },
};
actx.apply(f, {
  name: "", mesh: "mesh-1", role: "worker", subroles: ["reviewer"],
  workflow: "improv-worker-v2", workflow_version: 2, task: "t",
  prompt_packs: ["house-style"],
});
let st = actx.state();
check("the mesh row takes the seeded mesh", f.mesh.value === "mesh-1", f.mesh.value);
// Spent, the way syncOnboardPickers spends it: a value left armed is spent
// by the row's own change handler on the NEXT pick, putting the seed's mesh
// back over the one the operator chose (claunch-xlqwq).
check("...and the held value is spent by that write", st.pendingNewMesh === "",
      st.pendingNewMesh);
check("the role row takes the seeded role", f.role.value === "worker");
check("the subroles are the seeded ones, and the row is redrawn",
      eq([...st.newSubroleTicks], ["reviewer"]) && actx.renders === 1);
check("a v2 name a v1 workflow shares is picked by its v2: value",
      f.workflow.value === "v2:improv-worker-v2", f.workflow.value);
check("...as a pick the role's auto-pick must not overwrite", st.newWfPicked === true);
check("the name and the task rows are the seed's", f.name.value === "" && f.task.value === "t");
check("no offer yet: the pack ticks are held", eq(st.pendingSeedPacks, ["house-style"]));

actx.setOffer({ packs: [{ id: "house-style" }, { id: "default-on" }],
                shipped: [{ id: "role-worker" }] }, "C:/other");
actx.applyPacks();
check("an offer for another directory leaves them held",
      eq(actx.state().pendingSeedPacks, ["house-style"]));

actx.setOffer({ packs: [{ id: "house-style" }, { id: "default-on" }],
                shipped: [{ id: "role-worker" }] }, "C:/repo");
actx.applyPacks();
st = actx.state();
check("the offer for the form's directory spends them", st.pendingSeedPacks === null);
check("...ticking exactly the seeded packs and unticking the rest",
      st.newPackTicks.get("house-style") === true
      && st.newPackTicks.get("default-on") === false
      && st.newPackTicks.get("role-worker") === false,
      [...st.newPackTicks]);

const f1 = { ...f, workflow: select(["", "improv-worker"]) };
actx.apply(f1, { workflow: "improv-worker" });
check("a v1 workflow is picked by its bare name", f1.workflow.value === "improv-worker");

/* ---- 3b. the seeded start inputs are parked, not lost (claunch-76iqh) --- */
/* The inputs box is built by syncCflowInputs when the workflow lists arrive,
   so the seed holds the values until a box with fields exists -- the same
   hold the pack ticks use. (This context has no syncCflowInputs: the guard
   skips it, and the park is what is checked here.) */
const f3 = { ...f, workflow: select(["", "improv-worker-v2", "v2:improv-worker-v2"]) };
actx.apply(f3, { workflow: "improv-worker-v2", workflow_version: 2,
                 cflow_inputs: { goal: "g", relation: "stacked" } });
check("a seeded workflow's start inputs are parked for the inputs box",
      eq(actx.state().pendingSeedInputs, { goal: "g", relation: "stacked" }),
      actx.state().pendingSeedInputs);
actx.apply(f3, { workflow: "improv-worker-v2", workflow_version: 2,
                 cflow_inputs: {} });
check("...an empty set parks nothing", actx.state().pendingSeedInputs === null);

/* ---- 3c. the seeded opening attachments (claunch-4g9ek) ----------------- */
/* "Spawn same setup" copies the images and files the session's opening
   carried: openSpawnSame reads them off the daemon's attachment routes and
   puts them on the seed; applySessionModalSeed hands them to the form once,
   the way the context items are put on once. */
attachCalls.length = 0;
const f4 = { ...f, name: { value: "" }, task: { value: "" } };
const seed4 = { opening_images: [{ name: "shot.png" }],
                opening_files: [{ name: "log.txt" }],
                opening_images_note: "1 image(s) of s9's opening could not be copied",
                opening_files_note: "1 file(s) of s9's opening could not be copied" };
actx.apply(f4, seed4);
check("the seed's images and files reach the form",
      eq(attachCalls, [["images", seed4.opening_images],
                       ["files", seed4.opening_files],
                       ["imagesNote", seed4.opening_images_note],
                       ["filesNote", seed4.opening_files_note]]), attachCalls);
actx.apply(f4, seed4);
check("...and the second seed pass does not put them on again",
      attachCalls.length === 4, attachCalls.length);
actx.apply(f4, seed4, { retab: true });
check("...nor does a tab switch", attachCalls.length === 4, attachCalls.length);
attachCalls.length = 0;
actx.apply({ ...f }, { opening_images: [], opening_files: [] });
check("a seed carrying empty lists clears what the form held (claunch-4g9ek review)",
      eq(attachCalls, [["images", []], ["files", []]]), attachCalls);

/* The two setters replace the whole held list (the seed is that opening's,
   not an addition to a draft), and a replaced preview URL is revoked. */
{
  const ictx = {
    openingImages: [{ file: { name: "old.png" }, url: "blob:old" }],
    openingFiles: [{ name: "draft.txt" }],
    OPENING_IMAGES_MAX: 10, OPENING_FILES_MAX: 10, revoked: [],
    URL: { createObjectURL: (f) => `blob:${f.name}`,
           revokeObjectURL: (u) => ictx.revoked.push(u) },
    openingImagesNote() {}, openingFilesNote() {},
    renderOpeningImages() {}, renderOpeningFiles() {},
  };
  vm.createContext(ictx);
  vm.runInContext(slice("setOpeningImages") + "\n" + slice("setOpeningFiles")
    + "\nthis.si = setOpeningImages; this.sf = setOpeningFiles;", ictx);
  ictx.si([{ name: "a.png" }, { file: { name: "b.png" }, url: "blob:kept" }]);
  check("setOpeningImages replaces the held images",
        eq(ictx.openingImages.map((i) => i.file.name), ["a.png", "b.png"])
        && eq(ictx.openingImages.map((i) => i.url), ["blob:a.png", "blob:kept"]),
        ictx.openingImages);
  check("...revoking the preview it replaced",
        eq(ictx.revoked, ["blob:old"]), ictx.revoked);
  ictx.sf([{ name: "x.log" }, null]);
  check("setOpeningFiles replaces the held files, skipping holes",
        eq(ictx.openingFiles.map((x) => x.name), ["x.log"]), ictx.openingFiles);
}

/* ---- the wiring around the modal --------------------------------------- */
check("the offer's arrival applies a held seed",
      (slice("refreshPromptPackOffer").match(/applyPendingPackSeed\(\)/g) || []).length === 2);
check("closing the modal drops a seed that never landed",
      slice("sessionModalClose").includes("pendingSeedPacks = null;"));
check("...and a start-input seed with it",
      slice("sessionModalClose").includes("pendingSeedInputs = null;"));

/* ---- 4. copying the opening's attachments (claunch-4g9ek) ---------------
   The source's images and files are read off the daemon's attachment routes
   and fetched from the very routes the detail panel's thumbnails and
   download links use, so what the form re-uploads is the same bytes. A
   failed download is counted, not invented; an exited session still copies. */
(async () => {
  const first = (list, key) => (Array.isArray(list) && list[0] ? list[0][key] : undefined);
  const docs = {
    "/api/sessions/s9/opening/attachments": {
      images: [{ name: "shot.png", type: "image/png" },
               { name: "lost.png", type: "image/png" }],
      files: [{ id: "a".repeat(20), name: "log.txt", bytes: 3 },
              { id: "b".repeat(20), name: "gone.bin", bytes: 1, missing: true }],
    },
  };
  const asked = [];
  const sctx = {
    File,
    api: async (path) => {
      asked.push(path);
      if (docs[path]) return { ok: true, json: async () => docs[path] };
      if (path === "/api/sessions/s9/opening/images/shot.png") {
        return { ok: true, blob: async () => new Blob(["png"], { type: "image/png" }) };
      }
      if (path === `/api/sessions/s9/opening/files/${"a".repeat(20)}/log.txt`) {
        return { ok: true, blob: async () => new Blob(["log"], { type: "text/plain" }) };
      }
      return { ok: false };
    },
  };
  vm.createContext(sctx);
  vm.runInContext(slice("spawnSameAttachments")
    + "\nthis.f = spawnSameAttachments;", sctx);
  const out = await sctx.f("s9");
  check("the opening's images and files are copied as Files",
        out.images.length === 1 && first(out.images, "name") === "shot.png"
        && first(out.images, "type") === "image/png"
        && out.files.length === 1 && first(out.files, "name") === "log.txt", out);
  check("...an unreadable image and a file no longer on disk are counted, not copied",
        out.images_skipped === 1 && out.files_skipped === 1, out);
  check("...read from this session's own opening routes",
        asked[0] === "/api/sessions/s9/opening/attachments"
        && asked.includes("/api/sessions/s9/opening/images/shot.png")
        && asked.includes(`/api/sessions/s9/opening/files/${"a".repeat(20)}/log.txt`),
        asked);
  asked.length = 0;
  const none = await sctx.f("");
  check("no session name asks nothing and copies nothing",
        none.images.length === 0 && none.files.length === 0 && asked.length === 0);

  /* openSpawnSame puts them on the seed before the box opens. */
  const made = [], readFor = [], rowFor = [];
  const octx = {
    spawnSameSeed: (s, railRow) => ({ name: "", task: s.task, railRow }),
    // The rail row is read on the press (claunch-1e560): the poll's answer
    // leaves an ended session with nothing open out.
    spawnSameRailRow: async (name) => {
      rowFor.push(name);
      return name === "s8" ? { workflow: "w8" } : null;
    },
    spawnSameAttachments: async (name) => {
      readFor.push(name);
      if (name === "bare") {
        return { images: [], files: [], images_skipped: 0, files_skipped: 0 };
      }
      return { images: [{ name: "i.png" }], files: [{ name: "f.txt" }],
               images_skipped: 1, files_skipped: 0 };
    },
    spawnSameRoot: (cwd) => String(cwd || "")
      .replace(/[\\/]\.claude[\\/]worktrees[\\/][^\\/]+[\\/]?$/, ""),
    openSessionModal: async (opts) => made.push(opts),
  };
  vm.createContext(octx);
  vm.runInContext("let openingReadDepth = 0;\n" + slice("openingReads") + "\n" + slice("openSpawnSame") + "\nthis.f = openSpawnSame;", octx);
  await octx.f({ name: "s9", status: "busy", cwd: "C:/repo", task: "t" });
  const opts = made[0] || {};
  const seeded = opts.seed || {};
  check("openSpawnSame puts the copied attachments on the seed",
        first(seeded.opening_images, "name") === "i.png"
        && first(seeded.opening_files, "name") === "f.txt", seeded);
  check("...and says how many did not come over",
        /1 image/.test(seeded.opening_images_note || ""), seeded);
  check("...reading them for the session it copies", readFor[0] === "s9", readFor);
  made.length = 0;
  await octx.f({ name: "s8", status: "exited",
                 cwd: "C:/repo/.claude/worktrees/x", task: "t" });
  check("an exited session opens the New session tab with the same seed",
        made[0].tab === "new"
        && first((made[0].seed || {}).opening_files, "name") === "f.txt", made[0]);
  check("...seeded from the rail row read for it (claunch-1e560)",
        eq(rowFor, ["s9", "s8"]) && ((made[0].seed || {}).railRow || {}).workflow === "w8",
        rowFor);

  /* spawnSameRailRow: the poll's cached row when there is one, else one
     narrowed request for the session's row (claunch-1e560). A cached row
     that is the poll's pointer -- an ended session's four words, no body
     (claunch-dkqvr) -- is not a row: it is asked for like a missing one. */
  const railAsked = [];
  const rctx = {
    cflow2RailCache: {
      live: { workflow: "cached" },
      ended: { scope: "ended", status: "waiting_approval",
               session_status: "exited", session_category: "killed" },
    },
    encodeURIComponent,
    decodeURIComponent,
    api: async (path) => {
      railAsked.push(path);
      const name = decodeURIComponent(path.split("session=")[1] || "");
      return { ok: true, json: async () => ({ rows: { [name]: { workflow: "w" } } }) };
    },
  };
  vm.createContext(rctx);
  vm.runInContext(slice("railRowIsPointer") + "\n" + slice("spawnSameRailRow")
    + "\nthis.f = spawnSameRailRow;", rctx);
  check("spawnSameRailRow serves a cached row without asking",
        ((await rctx.f("live")) || {}).workflow === "cached" && railAsked.length === 0,
        railAsked);
  check("a cached pointer is asked for, not seeded from",
        ((await rctx.f("ended")) || {}).workflow === "w"
        && eq(railAsked, ["/api/cflow2/rail?include=all&session=ended"]), railAsked);
  railAsked.length = 0;
  check("...and asks include=all for one session the poll leaves out",
        ((await rctx.f("old one")) || {}).workflow === "w"
        && eq(railAsked, ["/api/cflow2/rail?include=all&session=old%20one"]), railAsked);
  // An opening with no attachments still answers: both keys ride the seed as
  // empty lists, so the form clears instead of keeping the last session's
  // (claunch-4g9ek review).
  made.length = 0;
  await octx.f({ name: "bare", status: "busy", cwd: "C:/repo", task: "t" });
  const bareSeed = (made[0] || {}).seed || {};
  check("an opening with no attachments still carries both keys, as empty lists",
        Array.isArray(bareSeed.opening_images) && bareSeed.opening_images.length === 0
        && Array.isArray(bareSeed.opening_files) && bareSeed.opening_files.length === 0,
        bareSeed);
  check("...and no 'could not be copied' note",
        !bareSeed.opening_images_note && !bareSeed.opening_files_note, bareSeed);

  /* ---- 4b. the bytes come over a transport that can carry them (claunch-swlri)
     The copy above stubbed `api` with whatever shape the caller wanted, so it
     passed while the browser did not: `api(path)` sends a read through the
     batch/control-socket path, whose answers are built by `batchResponse` and
     `batchKeptResponse` -- `json` and `text` only, no `blob`. `resp.blob()`
     threw, the catch counted the attachment as skipped, and the opening's
     images never reached the form.

     So this models the two transports the way the page really builds them: a
     batched read is `batchResponse`'s own object (taken from app.js, not a
     copy of it), and only a direct read (`noBatch`) is a fetch Response with
     bytes. A copy that asks the batch path must fail here. */
  {
    const model = {};
    vm.createContext(model);
    vm.runInContext(slice("batchResponse") + "\nthis.batch = batchResponse;", model);
    const PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47]);
    const askedWith = [];
    const tctx = {
      File, Blob,
      api: async (path, opts) => {
        askedWith.push([path, !!(opts && opts.noBatch)]);
        if (path === "/api/sessions/s9/opening/attachments") {
          return {
            ok: true,
            json: async () => ({
              images: [{ name: "shot.png", type: "image/png" }],
              files: [{ id: "a".repeat(20), name: "log.txt", bytes: 3 }],
            }),
          };
        }
        // The batch route answers a binary route with no body: its payload is
        // null, and `batchResponse` gives an object without `blob`. That is
        // exactly what the page held while the copy silently failed.
        if (!(opts && opts.noBatch)) return model.batch(null, true, 200);
        const image = path.includes("/opening/images/");
        return new Response(new Blob([image ? PNG : Buffer.from("log")],
                                     { type: image ? "image/png" : "text/plain" }),
                            { status: 200 });
      },
    };
    vm.createContext(tctx);
    vm.runInContext(slice("spawnSameAttachments")
      + "\nthis.f = spawnSameAttachments;", tctx);
    const got = await tctx.f("s9");
    check("over the real transports the image is copied and not counted as skipped",
          got.images.length === 1 && first(got.images, "name") === "shot.png"
          && got.images_skipped === 0, got);
    check("...and so is the uploaded file",
          got.files.length === 1 && first(got.files, "name") === "log.txt"
          && got.files_skipped === 0, got);
    check("...both bytes read directly, off the batch transport that cannot carry them",
          askedWith.filter(([, direct]) => direct).length === 2, askedWith);
  }

  if (failures) {
    console.log(`spawnsame_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("spawnsame_check: all ok");
})().catch((err) => {
  console.log(`FAIL spawnsame_check threw — ${err && err.stack ? err.stack : err}`);
  process.exit(1);
});
