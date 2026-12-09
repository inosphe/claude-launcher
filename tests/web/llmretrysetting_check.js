/* The Settings card for daemon.llm_retries / llm_retry_initial / llm_retry_cap /
   overload_continue_reset (claunch-ldru5), run against stub nodes.

   GET /api/llm-retry-setting answers {retries, initial, cap, continue_reset,
   defaults, limits}; PUT with any of the four saves and answers the same shape.
   Checked: "Reading..." first; the four fields follow the saved values and
   carry their limits; Save sends one PUT with all four; a value out of range
   or a fraction for the whole-number field is refused in the page without a
   PUT; a refused PUT shows the error and keeps the saved values; the card says
   the change needs no restart. */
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
    min: "", max: "", step: "",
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

const LIMITS = {
  retries: { min: 0, max: 20, integer: true },
  initial: { min: 0.1, max: 600, integer: false },
  cap: { min: 1, max: 3600, integer: false },
  continue_reset: { min: 15, max: 3600, integer: false },
};
const answer = (v) => ({
  status: 200,
  body: Object.assign({
    retries: 5, initial: 2, cap: 30, continue_reset: 60,
    defaults: { retries: 5, initial: 2, cap: 30, continue_reset: 60 }, limits: LIMITS,
  }, v || {}),
});

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Retries of the daemon's own LLM calls", "function holdUntilCard() {");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { llmRetrySetting, llmRetryCard, refreshLlmRetrySetting, saveLlmRetrySetting };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true);
  return { w, calls };
}

const IDS = { retries: "llm-retry-retries", initial: "llm-retry-initial",
              cap: "llm-retry-cap", continue_reset: "llm-retry-continue-reset" };

(async () => {
  {
    const { w } = build([]);
    const card = w.llmRetryCard();
    check("before the first answer the card is reading", texts(card).includes("Reading…"), texts(card));
    check("no field before the first answer", !byId(card, IDS.retries));
  }

  {
    const { w, calls } = build([answer()]);
    await w.refreshLlmRetrySetting();
    check("refresh is a GET of the setting",
          calls[0].url === "/api/llm-retry-setting" && calls[0].method === "GET", calls);
    const card = w.llmRetryCard();
    check("the retry field shows the saved count", byId(card, IDS.retries).value === "5");
    check("the retry field is whole numbers from 0 to 20",
          byId(card, IDS.retries).min === "0" && byId(card, IDS.retries).max === "20"
          && byId(card, IDS.retries).step === "1");
    check("the quiet-time field carries its floor", byId(card, IDS.continue_reset).min === "15");
    check("the card says the change needs no restart",
          texts(card).some((t) => /without a restart/.test(t)), texts(card));
  }

  {
    const { w, calls } = build([answer(), answer({ retries: 2, cap: 9 })]);
    await w.refreshLlmRetrySetting();
    const card = w.llmRetryCard();
    byId(card, IDS.retries).value = "2";
    byId(card, IDS.cap).value = "9";
    fire(button(card), "click");
    await tick();
    check("Save sends one PUT with all four fields",
          calls[1] && calls[1].method === "PUT"
          && JSON.stringify(calls[1].body)
             === JSON.stringify({ retries: 2, initial: 2, cap: 9, continue_reset: 60 }), calls);
    check("after the PUT the fields show the saved values",
          byId(w.llmRetryCard(), IDS.retries).value === "2"
          && byId(w.llmRetryCard(), IDS.cap).value === "9");
  }

  for (const [field, bad] of [["retries", "21"], ["retries", "1.5"], ["retries", "-1"],
                              ["initial", "0"], ["cap", "abc"], ["continue_reset", "5"],
                              ["continue_reset", ""]]) {
    const { w, calls } = build([answer()]);
    await w.refreshLlmRetrySetting();
    const card = w.llmRetryCard();
    byId(card, IDS[field]).value = bad;
    fire(button(card), "click");
    await tick();
    check(`${field}=${JSON.stringify(bad)} sends no PUT`, calls.length === 1, calls);
    check(`${field}=${JSON.stringify(bad)} shows an error naming the field`,
          w.llmRetryCard().children.some((c) => c.cls === "error" && c.text.includes(field)),
          w.llmRetryCard().children.map((c) => c.text));
  }

  {
    const { w } = build([answer(), { status: 400, body: { error: "'cap' must be between 1 and 3600" } }]);
    await w.refreshLlmRetrySetting();
    await w.saveLlmRetrySetting({ cap: 0 });
    const card = w.llmRetryCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && /'cap' must be/.test(c.text)),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved values", byId(card, IDS.cap).value === "30");
  }

  if (failures) {
    console.log(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("ok");
})();
