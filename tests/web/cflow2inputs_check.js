/* The v2 start-inputs form (docs/cflow-v2.md 2.6), run against the real
   functions from app.js: what the box sends as `cflow_inputs`, the
   per-field marks a 400's `errors` puts on it, and the run view's helpers
   for undecided probes. A stub DOM carries only what those functions read. */
const fs = require("fs");
const path = require("path");
const assert = require("assert");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function classList() {
  const set = new Set();
  return { set, add: (c) => set.add(c), remove: (c) => set.delete(c),
           contains: (c) => set.has(c),
           toggle: (c, on) => { if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c); } };
}
function node(sel, props) { return { sel, classList: classList(), ...props }; }
function row(name, type, parts) {
  const r = node(".cf2-input", { dataset: { input: name, type } });
  const err = node(".cf2-input-error", { textContent: "" });
  r.querySelector = (q) => (q === ".cf2-input-error" ? err : parts.value || null);
  r.querySelectorAll = (q) => (q === ".cf2-input-row" ? parts.rows || [] : []);
  r.err = err;
  return r;
}
function listRow(text, probe) {
  return { querySelector: (q) => (q === ".cf2-input-text" ? { value: text }
    : q === ".cf2-input-probe" && probe !== undefined ? { value: probe } : null) };
}

const ctx = {};
new Function("ctx",
  `const CFLOW_INPUT_CHECK_TYPES = ["invariants", "acceptance"];
   ${slice("cflowInputsValues")} ${slice("cflowInputsErrors")}
   ${slice("cflow2UndecidedCounts")} ${slice("cflow2Undecidable")}
   ${slice("cflowGhVerdict")}
   ${slice("cflowOptionsFill")} ${slice("cflowOptionsNote")} ${slice("cflowInputsOptions")}
   Object.assign(ctx, { cflowInputsValues, cflowInputsErrors,
                        cflow2UndecidedCounts, cflow2Undecidable, cflowGhVerdict,
                        cflowOptionsFill, cflowOptionsNote, cflowInputsOptions });`)(ctx);

const rows = [
  row("goal", "text", { value: { value: "ship it" } }),
  row("issue", "string", { value: { value: "  " } }),
  row("rounds", "int", { value: { value: "3" } }),
  row("dry", "bool", { value: { checked: true } }),
  row("scope", "list", { rows: [listRow("src/a"), listRow(""), listRow("src/b")] }),
  row("invariants", "invariants", { rows: [listRow("master unmoved", "git diff --quiet master"),
                                           listRow("", ""), listRow("no deps", "")] }),
  row("acceptance", "acceptance", { rows: [listRow("", "")] }),
];
const box = { querySelectorAll: (q) => (q === ".cf2-input" ? rows : []) };
assert.deepStrictEqual(ctx.cflowInputsValues(box), {
  goal: "ship it", rounds: 3, dry: true, scope: ["src/a", "src/b"],
  invariants: [{ text: "master unmoved", probe: "git diff --quiet master" },
               { text: "no deps", probe: null }],
});

assert.strictEqual(ctx.cflowInputsErrors(box, { goal: "Goal is required" }), true);
assert.ok(rows[0].classList.contains("invalid"));
assert.strictEqual(rows[0].err.textContent, "Goal is required");
assert.ok(!rows[1].classList.contains("invalid"));
assert.strictEqual(ctx.cflowInputsErrors(box, {}), false);
assert.ok(!rows[0].classList.contains("invalid"));

const journal = [
  { event: "probe_undecided", instance: "w@4", count: 1 },
  { event: "probe_undecided", instance: "w@4", count: 2 },
  { event: "left", node: "cut-wait", outcome: "undecidable" },
  { event: "left", node: "x", outcome: "ok" },
];
assert.deepStrictEqual(ctx.cflow2UndecidedCounts(journal), { "w@4": 2 });
assert.deepStrictEqual(ctx.cflow2Undecidable(journal).map((e) => e.node), ["cut-wait"]);
// options: comboboxes (claunch-iq1xc) -- a stub datalist and document
function datalist() {
  const l = { children: [] };
  Object.defineProperty(l, "firstChild", { get: () => l.children[0] || null });
  l.appendChild = (c) => { l.children.push(c); return c; };
  l.removeChild = (c) => { l.children.splice(l.children.indexOf(c), 1); };
  return l;
}
global.document = { createElement: () => ({ value: "" }) };
const dl = datalist();
assert.strictEqual(ctx.cflowOptionsFill(dl, ["work", "cheap"]), true);
assert.deepStrictEqual(dl.children.map((c) => c.value), ["work", "cheap"]);
assert.strictEqual(ctx.cflowOptionsFill(dl, ["work", "cheap"]), false);  // unchanged: no redraw
assert.strictEqual(ctx.cflowOptionsFill(dl, null), true);
assert.deepStrictEqual(dl.children, []);

assert.strictEqual(ctx.cflowOptionsNote({ from: "harnesses", profile: "work",
                                          items: ["claude", "codex"] }),
                   "harnesses of profile work: claude, codex");
assert.match(ctx.cflowOptionsNote({ from: "models", profile: "ghost", items: null }),
             /no models list of profile ghost; the value is not checked/);
assert.match(ctx.cflowOptionsNote({ from: "harnesses", profile: null, items: null }),
             /does not know/);

const hdl = datalist(), note = { textContent: "" };
const optRow = { dataset: { input: "rh" },
                 querySelector: (q) => (q === "datalist" ? hdl
                   : q === ".cf2-input-options" ? note : null) };
const plainRow = { dataset: { input: "goal" }, querySelector: () => null };
ctx.cflowInputsOptions({ querySelectorAll: () => [plainRow, optRow] },
                       { rh: { from: "harnesses", profile: "cheap", items: ["claude"] } });
assert.deepStrictEqual(hdl.children.map((c) => c.value), ["claude"]);
assert.strictEqual(note.textContent, "harnesses of profile cheap: claude");
console.log("cflow2inputs_check: ok");

// The gh readiness line under an input declared `precheck: gh`
// (claunch-yq80p.5): ok only when gh is installed and signed in to every
// host the directory pushes to; otherwise the guide's commands come along.
{
  const v = ctx.cflowGhVerdict;
  assert.strictEqual(v(null).ok, false);
  const missing = v({ client: { installed: false }, guide: [{ run: "sudo apt install gh" }] });
  assert.strictEqual(missing.ok, false);
  assert.match(missing.text, /not installed/);
  assert.deepStrictEqual(missing.guide.map((g) => g.run), ["sudo apt install gh"]);
  const noRemote = v({ client: { installed: true, version: "2.60" }, hosts: [] });
  assert.strictEqual(noRemote.ok, false);
  assert.match(noRemote.text, /no GitHub remote/);
  const out = v({ client: { installed: true, version: "2.60" },
                  hosts: [{ host: "ghe.example", authenticated: false }],
                  guide: [{ run: "gh auth login --hostname ghe.example" }] });
  assert.strictEqual(out.ok, false);
  assert.match(out.text, /not signed in to ghe\.example/);
  const ok = v({ client: { installed: true, version: "2.60" },
                 hosts: [{ host: "ghe.example", authenticated: true, account: "me" }],
                 guide: [{ run: "git -C /r/alpha config claunch.pr.remote origin" }] });
  assert.strictEqual(ok.ok, true);
  assert.match(ok.text, /signed in to ghe\.example as me/);
  assert.deepStrictEqual(ok.guide, []);
}


// The form builder with a seeded value (claunch-76iqh): "Spawn same setup"
// hands the parent run's start inputs over, and each field is drawn with the
// seeded value standing in for the schema default — for the operator to
// edit, with a value outside an enum's choices kept visible.
{
  function classList2() {
    const set = new Set();
    return { add: (c) => set.add(c), remove: (c) => set.delete(c),
             contains: (c) => set.has(c),
             toggle: (c, on) => { if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c); } };
  }
  function byClass(root, q) {
    const cls = q.replace(/^\./, "");
    const out = [];
    const walk = (n) => {
      for (const c of n.children || []) {
        if ((c.className || "").split(/\s+/).includes(cls)) out.push(c);
        walk(c);
      }
    };
    return (walk(root), out);
  }
  function elem(tag) {
    const e = {
      tag, children: [], dataset: {}, className: "", textContent: "",
      value: "", checked: false, type: "", rows: 0, placeholder: "", title: "",
      options: [],
      appendChild(c) { e.children.push(c); return c; },
      append(...cs) { for (const c of cs) e.children.push(c); },
      insertBefore(c, ref) {
        const i = e.children.indexOf(ref);
        if (i < 0) e.children.push(c); else e.children.splice(i, 0, c);
        return c;
      },
      addEventListener() {},
      // The help toggle carries its state in aria-expanded (cflowInputHelpToggle);
      // the stub only has to accept the write.
      setAttribute() {},
      querySelector(q) { return byClass(e, q)[0] || null; },
      querySelectorAll(q) { return byClass(e, q); },
    };
    e.classList = classList2();
    return e;
  }
  const fctx = { document: { createElement: (t) => elem(t) } };
  fctx.Option = function (label, value) {
    this.text = label; this.value = value === undefined ? label : value;
  };
  new Function("ctx", "document", "Option",
    `const CFLOW_INPUT_CHECK_TYPES = ["invariants", "acceptance"];
     function el(tag, cls, text) {
       const n = document.createElement(tag);
       if (cls) n.className = cls;
       if (text !== undefined) n.textContent = text;
       return n;
     }
     ${slice("cflowInputsForm")}
     ${slice("cflowLockHolds")}
     ${slice("cflowInputLocks")}
     ${slice("cflowInputBlocks")}
     ${slice("cflowInputGroupSection")}
     ${slice("cflowInputGroup")}
     ${slice("cflowInputGroupCompact")}
     ${slice("cflowInputSwitchGrid")}
     ${slice("cflowInputRow")}
     ${slice("cflowInputControl")}
     ${slice("cflowInputHelpToggle")}
     ctx.cflowInputsForm = cflowInputsForm;`)(fctx, fctx.document, fctx.Option);

  const FIELDS = [
    { name: "goal", type: "text", default: "", required: true },
    { name: "relation", type: "enum", choices: ["stacked", "independent"],
      default: "stacked" },
    { name: "max_rounds", type: "int" },
    { name: "force_pr", type: "bool", default: false },
    { name: "scope", type: "list", default: [] },
    { name: "color", type: "enum", choices: ["red", "blue"], default: "red" },
    { name: "reviewer", type: "string", label: "Reviewer",
      help: "who reviews the landing" },
  ];
  const b = elem("div");
  fctx.cflowInputsForm(b, FIELDS, [], {
    goal: "carry it", max_rounds: 5, force_pr: true, scope: ["src/a"],
    color: "green",
  });
  assert.deepStrictEqual(ctx.cflowInputsValues(b), {
    goal: "carry it", relation: "stacked", max_rounds: 5, force_pr: true,
    scope: ["src/a"], color: "green",
  });

  const d = elem("div");
  fctx.cflowInputsForm(d, FIELDS, [], null);
  assert.deepStrictEqual(ctx.cflowInputsValues(d), {
    relation: "stacked", force_pr: false, color: "red",
  });

  // lock: while round_mode is design or investigation the approval
  // box is disabled and holds false whatever was seeded; another mode leaves
  // it editable with its own value
  const LOCKED = [
    { name: "round_mode", type: "enum", choices: ["auto", "coding", "design", "investigation"],
      default: "auto" },
    { name: "approve", type: "bool", default: true,
      lock: { by: "round_mode", in: ["design", "investigation"], value: false } },
  ];
  const lk = elem("div");
  fctx.cflowInputsForm(lk, LOCKED, [], { round_mode: "investigation", approve: true });
  assert.deepStrictEqual(ctx.cflowInputsValues(lk), { round_mode: "investigation", approve: false });
  const lrow = lk.querySelectorAll(".cf2-input").find((r) => r.dataset.input === "approve");
  assert.strictEqual(lrow.querySelector(".cf2-input-value").disabled, true);
  assert.ok(lrow.querySelector(".cf2-input-lock").textContent.includes("read-only while round_mode"));
  const design = elem("div");
  fctx.cflowInputsForm(design, LOCKED, [], { round_mode: "design", approve: true });
  assert.deepStrictEqual(ctx.cflowInputsValues(design), { round_mode: "design", approve: false });
  assert.strictEqual(design.querySelectorAll(".cf2-input").find((r) => r.dataset.input === "approve")
    .querySelector(".cf2-input-value").disabled, true);
  const free = elem("div");
  fctx.cflowInputsForm(free, LOCKED, [], { round_mode: "coding" });
  assert.deepStrictEqual(ctx.cflowInputsValues(free), { round_mode: "coding", approve: true });
  assert.strictEqual(free.querySelectorAll(".cf2-input").find((r) => r.dataset.input === "approve")
    .querySelector(".cf2-input-value").disabled, false);

  // Help is folded behind a per-row toggle (claunch-npfyd): the paragraph is
  // in the row, the toggle carries the open state, and a field without help
  // has none.
  const reviewer = byClass(d, ".cf2-input")
    .find((r) => r.dataset.input === "reviewer");
  assert.ok(reviewer, "the row is drawn");
  assert.equal(byClass(reviewer, ".cf2-input-help").length, 1,
    "the help paragraph stays in the row");
  assert.equal(byClass(reviewer, ".cf2-input-help-toggle").length, 1,
    "a field with help has one toggle");
  assert.equal(reviewer.classList.contains("cf2-input-wide"), false,
    "a one-line string keeps the one-line row");
  const goalRow = byClass(d, ".cf2-input").find((r) => r.dataset.input === "goal");
  assert.equal(goalRow.classList.contains("cf2-input-wide"), true,
    "a textarea takes the whole box");
}

// `group` and `wide` (claunch-qke6g): a group's rows live in a block with
// that heading, and the box still reads their values out of the nested rows.
{
  function classList3() {
    const set = new Set();
    return { add: (c) => set.add(c), remove: (c) => set.delete(c),
             contains: (c) => set.has(c),
             toggle: (c, on) => { if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c); } };
  }
  function byClass(root, q) {
    const cls = q.replace(/^\./, "");
    const out = [];
    const walk = (n) => {
      for (const c of n.children || []) {
        if ((c.className || "").split(/\s+/).includes(cls)) out.push(c);
        walk(c);
      }
    };
    return (walk(root), out);
  }
  function elem(tag) {
    const e = {
      tag, children: [], dataset: {}, className: "", textContent: "",
      value: "", checked: false, type: "", rows: 0, placeholder: "", title: "",
      options: [],
      appendChild(c) { e.children.push(c); return c; },
      append(...cs) { for (const c of cs) e.children.push(c); },
      addEventListener() {}, setAttribute() {},
      querySelector(q) { return byClass(e, q)[0] || null; },
      querySelectorAll(q) { return byClass(e, q); },
    };
    e.classList = classList3();
    return e;
  }
  const fctx = { document: { createElement: (t) => elem(t) } };
  fctx.Option = function (label, value) {
    this.text = label; this.value = value === undefined ? label : value;
  };
  new Function("ctx", "document", "Option",
    `const CFLOW_INPUT_CHECK_TYPES = ["invariants", "acceptance"];
     function el(tag, cls, text) {
       const n = document.createElement(tag);
       if (cls) n.className = cls;
       if (text !== undefined) n.textContent = text;
       return n;
     }
     ${slice("cflowInputsValues")}
     ${slice("cflowInputsForm")}
     ${slice("cflowLockHolds")}
     ${slice("cflowInputLocks")}
     ${slice("cflowInputBlocks")}
     ${slice("cflowInputGroupSection")}
     ${slice("cflowInputGroup")}
     ${slice("cflowInputGroupCompact")}
     ${slice("cflowInputSwitchGrid")}
     ${slice("cflowInputRow")}
     ${slice("cflowInputControl")}
     ${slice("cflowInputHelpToggle")}
     ctx.cflowInputsForm = cflowInputsForm;
     ctx.cflowInputsValues = cflowInputsValues;`)(fctx, fctx.document, fctx.Option);

  const box = elem("div");
  fctx.cflowInputsForm(box, [
    { name: "a", type: "string" },
    { name: "b", type: "bool", group: "Block" },
    { name: "c", type: "string", group: "Block" },
    { name: "d", type: "string", group: "Block", wide: true },
    { name: "e", type: "string" },
  ], [], null);
  const groups = byClass(box, ".cf2-input-group");
  assert.equal(groups.length, 1, "the grouped inputs share one block");
  assert.equal(groups[0].children[0].textContent, "Block", "the block is titled by the group");
  assert.deepStrictEqual(groups[0].querySelectorAll(".cf2-input").map((r) => r.dataset.input),
    ["b", "c", "d"], "every member of the group is drawn inside it");
  assert.deepStrictEqual(byClass(box, ".cf2-input").map((r) => r.dataset.input),
    ["a", "b", "c", "d", "e"], "an ungrouped input stays a row of the box");
  const wide = groups[0].querySelectorAll(".cf2-input")
    .find((r) => r.dataset.input === "d");
  assert.ok(wide.classList.contains("cf2-input-full"),
    "`wide` takes the row's width without moving the caption above it");
  groups[0].querySelectorAll(".cf2-input")
    .find((r) => r.dataset.input === "c").querySelector(".cf2-input-value").value = "x";
  assert.deepStrictEqual(fctx.cflowInputsValues(box), { b: false, c: "x" },
    "values are read out of the block's rows too");

  // A declaration that interleaves a group still draws that group once, at
  // the first member's place (docs 2.6).
  const mixed = elem("div");
  fctx.cflowInputsForm(mixed, [
    { name: "a", type: "string", group: "G" },
    { name: "b", type: "string" },
    { name: "c", type: "string", group: "G" },
  ], [], null);
  const blocks = byClass(mixed, ".cf2-input-group");
  assert.equal(blocks.length, 1, "an interleaved group is drawn as one block");
  assert.deepStrictEqual(byClass(mixed, ".cf2-input").map((r) => r.dataset.input),
    ["a", "c", "b"], "the block sits where the group first appears");
}

// Groups whose only member is a switch are compact cards, and consecutive
// ones share one two-column grid (claunch-zkknn). improver-worker-v2 declares
// four of them; as full-width blocks they cost four rows of the form to say
// four yes/no answers. The rule reads the fields' shape, so a group of two or
// more stays a block, and so does a `wide` switch.
{
  function classList4() {
    const set = new Set();
    return { add: (c) => set.add(c), remove: (c) => set.delete(c),
             contains: (c) => set.has(c),
             toggle: (c, on) => { if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c); } };
  }
  function byClass4(root, q) {
    const cls = q.replace(/^\./, "");
    const out = [];
    const walk = (n) => {
      for (const c of n.children || []) {
        if ((c.className || "").split(/\s+/).includes(cls)) out.push(c);
        walk(c);
      }
    };
    return (walk(root), out);
  }
  function elem4(tag) {
    const e = {
      tag, children: [], dataset: {}, className: "", textContent: "",
      value: "", checked: false, type: "", rows: 0, placeholder: "", title: "",
      options: [],
      appendChild(c) { e.children.push(c); return c; },
      append(...cs) { for (const c of cs) e.children.push(c); },
      addEventListener() {}, setAttribute() {},
      querySelector(q) { return byClass4(e, q)[0] || null; },
      querySelectorAll(q) { return byClass4(e, q); },
    };
    e.classList = classList4();
    return e;
  }
  const fctx4 = { document: { createElement: (t) => elem4(t) } };
  fctx4.Option = function (label, value) {
    this.text = label; this.value = value === undefined ? label : value;
  };
  new Function("ctx", "document", "Option",
    `const CFLOW_INPUT_CHECK_TYPES = ["invariants", "acceptance"];
     function el(tag, cls, text) {
       const n = document.createElement(tag);
       if (cls) n.className = cls;
       if (text !== undefined) n.textContent = text;
       return n;
     }
     ${slice("cflowInputsValues")}
     ${slice("cflowInputsForm")}
     ${slice("cflowInputLocks")}
     ${slice("cflowInputBlocks")}
     ${slice("cflowInputGroupSection")}
     ${slice("cflowInputGroup")}
     ${slice("cflowInputGroupCompact")}
     ${slice("cflowInputSwitchGrid")}
     ${slice("cflowInputRow")}
     ${slice("cflowInputControl")}
     ${slice("cflowInputHelpToggle")}
     ctx.cflowInputsForm = cflowInputsForm;
     ctx.cflowInputsValues = cflowInputsValues;`)(fctx4, fctx4.document, fctx4.Option);

  const box = elem4("div");
  fctx4.cflowInputsForm(box, [
    { name: "rounds", type: "int" },
    { name: "approve", type: "bool", group: "Approval" },
    { name: "merge", type: "bool", group: "Merge" },
    { name: "main", type: "bool", group: "Main" },
    { name: "pair_a", type: "bool", group: "Pair" },
    { name: "pair_b", type: "bool", group: "Pair" },
    { name: "routing", type: "bool", wide: true, group: "Routing" },
  ], [], null);

  // The three single-switch groups sit next to each other, so they share one
  // grid; the multi-input block after them ends that run.
  const grids = byClass4(box, ".cf2-input-switchgrid");
  assert.equal(grids.length, 1, "consecutive switch cards share one grid, a block ends the run");
  assert.deepStrictEqual(grids[0].querySelectorAll(".cf2-input-group").map((s) => s.children[0].textContent),
    ["Approval", "Merge", "Main"], "every consecutive single-switch group joins the run");
  assert.deepStrictEqual(byClass4(box, ".cf2-input-group-compact").map((s) => s.children[0].textContent),
    ["Approval", "Merge", "Main"], "only the one-switch groups are compact");
  // A switch card that comes after a block starts a grid of its own.
  const after = elem4("div");
  fctx4.cflowInputsForm(after, [
    { name: "pair_a", type: "bool", group: "Pair" },
    { name: "pair_b", type: "bool", group: "Pair" },
    { name: "solo", type: "bool", group: "Solo" },
  ], [], null);
  assert.equal(byClass4(after, ".cf2-input-switchgrid").length, 1,
    "a switch card after a block opens a grid of its own");
  // A group of two switches keeps the block treatment: `wide` inside it
  // governs the pair, and a card has no second column to share.
  const pair = byClass4(box, ".cf2-input-group")
    .find((s) => s.children[0].textContent === "Pair");
  assert.ok(!pair.classList.contains("cf2-input-group-compact"),
    "a group of two switches stays a block");
  const routing = byClass4(box, ".cf2-input-group")
    .find((s) => s.children[0].textContent === "Routing");
  assert.ok(!routing.classList.contains("cf2-input-group-compact"),
    "a `wide` switch stays a block even when it is alone in its group");
  // The rows still land inside their group, compact or not, and in the
  // order the declaration puts their group in.
  assert.deepStrictEqual(byClass4(box, ".cf2-input").map((r) => r.dataset.input),
    ["rounds", "approve", "merge", "main", "pair_a", "pair_b", "routing"],
    "every row is drawn once, and a compact card sits where its group is declared");
}

// The `+ add` button of a list input rides in the last row's trailing slot
// instead of taking a line of its own under the rows (claunch-zkknn). Every
// row carries the slot; only the last row's button is visible.
{
  function classList5() {
    const set = new Set();
    return { add: (c) => set.add(c), remove: (c) => set.delete(c),
             contains: (c) => set.has(c),
             toggle: (c, on) => { if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c); } };
  }
  function byClass5(root, q) {
    const cls = q.replace(/^\./, "");
    const out = [];
    const walk = (n) => {
      for (const c of n.children || []) {
        if ((c.className || "").split(/\s+/).includes(cls)) out.push(c);
        walk(c);
      }
    };
    return (walk(root), out);
  }
  function elem5(tag) {
    const e = {
      tag, children: [], dataset: {}, className: "", textContent: "",
      value: "", checked: false, type: "", rows: 0, placeholder: "", title: "",
      options: [], tabIndex: 0,
      appendChild(c) { e.children.push(c); return c; },
      append(...cs) { for (const c of cs) e.children.push(c); },
      addEventListener(name, fn) { (e.handlers || (e.handlers = {}))[name] = fn; },
      setAttribute() {},
      querySelector(q) { return byClass5(e, q)[0] || null; },
      querySelectorAll(q) { return byClass5(e, q); },
      remove() {
        const p = e.parent;
        if (p) p.children = p.children.filter((c) => c !== e);
      },
    };
    e.classList = classList5();
    return e;
  }
  const fctx5 = { document: { createElement: (t) => elem5(t) } };
  fctx5.Option = function (label, value) {
    this.text = label; this.value = value === undefined ? label : value;
  };
  // appendChild as the stub's parent pointer, so remove() can find its list.
  const realCreate = fctx5.document.createElement;
  fctx5.document.createElement = (t) => {
    const e = realCreate(t);
    const append = e.appendChild;
    e.appendChild = (c) => { c.parent = e; return append.call(e, c); };
    return e;
  };
  new Function("ctx", "document", "Option",
    `const CFLOW_INPUT_CHECK_TYPES = ["invariants", "acceptance"];
     function el(tag, cls, text) {
       const n = document.createElement(tag);
       if (cls) n.className = cls;
       if (text !== undefined) n.textContent = text;
       return n;
     }
     ${slice("cflowInputsValues")}
     ${slice("cflowInputsForm")}
     ${slice("cflowInputLocks")}
     ${slice("cflowInputBlocks")}
     ${slice("cflowInputGroupSection")}
     ${slice("cflowInputGroup")}
     ${slice("cflowInputGroupCompact")}
     ${slice("cflowInputSwitchGrid")}
     ${slice("cflowInputRow")}
     ${slice("cflowInputControl")}
     ${slice("cflowInputHelpToggle")}
     ctx.cflowInputsForm = cflowInputsForm;
     ctx.cflowInputsValues = cflowInputsValues;`)(fctx5, fctx5.document, fctx5.Option);

  const box = elem5("div");
  fctx5.cflowInputsForm(box, [
    { name: "scope", type: "list", default: [] },
  ], [], null);
  const row = byClass5(box, ".cf2-input[data-input='scope']")[0]
    || byClass5(box, ".cf2-input").find((r) => r.dataset.input === "scope");
  const listRows = byClass5(row, ".cf2-input-row");
  assert.equal(listRows.length, 1, "an empty list still draws one row to type into");
  const visible = (b) => !b.classList.contains("cf2-input-add-hidden");
  const addsIn = (r) => r.querySelectorAll(".cf2-input-add");
  assert.equal(addsIn(listRows[0]).length, 1, "the row carries the add button in its slot");
  assert.ok(visible(addsIn(listRows[0])[0]), "the only row's button is the visible one");
  assert.ok(byClass5(listRows[0], ".cf2-input-addslot").length === 1,
    "the button sits in the row's trailing slot");

  // Adding a row moves the visible button to the new last row and leaves the
  // old one in place but hidden — the slot keeps its width on every row.
  const add = addsIn(listRows[0])[0];
  add.handlers.click();
  const rows2 = byClass5(row, ".cf2-input-row");
  assert.equal(rows2.length, 2, "pressing add draws another row");
  assert.equal(addsIn(rows2[0]).length, 1, "the first row keeps its slot filled");
  assert.equal(visible(addsIn(rows2[0])[0]), false,
    "the first row's button is hidden once it is not the last row");
  assert.equal(visible(addsIn(rows2[1])[0]), true, "the new last row carries the visible button");

  // Removing the last row moves the button back up rather than leaving an
  // empty list with nothing to press.
  const rm = byClass5(rows2[1], ".cf2-input-remove")[0];
  rm.handlers.click();
  const rows3 = byClass5(row, ".cf2-input-row");
  assert.equal(rows3.length, 1, "removing the last row leaves the one before it");
  assert.equal(visible(addsIn(rows3[0])[0]), true, "the remaining row carries the button again");
}
