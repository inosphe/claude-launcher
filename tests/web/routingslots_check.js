/* The Settings card for routing slots (claunch-cvife.1), run against stub
   nodes. It replaced the "Delegated child session" card (delegatesetting).

   GET /api/routing-slots answers each declared slot (id, label, input,
   default, setting, preview), the global tier ids and entries, the modes,
   the strategies and the entry catalogs; PUT {slots: {id: setting|null}}
   replaces every setting and answers the same shape. What is checked: the
   card reads "reading…" before the first answer; a slot with no setting
   shows its declared default first in the mode select; the preview line
   says what the slot resolves to now, and an unresolvable one is an error
   line; changing the mode sends PUT with every row's setting (the changed
   one built for the new mode, the others as they were, null for none);
   an own tier draws its entries with the active radio, and "add entry"
   appends one; a refused PUT shows the error and re-reads stored state. */
// Settings renderers call tx(); load the catalog with English chosen (claunch-2ybw3.13).
require("./i18n_en.cjs");
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8");

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function slice(from, to) {
  const a = src.indexOf(from);
  const b = src.indexOf(to, a + 1);
  if (a < 0 || b < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return src.slice(a, b);
}

function node(tag, cls, text) {
  return {
    tag, className: cls || "", text: text === undefined ? "" : String(text),
    children: [], on: {}, disabled: false, value: "", textContent: "",
    dataset: {}, type: "", name: "", checked: false, title: "",
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { for (const c of cs) this.children.push(c); },
    addEventListener(ev, fn) { (this.on[ev] = this.on[ev] || []).push(fn); },
  };
}

function walk(n, out = []) {
  out.push(n);
  for (const c of n.children || []) walk(c, out);
  return out;
}
const byClass = (root, cls) => walk(root).filter((n) => String(n.className).split(" ").includes(cls));
const optionValues = (select) => select.children.map((o) => o.value);
function change(select, value) {
  select.value = value;
  for (const fn of select.on.change || []) fn();
}

const CATALOG = {
  profiles: ["ds4", "work"],
  harnesses: { ds4: ["claude"], work: ["claude", "codex"] },
  models: { ds4: ["default", "small"], work: ["default", "large"] },
  models_by_harness: { ds4: { "": ["default", "small"] }, work: { "": ["default", "large"], codex: ["default"] } },
  presets: ["default", "small", "large", "xlarge", "subagent"],
};

function state(slots) {
  return {
    slots, tiers: ["economy", "heavy"],
    tier_entries: { economy: [{ profile: "ds4", model: "small" }], heavy: [{ profile: "work" }] },
    modes: ["profile", "tier", "inherit"], strategies: ["manual", "rotation", "random"],
    ...CATALOG,
  };
}

const DELEGATE = {
  id: "improv-worker-v2/delegate", workflow: "improv-worker-v2", slot: "delegate",
  label: "위임 자식", help: "", input: "delegate_route", model: true,
  default: { profile: "ds4", model: "small" }, setting: null,
  preview: { ok: true, source: "default", mode: "profile", strategy: "", selector: "ds4",
             model: "small", skipped: [], error: "" },
};
const REVIEWER = {
  id: "improv-worker-v2/reviewer", workflow: "improv-worker-v2", slot: "reviewer",
  label: "자식 리뷰어", help: "", input: "reviewer_route", model: false, default: "session",
  setting: { mode: "tier", strategy: "rotation", active: 0, entries: [{ profile: "work" }] },
  preview: { ok: false, source: "setting", mode: "tier", strategy: "rotation", selector: "",
             model: "", skipped: [{ index: 0, selector: "work", reason: "quota spent" }],
             error: "no usable entry: entry 1 work: quota spent" },
};

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Routing slots (claunch-cvife.1)", "function modelTiersCard(");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen", "confirm",
    code + "\nreturn { routingSlots, routingSlotsCard, refreshRoutingSlots, saveRoutingSlots };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true, () => true);
  return { w, calls };
}

const clone = (x) => JSON.parse(JSON.stringify(x));

(async () => {
  {
    const { w } = build([]);
    const card = w.routingSlotsCard();
    check("the card says which card it is", card.className === "ws-add routing-slots");
    check("before the first answer the card is reading",
          card.children.some((c) => c.text === "reading…"));
  }

  {
    const { w, calls } = build([{ status: 200, body: state([clone(DELEGATE), clone(REVIEWER)]) }]);
    await w.refreshRoutingSlots();
    check("one GET", calls.length === 1 && calls[0].url === "/api/routing-slots");
    const card = w.routingSlotsCard();
    const rows = byClass(card, "routing-slot");
    check("one block per slot", rows.length === 2, rows.length);
    const modeSel = byClass(rows[0], "routing-slot-mode")[0];
    check("no setting: the mode select shows the default", modeSel && modeSel.value === "");
    check("the default option names the declared default",
          modeSel.children[0].textContent === "default (ds4@small)", modeSel.children[0].textContent);
    check("modes after the default", optionValues(modeSel).join(",") === ",profile,session,tier,inherit");
    const preview0 = byClass(rows[0], "routing-slot-preview")[0];
    check("the preview says what the slot resolves to",
          preview0 && /now: ds4 @small \(default\)/.test(preview0.text), preview0 && preview0.text);
    const preview1 = byClass(rows[1], "routing-slot-preview")[0];
    check("an unresolvable slot is an error line",
          preview1 && preview1.className.includes("error") && /no route/.test(preview1.text),
          preview1 && preview1.text);
    check("the start input is named", walk(rows[0]).some((n) => /delegate_route/.test(n.text)));
    const entries = byClass(rows[1], "routing-slot-entry-row");
    check("an own tier draws its entries", entries.length === 1);
    const radio = walk(entries[0]).find((n) => n.tag === "input");
    check("the active entry is checked", radio && radio.type === "radio" && radio.checked);
    const strategy = byClass(rows[1], "routing-slot-strategy")[0];
    check("the strategy select shows the setting", strategy && strategy.value === "rotation");
    const reviewerModel = byClass(rows[1], "routing-slot-model");
    check("tier entries carry a model select even on a model:false slot", reviewerModel.length === 1);
  }

  {
    // A `{model}` default with no profile (claunch-diyqv): the slot keeps the
    // spawning session's profile and fixes the tier, so `selector` is empty
    // while `model` is not. Both the mode select's default option and the
    // preview line have to show the tier -- an empty selector alone must not
    // hide the answer, or the card cannot say what the slot resolves to.
    const TIERED = {
      id: "improv-worker-v2/reviewer", workflow: "improv-worker-v2", slot: "reviewer",
      label: "자식 리뷰어", help: "", input: "reviewer_route", model: true,
      default: { model: "large" }, setting: null,
      preview: { ok: true, source: "default", mode: "session", strategy: "", selector: "",
                 model: "large", skipped: [], error: "" },
    };
    const { w } = build([{ status: 200, body: state([TIERED]) }]);
    await w.refreshRoutingSlots();
    const row = byClass(w.routingSlotsCard(), "routing-slot")[0];
    const modeSel = byClass(row, "routing-slot-mode")[0];
    check("a model-only default names the tier in the mode select",
          modeSel && modeSel.children[0].textContent ===
            "default (the spawning session's profile @large)",
          modeSel && modeSel.children[0].textContent);
    const preview = byClass(row, "routing-slot-preview")[0];
    check("a model-only preview keeps the tier visible",
          preview && /now: the spawning session's own profile @large \(default\)/.test(preview.text),
          preview && preview.text);
  }

  {
    // session (claunch-zys4q): the spawning session's own profile with one
    // model role fixed. The row draws one role select and no profile/harness
    // select; the starting role is the slot's declared `{model}` default when
    // that is a role (the reviewer declares `large`).
    const SESSIONED = {
      id: "improv-worker-v2/reviewer", workflow: "improv-worker-v2", slot: "reviewer",
      label: "자식 리뷰어", help: "", input: "reviewer_route", model: true,
      default: { model: "large" }, setting: null,
      preview: { ok: true, source: "default", mode: "session", strategy: "",
                 selector: "", model: "large", skipped: [], error: "" },
    };
    const after = clone(SESSIONED);
    after.setting = { mode: "session", model: "large" };
    after.preview = { ok: true, source: "setting", mode: "session", strategy: "",
                      selector: "", model: "large", skipped: [], error: "" };
    const { w, calls } = build([
      { status: 200, body: state([clone(SESSIONED)]) },
      { status: 200, body: state([after]) },
    ]);
    await w.refreshRoutingSlots();
    const modeSel = byClass(byClass(w.routingSlotsCard(), "routing-slot")[0], "routing-slot-mode")[0];
    check("session is one of the mode options", optionValues(modeSel).includes("session"));
    change(modeSel, "session");
    await new Promise((r) => setTimeout(r, 0));
    const put = calls[1] && calls[1].body.slots["improv-worker-v2/reviewer"];
    check("session mode starts at the declared role",
          put && JSON.stringify(put) === JSON.stringify({ mode: "session", model: "large" }), put);
    const row = byClass(w.routingSlotsCard(), "routing-slot")[0];
    const roleSel = byClass(row, "routing-slot-model")[0];
    check("a session row draws the role select", roleSel && roleSel.value === "large",
          roleSel && roleSel.value);
    check("a session row draws no profile select", byClass(row, "routing-slot-profile").length === 0);
    const roles = roleSel ? optionValues(roleSel) : [];
    check("the role select offers the presets the daemon checks",
          roles.join(",") === CATALOG.presets.join(","), roles);
    change(roleSel, "medium");
    await new Promise((r) => setTimeout(r, 0));
    const second = calls[2] && calls[2].body.slots["improv-worker-v2/reviewer"];
    check("changing the role PUTs it", second && second.model === "medium", second);
  }

  {
    // A slot the workflow declares `model: false` fixes no model, so the
    // session option is not offered for it (the delegate declares model: true
    // by default; the reviewer fixture below is the model: false one).
    const NOMODEL = clone(DELEGATE);
    NOMODEL.id = "improv-worker-v2/reviewer";
    NOMODEL.slot = "reviewer";
    NOMODEL.model = false;
    const { w } = build([{ status: 200, body: state([NOMODEL]) }]);
    await w.refreshRoutingSlots();
    const modeSel = byClass(byClass(w.routingSlotsCard(), "routing-slot")[0], "routing-slot-mode")[0];
    check("a model: false slot offers no session mode",
          !optionValues(modeSel).includes("session"), optionValues(modeSel));
  }

  {
    // Inherit: the PUT carries every row; the changed one gets the first tier.
    const after = clone(DELEGATE);
    after.setting = { mode: "inherit", tier: "economy", strategy: "manual" };
    const { w, calls } = build([
      { status: 200, body: state([clone(DELEGATE), clone(REVIEWER)]) },
      { status: 200, body: state([after, clone(REVIEWER)]) },
    ]);
    await w.refreshRoutingSlots();
    const modeSel = byClass(byClass(w.routingSlotsCard(), "routing-slot")[0], "routing-slot-mode")[0];
    change(modeSel, "inherit");
    await new Promise((r) => setTimeout(r, 0));
    const put = calls[1];
    check("a mode change PUTs", put && put.method === "PUT" && put.url === "/api/routing-slots");
    check("the changed row is built for its mode",
          put && JSON.stringify(put.body.slots["improv-worker-v2/delegate"]) ===
            JSON.stringify({ mode: "inherit", strategy: "manual", tier: "economy" }),
          put && put.body);
    check("the other rows are sent as they were",
          put && put.body.slots["improv-worker-v2/reviewer"].mode === "tier");
    const rows = byClass(w.routingSlotsCard(), "routing-slot");
    const inherited = byClass(rows[0], "routing-slot-inherited")[0];
    check("an inherited tier lists the tier's entries",
          inherited && /ds4@small/.test(inherited.text), inherited && inherited.text);
  }

  {
    // Back to the default: null for that slot.
    const start = clone(DELEGATE);
    start.setting = { mode: "profile", profile: "work" };
    const { w, calls } = build([
      { status: 200, body: state([start]) },
      { status: 200, body: state([clone(DELEGATE)]) },
    ]);
    await w.refreshRoutingSlots();
    const row = byClass(w.routingSlotsCard(), "routing-slot")[0];
    check("profile mode draws the entry selects",
          byClass(row, "routing-slot-profile")[0].value === "work");
    change(byClass(row, "routing-slot-mode")[0], "");
    await new Promise((r) => setTimeout(r, 0));
    check("clearing sends null", calls[1] && calls[1].body.slots["improv-worker-v2/delegate"] === null,
          calls[1] && calls[1].body);
  }

  {
    // add entry on an own tier
    const { w, calls } = build([
      { status: 200, body: state([clone(REVIEWER)]) },
      { status: 200, body: state([clone(REVIEWER)]) },
    ]);
    await w.refreshRoutingSlots();
    const add = byClass(w.routingSlotsCard(), "routing-slot-add")[0];
    for (const fn of add.on.click || []) fn();
    await new Promise((r) => setTimeout(r, 0));
    const entries = calls[1] && calls[1].body.slots["improv-worker-v2/reviewer"].entries;
    check("add entry appends the first profile",
          entries && entries.length === 2 && entries[1].profile === "ds4", entries);
  }

  {
    // A refused PUT shows the reason and goes back to stored state.
    const { w, calls } = build([
      { status: 200, body: state([clone(DELEGATE)]) },
      { status: 400, body: { error: "slot 'improv-worker-v2/delegate': tier 'gone' does not exist" } },
      { status: 200, body: state([clone(DELEGATE)]) },
    ]);
    await w.refreshRoutingSlots();
    change(byClass(byClass(w.routingSlotsCard(), "routing-slot")[0], "routing-slot-mode")[0], "inherit");
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    check("a refused PUT re-reads", calls.length === 3 && calls[2].method === "GET", calls.map((c) => c.method));
    check("the refusal is shown", /does not exist/.test(w.routingSlots.error), w.routingSlots.error);
    check("the stored setting is back", w.routingSlots.slots[0].setting === null);
  }

  if (failures) {
    console.log(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("routing slots card checks passed");
})();
