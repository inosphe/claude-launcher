/* Model tiers card management (claunch-jih5f.1).

   The card rewrites the whole block from its local copy and PUTs it, so each
   management action is a transformation of that copy. What is checked here is
   the copy each action leaves for the save, and the rows the card draws from
   the server's diagnostics:

     - rename moves the active pointer's key with the tier (the server's clean
       step drops a key no tier has, which would reset the tier to entry 1),
       refuses a bad or taken id, and warns when the tier is referenced;
     - delete removes the tier and its active key, keeps the last tier, warns
       when referenced;
     - duplicate inserts a copy after the source under a free `<id>-copy` id
       that still fits 32 characters, with the active pointer copied;
     - moving an entry keeps the active pointer on the entry it pointed at;
       moving a tier reorders the list;
     - an entry the server marks invalid is drawn with its reason, a valid one
       with the model it resolves to;
     - a model list the server sent empty disables the Model select and says
       why (claunch-fsda8); a list it never sent falls back to the presets;
     - references are listed under the tier, and references to a missing tier
       are listed on the card. */
// Settings renderers call tx(); load the catalog with English chosen (claunch-2ybw3.13).
require("./i18n_en.cjs");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const src = fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher",
  "web", "static", "app.js"), "utf8");

function slice(name) {
  let start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  if (src.slice(start - 6, start) === "async ") start -= 6;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function node(tag) {
  return {
    tagName: String(tag).toUpperCase(), className: "", textContent: "",
    children: [], attrs: {}, handlers: {}, disabled: false, value: "",
    checked: false, type: "", title: "", placeholder: "", name: "", readOnly: false,
    append(...kids) { for (const k of kids) this.children.push(k); },
    appendChild(k) { this.children.push(k); return k; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    addEventListener(ev, fn) { (this.handlers[ev] = this.handlers[ev] || []).push(fn); },
  };
}

const FUNCS = [
  "el", "modelTierEntrySelect", "modelTiersEntryModelChoices", "modelTiersModelListEmpty",
  "modelTiersEntryHarnessChoices", "modelTiersMoveEntry", "modelTiersMoveTier",
  "modelTiersRefsFor", "modelTiersRefLabel", "modelTiersRefWarning", "modelTiersIdError",
  "modelTiersStartRename", "modelTiersCancelRename", "modelTiersCommitRename",
  "modelTiersDeleteTier", "modelTiersCopyId", "modelTiersDuplicateTier",
  "modelTiersEntryInfo", "modelTierSmallButton", "modelTierSection",
  "modelTiersYamlPanel", "modelTiersToggleYaml", "modelTiersImportYaml", "modelTiersCard",
];

/* A fresh context per scenario: the block, the confirm answer, and a record
   of saves (a save snapshots the block it would PUT). */
function fresh(overrides = {}) {
  const ctx = vm.createContext({ tx: globalThis.tx,
    document: { createElement: (t) => node(t) },
    Option: function Option(text, value) {
      const o = node("option"); o.textContent = text; o.value = value; return o;
    },
    saves: [], asked: [], answer: true, renders: 0,
    MODEL_TIER_ID_RE: /^[a-z0-9][a-z0-9-]{0,31}$/,
    modelTiersTierDraft: "", modelTiersAddError: "",
    modelTiersRename: { id: "", draft: "", error: "" },
    modelTiersRenames: {},
    modelTiersYaml: { mode: "", draft: "", error: "" },
    modelTiers: Object.assign({
      block: {
        version: 1,
        tiers: [
          { id: "economy", entries: [{ profile: "a" }, { profile: "b", model: "small" },
                                     { profile: "c" }] },
          { id: "heavy", entries: [{ profile: "a", model: "large" }] },
        ],
        active: { economy: 1, heavy: 0 },
      },
      profiles: ["a", "b", "c"],
      harnesses: { a: ["claude"], b: ["claude"], c: ["codex"] },
      models: { a: ["default", "small", "large"], b: ["default", "small"] },
      models_by_harness: {
        a: { "": ["default", "small", "large"], claude: ["default", "small", "large"] },
        b: { "": ["default", "small"], claude: ["default", "small"] },
        c: { "": [], codex: [] },  // listed, and empty
      },
      presets: ["default", "small", "large"],
      max_tiers: 5, loaded: true, error: "", busy: false,
      diagnostics: {
        economy: [
          { valid: true, error: "", harness: "claude", model: "default",
            resolved: { model: "ds4", source: "provider" } },
          { valid: false, error: "entry 2: no profile named 'b'", harness: "", model: "",
            resolved: null },
          { valid: true, error: "", harness: "codex", model: "default",
            resolved: { model: null, source: "harness-default" } },
        ],
        heavy: [{ valid: true, error: "", harness: "claude", model: "large",
                  resolved: { model: "opus", source: "alias" } }],
      },
      references: {
        heavy: [{ kind: "fleet-preset", name: "big", where: "lead", label: "리드" }],
        gone: [{ kind: "fleet-preset", name: "old", where: "w", label: "" }],
      },
      yaml: "model_tiers:\n  version: 1\n",
    }, overrides),
  });
  vm.runInContext(FUNCS.map(slice).join("\n") + `
    function saveModelTiers() { saves.push(JSON.parse(JSON.stringify(modelTiers.block))); }
    function renderWorkspaces() { renders++; }
    function confirm(msg) { asked.push(msg); return answer; }
    var apiCalls = [], apiReply = null;
    async function api(url, opts) { apiCalls.push([url, opts]); return apiReply; }
    function takeModelTiers(data) { modelTiers.block = data.block; modelTiers.yaml = data.yaml; }
  `, ctx);
  return ctx;
}
const run = (ctx, code) => vm.runInContext(code, ctx);
// Re-read in this realm: arrays built inside the context fail deepStrictEqual.
const host = (v) => JSON.parse(JSON.stringify(v));
const last = (ctx) => host(ctx.saves[ctx.saves.length - 1]);

/* ---- ① rename --------------------------------------------------------- */
{
  const ctx = fresh();
  run(ctx, `modelTiersStartRename(modelTiers.block.tiers[0]);
            modelTiersRename.draft = "cheap";
            modelTiersCommitRename(modelTiers.block.tiers[0]);`);
  const saved = last(ctx);
  assert.deepEqual(saved.tiers.map((t) => t.id), ["cheap", "heavy"]);
  assert.deepEqual(JSON.parse(JSON.stringify(saved.active)), { heavy: 0, cheap: 1 },
    "the active key moves with the tier; left behind, the server would drop it");
  assert.equal(ctx.asked.length, 0, "an unreferenced tier renames without a question");
  assert.equal(run(ctx, "modelTiersRename.id"), "", "rename mode ends on save");
  // The save carries the move, so inheriting routing slots follow it
  // (claunch-cvife.1); a second rename of the same tier is one move.
  assert.deepEqual(host(run(ctx, "modelTiersRenames")), { economy: "cheap" });
  run(ctx, `modelTiersStartRename(modelTiers.block.tiers[0]);
            modelTiersRename.draft = "cheaper";
            modelTiersCommitRename(modelTiers.block.tiers[0]);`);
  assert.deepEqual(host(run(ctx, "modelTiersRenames")), { economy: "cheaper" });
}
{
  // A tier a routing slot inherits: the slot follows a rename; a delete
  // leaves it resolving to nothing (claunch-cvife.1).
  const ctx = fresh({ references: {
    heavy: [{ kind: "slot", name: "improv-worker-v2/delegate", where: "rotation",
              label: "improv-worker-v2/delegate" }],
  } });
  run(ctx, `modelTiersStartRename(modelTiers.block.tiers[1]);
            modelTiersRename.draft = "big";
            modelTiersCommitRename(modelTiers.block.tiers[1]);`);
  assert.match(ctx.asked[0], /routing slot improv-worker-v2\/delegate \(rotation\) inherits 'heavy' and will follow the rename/);
  assert.doesNotMatch(ctx.asked[0], /will not follow/);
  const del = fresh({ references: ctx.modelTiers.references });
  run(del, "modelTiersDeleteTier(modelTiers.block.tiers[1])");
  assert.match(del.asked[0], /resolves to nothing/);
}
{
  const ctx = fresh();
  for (const [draft, reason] of [["Bad Id", /must match/], ["heavy", /already exists/]]) {
    run(ctx, `modelTiersStartRename(modelTiers.block.tiers[0]);
              modelTiersRename.draft = ${JSON.stringify(draft)};
              modelTiersCommitRename(modelTiers.block.tiers[0]);`);
    assert.match(run(ctx, "modelTiersRename.error"), reason);
  }
  assert.equal(ctx.saves.length, 0, "a refused id saves nothing");
  // The refusal is drawn under the tier head while renaming.
  const section = run(ctx, "modelTierSection(modelTiers.block.tiers[0], 0)");
  assert.ok(section.children.some((c) => c.className === "error model-tier-rename-error"));
  assert.equal(section.children[0].children[0].className, "model-tier-rename",
    "the name is an input while renaming");
}
{
  // A referenced tier asks first; "no" keeps everything as it was.
  const ctx = fresh();
  ctx.answer = false;
  run(ctx, `modelTiersStartRename(modelTiers.block.tiers[1]);
            modelTiersRename.draft = "big";
            modelTiersCommitRename(modelTiers.block.tiers[1]);`);
  assert.equal(ctx.saves.length, 0);
  assert.match(ctx.asked[0], /fleet preset big › 리드/);
  assert.match(ctx.asked[0], /will not follow the rename/);
  assert.equal(run(ctx, "modelTiers.block.tiers[1].id"), "heavy");
}

/* ---- ② delete --------------------------------------------------------- */
{
  const ctx = fresh();
  run(ctx, "modelTiersDeleteTier(modelTiers.block.tiers[1])");
  assert.match(ctx.asked[0], /used by fleet preset big/, "a referenced delete warns");
  const saved = last(ctx);
  assert.deepEqual(saved.tiers.map((t) => t.id), ["economy"]);
  assert.deepEqual(JSON.parse(JSON.stringify(saved.active)), { economy: 1 },
    "the deleted tier's active key goes with it");
  // The last tier stays: the server requires one.
  run(ctx, "modelTiersDeleteTier(modelTiers.block.tiers[0])");
  assert.equal(ctx.saves.length, 1);
  assert.match(run(ctx, "modelTiers.error"), /last tier/);
}

/* ---- ③ order ---------------------------------------------------------- */
{
  const ctx = fresh();  // economy active = 1 (profile b)
  run(ctx, "modelTiersMoveEntry(modelTiers.block.tiers[0], 1, -1)");
  let saved = last(ctx);
  assert.deepEqual(saved.tiers[0].entries.map((e) => e.profile), ["b", "a", "c"]);
  assert.equal(saved.active.economy, 0, "the active pointer follows the moved entry");
  run(ctx, "modelTiersMoveEntry(modelTiers.block.tiers[0], 1, 1)");
  saved = last(ctx);
  assert.deepEqual(saved.tiers[0].entries.map((e) => e.profile), ["b", "c", "a"]);
  assert.equal(saved.active.economy, 0, "moving other entries leaves it on b");
  run(ctx, "modelTiersMoveEntry(modelTiers.block.tiers[0], 2, -1)");
  saved = last(ctx);
  assert.deepEqual(saved.tiers[0].entries.map((e) => e.profile), ["b", "a", "c"]);
  // Swapping with the active entry moves the pointer to its new place.
  run(ctx, "modelTiersMoveEntry(modelTiers.block.tiers[0], 1, -1)");
  saved = last(ctx);
  assert.deepEqual(saved.tiers[0].entries.map((e) => e.profile), ["a", "b", "c"]);
  assert.equal(saved.active.economy, 1);
  const n = ctx.saves.length;
  assert.equal(run(ctx, "modelTiersMoveEntry(modelTiers.block.tiers[0], 0, -1)"), false);
  assert.equal(run(ctx, "modelTiersMoveEntry(modelTiers.block.tiers[0], 2, 1)"), false);
  assert.equal(ctx.saves.length, n, "a move off either end saves nothing");
  run(ctx, "modelTiersMoveTier(1, -1)");
  assert.deepEqual(last(ctx).tiers.map((t) => t.id), ["heavy", "economy"]);
  assert.equal(run(ctx, "modelTiersMoveTier(0, -1)"), false);
}

/* ---- ⑧ duplicate ------------------------------------------------------ */
{
  const ctx = fresh();
  run(ctx, "modelTiersDuplicateTier(modelTiers.block.tiers[0])");
  let saved = last(ctx);
  assert.deepEqual(saved.tiers.map((t) => t.id), ["economy", "economy-copy", "heavy"],
    "the copy lands right after its source");
  assert.deepEqual(saved.tiers[1].entries, saved.tiers[0].entries);
  assert.equal(saved.active["economy-copy"], 1, "the copy keeps the active entry");
  run(ctx, "modelTiers.block.tiers[1].entries[0].profile = 'c'");
  assert.equal(run(ctx, "modelTiers.block.tiers[0].entries[0].profile"), "a",
    "the copy's entries are its own objects");
  run(ctx, "modelTiersDuplicateTier(modelTiers.block.tiers[0])");
  assert.equal(last(ctx).tiers[1].id, "economy-copy-2");
  // A long id is shortened so the copy still matches the id rule.
  const long = "a".repeat(30) + "-b";
  run(ctx, `modelTiers.block.tiers.push({ id: ${JSON.stringify(long)}, entries: [{ profile: "a" }] })`);
  const copy = run(ctx, `modelTiersCopyId(${JSON.stringify(long)})`);
  assert.ok(/^[a-z0-9][a-z0-9-]{0,31}$/.test(copy) && copy.endsWith("-copy"), copy);
  // Five tiers now: duplicating is refused with the reason.
  const n = ctx.saves.length;
  run(ctx, "modelTiersDuplicateTier(modelTiers.block.tiers[0])");
  assert.equal(ctx.saves.length, n);
  assert.match(run(ctx, "modelTiers.error"), /at most 5 tiers/);
}

/* ---- ④⑤⑥⑦ the drawn card --------------------------------------------- */
function walk(n, out = []) { out.push(n); for (const c of n.children || []) walk(c, out); return out; }
{
  const ctx = fresh();
  const card = run(ctx, "modelTiersCard()");
  const all = walk(card);
  const economy = card.children.filter((c) => c.className === "model-tier")[0];
  const rows = economy.children.filter((c) => c.className === "model-tier-row");
  assert.equal(rows.length, 3);
  // ④ the invalid entry is marked and its reason drawn; the others are not.
  assert.equal(rows[1].attrs["data-invalid"], "true");
  assert.equal(rows[0].attrs["data-invalid"], undefined);
  const errors = economy.children.filter((c) => c.className === "model-tier-entry-error");
  assert.deepEqual(errors.map((e) => e.textContent), ["Invalid: entry 2: no profile named 'b'"]);
  // Its controls stay usable: the reason is to fix or delete it.
  assert.equal(rows[1].children[1].disabled, false);
  assert.equal(rows[1].children[4].children[2].disabled, false);
  // ⑥ valid entries say what they launch with.
  const resolved = all.filter((c) => c.className === "model-tier-entry-resolved")
    .map((c) => c.textContent);
  assert.deepEqual(resolved, [
    "Launches claude with ds4 (provider models)",
    "Launches codex with the harness default model",
    "Launches claude with opus (Claude Code alias)",
  ]);
  // ⑤ profile c's list was sent empty: Model is disabled and the row says why.
  const cModel = rows[2].children[3];
  assert.equal(cModel.disabled, true);
  assert.equal(cModel.children.length, 1, "only the (default) option");
  const why = economy.children.filter((c) => c.className === "wf-note model-tier-entry-nomodels");
  assert.equal(why.length, 1);
  assert.match(why[0].textContent, /no models for profile c/);
  assert.equal(rows[0].children[3].disabled, false);
  // ⑦ references under the tier, and references to a missing tier on the card.
  const heavy = card.children.filter((c) => c.className === "model-tier")[1];
  const refs = heavy.children.filter((c) => c.className === "wf-note model-tier-refs");
  assert.deepEqual(refs.map((r) => r.textContent), ["Used by: fleet preset big › 리드"]);
  assert.equal(economy.children.filter((c) => c.className === "wf-note model-tier-refs").length, 0);
  const dangling = card.children.filter((c) => c.className === "wf-note model-tier-dangling");
  assert.equal(dangling.length, 1);
  assert.match(dangling[0].textContent, /gone \(fleet preset old › w\)/);
  // The head tools: move buttons disabled at the ends.
  const tools = (sec) => sec.children[0].children.find((c) => c.className === "model-tier-tools").children;
  assert.deepEqual(tools(economy).map((b) => b.textContent),
    ["↑", "↓", "Rename", "Duplicate", "Delete tier"]);
  assert.equal(tools(economy)[0].disabled, true);
  assert.equal(tools(heavy)[1].disabled, true);
  for (const b of tools(economy)) assert.ok(b.attrs["aria-label"], `${b.textContent} has a name`);
  // An entry whose diagnosis has not arrived (unsaved edit) draws no info line.
  ctx.modelTiers.diagnostics = {};
  const bare = run(ctx, "modelTierSection(modelTiers.block.tiers[0], 0)");
  assert.equal(walk(bare).filter((c) => /model-tier-entry-(error|resolved)/.test(c.className)).length, 0);
}
{
  // A profile the server never listed falls back to the presets (not empty).
  const ctx = fresh();
  assert.deepEqual(Array.from(run(ctx, "modelTiersEntryModelChoices('ghost', '')")),
    ["default", "small", "large"]);
  assert.equal(run(ctx, "modelTiersModelListEmpty('ghost', '')"), false);
  assert.equal(run(ctx, "modelTiersModelListEmpty('c', '')"), true);
}

/* ---- ⑧ the YAML panel -------------------------------------------------- */
{
  const ctx = fresh();
  let panel = run(ctx, "modelTiersYamlPanel()");
  assert.deepEqual(panel.children[0].children.map((b) => b.textContent),
    ["Export YAML", "Import YAML"]);
  assert.equal(panel.children.length, 1, "closed until asked");
  run(ctx, "modelTiersYaml.mode = 'export'");
  panel = run(ctx, "modelTiersYamlPanel()");
  const area = panel.children.find((c) => c.tagName === "TEXTAREA");
  assert.equal(area.readOnly, true);
  assert.equal(area.value, "model_tiers:\n  version: 1\n");
  run(ctx, "modelTiersYaml.mode = 'import'; modelTiersYaml.error = 'tier \\'t\\' entry 1: no profile'");
  panel = run(ctx, "modelTiersYamlPanel()");
  const input = panel.children.find((c) => c.tagName === "TEXTAREA");
  assert.equal(input.readOnly, false);
  assert.ok(panel.children.some((c) => c.textContent === "Import"));
  assert.ok(panel.children.some((c) => c.className === "error" && /entry 1/.test(c.textContent)),
    "the server's refusal is shown under the import");
  assert.ok(!/\bapprove\b/.test(panel.children.find((c) => c.textContent === "Import").className),
    "Import is not a second primary button");
}

/* ---- ⑧ import goes to the YAML endpoint; a refusal keeps the draft ------ */
(async () => {
  const ctx = fresh();
  run(ctx, `modelTiersYaml = { mode: "import", draft: "tiers: []", error: "" };
            apiReply = { ok: false, status: 400,
                         json: async () => ({ error: "at least one tier is required" }) };`);
  await run(ctx, "modelTiersImportYaml()");
  const [url, opts] = run(ctx, "apiCalls[0]");
  assert.equal(url, "/api/model-tiers/yaml");
  assert.equal(opts.method, "PUT");
  assert.deepEqual(JSON.parse(opts.body), { yaml: "tiers: []" });
  assert.match(ctx.asked[0], /replaces every tier/, "an import asks first");
  assert.equal(run(ctx, "modelTiersYaml.error"), "Error: at least one tier is required");
  assert.equal(run(ctx, "modelTiersYaml.draft"), "tiers: []", "the draft survives a refusal");
  assert.equal(run(ctx, "modelTiers.busy"), false);
  run(ctx, `apiReply = { ok: true, status: 200, json: async () => ({
              block: { version: 1, tiers: [{ id: "x", entries: [{ profile: "a" }] }], active: {} },
              yaml: "model_tiers: x" }) };`);
  await run(ctx, "modelTiersImportYaml()");
  assert.deepEqual(host(run(ctx, "modelTiers.block.tiers.map((t) => t.id)")), ["x"]);
  assert.equal(run(ctx, "modelTiersYaml.mode"), "", "the panel closes on success");
  // An empty draft is refused here, with no request.
  run(ctx, `modelTiersYaml = { mode: "import", draft: "  ", error: "" }; apiCalls.length = 0;`);
  await run(ctx, "modelTiersImportYaml()");
  assert.equal(run(ctx, "apiCalls.length"), 0);
  assert.match(run(ctx, "modelTiersYaml.error"), /paste/);
  console.log("model tiers card management passed");
})().catch((err) => { console.error(err); process.exit(1); });
