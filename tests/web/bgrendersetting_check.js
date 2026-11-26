/* The Settings card for daemon.background_render_budget_kib /
   daemon.background_render_delay (claunch-0ephi.1), run against stub nodes.

   GET /api/background-render-setting answers {budget_kib, delay, enabled,
   defaults, running}; PUT {budget_kib, delay} saves, applies live and
   answers the same shape. Checked: "Reading..." first; the fields follow the
   saved values; the Now line follows running (off for 0); Save sends both
   numbers; a budget or pause that is not a number >= 0 is refused in the
   page without a PUT; no restart line (the change is live); a refused PUT
   shows the error and keeps the saved values. */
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
    tag, cls: cls || "", text: text === undefined ? "" : String(text),
    children: [], on: {}, checked: false, disabled: false, id: "", type: "", value: "",
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { for (const c of cs) this.children.push(c); },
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
const texts = (card) => card.children.filter((c) => c.tag === "p").map((c) => c.text);
const byId = (card, id) => all(card).find((n) => n.id === id);
const button = (card) => all(card).find((n) => n.tag === "button");
const fire = (n, ev) => (n.on[ev] || []).forEach((fn) => fn());
const tick = () => new Promise((r) => setTimeout(r, 0));

const DEFAULTS = { budget_kib: 256, delay: 0.05 };
const answer = (budget_kib, delay, running) =>
  ({ status: 200, body: { budget_kib, delay, enabled: budget_kib > 0, defaults: DEFAULTS, running } });
const RUN = (budget_kib, delay) => ({ budget_kib, delay, enabled: budget_kib > 0 });

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Background session rendering (claunch-0ephi.1)",
                     "/* Event loop stall log (claunch-1o4bz.4)");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { bgRenderSetting, bgRenderSettingCard, refreshBgRenderSetting, saveBgRenderSetting };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true);
  return { w, calls };
}

(async () => {
  {
    const { w } = build([]);
    const card = w.bgRenderSettingCard();
    check("before the first answer the card is reading", texts(card).includes("Reading…"), texts(card));
    check("no field before the first answer", !byId(card, "bg-render-budget"));
  }

  {
    const { w, calls } = build([answer(256, 0.05, RUN(256, 0.05))]);
    await w.refreshBgRenderSetting();
    check("refresh is a GET of the setting",
          calls[0].url === "/api/background-render-setting" && calls[0].method === "GET", calls);
    const card = w.bgRenderSettingCard();
    check("the budget field shows the saved value", byId(card, "bg-render-budget").value === "256");
    check("the pause field shows the saved value", byId(card, "bg-render-delay").value === "0.05");
    check("the Now line names the budget and the pause",
          texts(card).includes("Now: unattended sessions render at up to 256 KiB/s in total, pausing 0.05s between slices."),
          texts(card));
    check("the change is live: no restart line",
          !texts(card).some((t) => /restart/i.test(t) && t.startsWith("Saved.")), texts(card));
  }

  {
    const { w, calls } = build([
      answer(256, 0.05, RUN(256, 0.05)),
      answer(0, 0.05, RUN(0, 0.05)),
    ]);
    await w.refreshBgRenderSetting();
    const card = w.bgRenderSettingCard();
    const field = byId(card, "bg-render-budget");
    field.value = "0";
    fire(field, "input");
    fire(button(card), "click");
    await tick();
    check("Save sends PUT {budget_kib: 0, delay: 0.05}",
          calls[1] && calls[1].method === "PUT" && calls[1].body.budget_kib === 0
          && calls[1].body.delay === 0.05, calls);
    const after = w.bgRenderSettingCard();
    check("after the PUT the field shows 0", byId(after, "bg-render-budget").value === "0");
    check("the Now line says rendering is off",
          texts(after).some((t) => t.startsWith("Now: background rendering is off")), texts(after));
  }

  for (const bad of ["-1", "abc", ""]) {
    for (const id of ["bg-render-budget", "bg-render-delay"]) {
      const { w, calls } = build([answer(256, 0.05, RUN(256, 0.05))]);
      await w.refreshBgRenderSetting();
      const card = w.bgRenderSettingCard();
      byId(card, id).value = bad;
      fire(button(card), "click");
      await tick();
      check(`${id} ${JSON.stringify(bad)} sends no PUT`, calls.length === 1, calls);
      check(`${id} ${JSON.stringify(bad)} shows an error`,
            w.bgRenderSettingCard().children.some((c) => c.cls === "error"));
    }
  }

  {
    const { w } = build([
      answer(256, 0.05, RUN(256, 0.05)),
      { status: 400, body: { error: "'budget_kib' must be a number >= 0" } },
    ]);
    await w.refreshBgRenderSetting();
    await w.saveBgRenderSetting({ budget_kib: -5 });
    const card = w.bgRenderSettingCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("must be a number")),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved budget", byId(card, "bg-render-budget").value === "256");
    check("a refused PUT leaves the controls usable", button(card).disabled === false);
  }

  if (failures) {
    console.log(`bgrendersetting_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("bgrendersetting_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
