/* The delivery strategies editor (claunch-2ybw3.12), run against stub nodes.

   meshDeliveryStrategiesEditor(mesh, {policy, readOnly, readOnlyNote,
   onSaved}) and the Settings card that hosts it. What is checked: one row per
   message type; ask and decide cannot be changed; a saved window shows its
   window_secs; the PUT body names only the rows that changed (a null for a
   row taken out) and nothing outside ``delivery``; an out-of-range window is
   refused in the page; the daemon's error and warnings are shown; revert
   reads the history and shows the last change before it sends anything;
   a read-only editor has every control disabled; the Settings card marks a
   mirror read-only. */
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
    tag, className: cls || "", textContent: text === undefined ? "" : String(text),
    children: [], on: {}, checked: false, disabled: false, type: "", value: "",
    min: "", max: "", dataset: {},
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { for (const c of cs) this.children.push(c); },
    replaceChildren() { this.children = []; },
    addEventListener(ev, fn) { (this.on[ev] = this.on[ev] || []).push(fn); },
  };
}
function all(n, out = []) {
  if (n && typeof n === "object") {
    out.push(n);
    for (const c of n.children || []) all(c, out);
  }
  return out;
}
const text = (n) => (n.textContent || "") + (n.children || []).map(text).join("");
const find = (root, pred) => all(root).find(pred);
const byStrategy = (root, key) => find(root, (n) => n.dataset && n.dataset.strategy === key);
const byAction = (root, key) => find(root, (n) => n.dataset && n.dataset.action === key);
const rows = (root) => all(root).filter((n) => n.className.split(" ").includes("mesh-strategy-row"));
const byClass = (root, cls) => all(root).filter((n) => n.className.split(" ").includes(cls));
const fire = async (n, ev) => { for (const fn of n.on[ev] || []) await fn(); };
const tick = () => new Promise((r) => setTimeout(r, 0));

const policy = (strategies, extra = {}) => ({
  heartbeat: { enabled: false, interval: 180 },
  delivery: { enabled: true, strategies, attach_max_delay: 3000, by_role: {}, ...extra },
  reply: { optional: ["ack", "decide", "fyi", "nudge", "ping"] },
});

function build(answers, storage) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift() || { status: 500, body: { error: "no answer queued" } };
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Delivery strategies editor (claunch-2ybw3.12)", "/* The mesh's role set");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen", "localStorage",
    code + "\nreturn { meshDeliveryStrategiesEditor, meshStrategyPatch, meshPolicyChangeLines," +
      " meshStrategyState, meshStrategySettings, meshStrategySettingsCard," +
      " refreshMeshStrategySettings };")(
    node,
    { createElement: (tag) => node(tag), createTextNode: (t) => node("#text", "", t) },
    api, () => {}, true,
    storage || { getItem: () => null, setItem: () => {} });
  return { w, calls };
}

(async () => {
  // ---- the patch: only what changed ----
  {
    const { w } = build([]);
    const saved = { enabled: true, strategies: { default: { mode: "immediate" },
      nudge: { mode: "window", window_secs: 120, immediate_on: ["x"] } } };
    check("an empty draft is no patch", JSON.stringify(w.meshStrategyPatch(saved, {}, undefined)) === "{}");
    check("a row set to what it is is no patch",
      JSON.stringify(w.meshStrategyPatch(saved, { nudge: { mode: "window", window_secs: 120 } })) === "{}");
    check("a changed row only",
      JSON.stringify(w.meshStrategyPatch(saved, { fyi: { mode: "window", window_secs: 30 }, say: null }))
        === JSON.stringify({ delivery: { strategies: { fyi: { mode: "window", window_secs: 30 } } } }),
      w.meshStrategyPatch(saved, { fyi: { mode: "window", window_secs: 30 }, say: null }));
    check("a row taken out is a null",
      JSON.stringify(w.meshStrategyPatch(saved, { nudge: null }))
        === JSON.stringify({ delivery: { strategies: { nudge: null } } }));
    check("the switch is sent only when it changes",
      JSON.stringify(w.meshStrategyPatch(saved, {}, false)) === JSON.stringify({ delivery: { enabled: false } }));
  }

  // ---- render: rows, fixed types, a saved window ----
  {
    const { w } = build([]);
    const box = w.meshDeliveryStrategiesEditor("m1", {
      policy: policy({ default: { mode: "immediate" }, nudge: { mode: "window", window_secs: 120 } }) });
    check("one row per message type",
      JSON.stringify(rows(box).map((r) => r.dataset.type))
        === JSON.stringify(["default", "say", "ask", "decide", "fyi", "ack", "ping", "nudge"]),
      rows(box).map((r) => r.dataset.type));
    check("ask is fixed", byStrategy(box, "ask").disabled && byStrategy(box, "ask").value === "immediate");
    check("decide is fixed", byStrategy(box, "decide").disabled);
    check("a saved window shows its seconds", byStrategy(box, "nudge.window_secs").value === "120");
    check("a type without a row follows default", byStrategy(box, "fyi").value === "");
    check("default has no follow-default choice",
      !byStrategy(box, "default").children.some((o) => o.value === ""));
    check("receipt is offered on ack", byStrategy(box, "ack").children.some((o) => o.value === "receipt"));
    check("receipt is not offered on fyi", !byStrategy(box, "fyi").children.some((o) => o.value === "receipt"));
    check("the scope line says per mesh and no restart",
      /this mesh only and apply from the next delivery without a daemon restart/.test(text(box)), text(box));
    check("nothing to save yet", byAction(box, "save").disabled);
    const nudgeRow = rows(box).find((r) => r.dataset.type === "nudge");
    check("a row names its current value and its default",
      /now: window 120s/.test(text(nudgeRow)) && /default: follows default/.test(text(nudgeRow)), text(nudgeRow));
  }

  // ---- save: only the changed row, then the answer ----
  {
    const saved = [];
    const answer = policy({ default: { mode: "immediate" }, fyi: { mode: "window", window_secs: 30 } });
    const { w, calls } = build([{ status: 200, body: { policy: answer, warnings: ["a warning"] } }]);
    const box = w.meshDeliveryStrategiesEditor("m2", {
      policy: policy({ default: { mode: "immediate" } }), onSaved: (p) => saved.push(p) });
    const fyi = byStrategy(box, "fyi");
    fyi.value = "window";
    await fire(fyi, "change");
    const secs = byStrategy(box, "fyi.window_secs");
    check("window shows a seconds field with the default", secs && secs.value === "60");
    secs.value = "30";
    await fire(secs, "change");
    check("the row reads as changed", rows(box).find((r) => r.dataset.type === "fyi").className.includes("changed"));
    check("the draft survives outside the element", w.meshStrategyState.m2.draft.fyi.window_secs === 30);
    await fire(byAction(box, "save"), "click");
    await tick();
    check("one PUT to the mesh's policy", calls.length === 1 && calls[0].method === "PUT"
      && calls[0].url === "/api/mesh/m2/policy", calls);
    check("the body is the changed row only",
      JSON.stringify(calls[0].body) === JSON.stringify({ delivery: { strategies: { fyi: { mode: "window", window_secs: 30 } } } }),
      calls[0].body);
    check("the host is told", saved.length === 1 && saved[0] === answer);
    check("the warning is shown", byClass(box, "mesh-strategies-warning").some((n) => n.textContent === "a warning"));
    check("the notice says no restart", /no restart/.test(text(box)));
    check("the draft is cleared", Object.keys(w.meshStrategyState.m2.draft).length === 0);
    check("the saved value is shown", byStrategy(box, "fyi.window_secs").value === "30");
  }

  // ---- a refused value: in the page, and from the daemon ----
  {
    const { w, calls } = build([{ status: 400, body: { error: "bad policy: nope" } }]);
    const box = w.meshDeliveryStrategiesEditor("m3", { policy: policy({ default: { mode: "immediate" } }) });
    const say = byStrategy(box, "say");
    say.value = "window";
    await fire(say, "change");
    const secs = byStrategy(box, "say.window_secs");
    secs.value = "0";
    await fire(secs, "change");
    await fire(byAction(box, "save"), "click");
    check("an out-of-range window sends nothing", calls.length === 0, calls);
    check("and says why", /window_secs must be/.test(text(box)), text(box));
    byStrategy(box, "say.window_secs").value = "45";
    await fire(byStrategy(box, "say.window_secs"), "change");
    await fire(byAction(box, "save"), "click");
    await tick();
    check("the daemon's error is shown", byClass(box, "mesh-strategies-error").some((n) => n.textContent === "bad policy: nope"));
    check("the draft is kept after a refusal", w.meshStrategyState.m3.draft.say.window_secs === 45);
  }

  // ---- revert: the last change first, nothing sent until confirmed ----
  {
    const last = { at: "2026-11-22T12:00:00Z", by: "cli",
      before: { delivery: { strategies: { default: { mode: "immediate" } } }, reply: { optional: ["ack", "fyi", "ping"] } },
      after: { delivery: { strategies: { default: { mode: "immediate" } } }, reply: { optional: ["ack"] } } };
    const { w, calls } = build([
      { status: 200, body: { history: [last] } },
      { status: 200, body: { policy: policy({ default: { mode: "immediate" } }), warnings: [] } },
    ]);
    const box = w.meshDeliveryStrategiesEditor("m4", { policy: policy({ default: { mode: "immediate" } }) });
    await fire(byAction(box, "revert"), "click");
    await tick();
    check("revert first reads the history", calls.length === 1 && calls[0].url === "/api/mesh/m4/policy/history", calls);
    const panel = byClass(box, "mesh-strategies-confirm")[0];
    check("the confirmation names who and when", panel && /by cli/.test(text(panel)) && /2026-11-22T12:00:00Z/.test(text(panel)));
    check("the confirmation lists the change", panel && /reply\.optional: \["ack","fyi","ping"\] → \["ack"\]/.test(text(panel)),
      panel && text(panel));
    await fire(byAction(box, "revert-confirm"), "click");
    await tick();
    check("confirming posts the revert", calls.length === 2 && calls[1].method === "POST"
      && calls[1].url === "/api/mesh/m4/policy/revert", calls);
    check("the confirmation closes", byClass(box, "mesh-strategies-confirm").length === 0);
  }

  // ---- a change line for a strategy entry ----
  {
    const { w } = build([]);
    const lines = w.meshPolicyChangeLines({
      before: { delivery: { strategies: { default: { mode: "immediate" } } } },
      after: { delivery: { strategies: { default: { mode: "immediate" }, fyi: { mode: "window", window_secs: 30 } } } } });
    check("a strategy entry reads as one line",
      JSON.stringify(lines) === JSON.stringify(["delivery.strategies.fyi: (none) → window 30s"]), lines);
  }

  // ---- read-only ----
  {
    const { w } = build([]);
    const box = w.meshDeliveryStrategiesEditor("m5", {
      policy: policy({ default: { mode: "immediate" } }), readOnly: true, readOnlyNote: "owned elsewhere" });
    const controls = all(box).filter((n) => ["select", "input"].includes(n.tag)
      || (n.tag === "button" && n.dataset.action !== "history"));
    check("every control is disabled", controls.length > 0 && controls.every((n) => n.disabled),
      controls.filter((n) => !n.disabled).map((n) => n.dataset));
    check("the note says why", /owned elsewhere/.test(text(box)));
  }

  // ---- by_role overrides are named ----
  {
    const { w } = build([]);
    const box = w.meshDeliveryStrategiesEditor("m6", {
      policy: policy({ default: { mode: "immediate" } }, { by_role: { leader: { fyi: { mode: "window" } } } }) });
    check("a per-role table is named", /delivery\.by_role\) override these rows for: leader/.test(text(box)), text(box));
  }

  // ---- Settings: the mesh list, a mirror read-only ----
  {
    const store = {};
    const { w, calls } = build([
      { status: 200, body: { meshes: [{ name: "zeta" }, { name: "far", primary: "other" }] } },
      { status: 200, body: { policy: policy({ default: { mode: "immediate" } }) } },
    ], { getItem: (k) => store[k] || null, setItem: (k, v) => { store[k] = v; } });
    const before = w.meshStrategySettingsCard();
    check("Settings reads before the first answer", /reading…/.test(text(before)));
    await w.refreshMeshStrategySettings();
    check("the list is the rail view", calls[0].url === "/api/mesh?view=rail", calls);
    check("the first mesh by name is picked", w.meshStrategySettings.selected === "far"
      && calls[1].url === "/api/mesh/far/policy", calls);
    const card = w.meshStrategySettingsCard();
    const pick = find(card, (n) => n.dataset && n.dataset.setting === "mesh-strategies-mesh");
    check("a mirror is labelled read-only", pick.children.some((o) => o.value === "far" && /mirror of other, read-only/.test(o.textContent)));
    check("a mirror's editor is read-only", byStrategy(card, "fyi").disabled && byAction(card, "save").disabled);
    check("and says who owns it", /owned by the primary daemon \(other\)/.test(text(card)));
  }

  if (failures) {
    console.log(`${failures} failure(s)`);
    process.exit(1);
  }
  console.log("meshstrategies_check: ok");
})().catch((err) => { console.error(err); process.exit(1); });
