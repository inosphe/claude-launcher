/* The Settings card for daemon.slow_request_log_s (claunch-lrt95.4), run
   against stub nodes.

   GET /api/slow-request-setting answers {log_s, default, running,
   summary_window_s}; PUT {log_s} saves, applies live, and answers the same
   shape. What is checked: "reading…" before the first answer; the field
   follows the saved value; the Default and Now lines follow the answer;
   threshold 0 says the log is off; Save sends PUT {log_s: <number>}; a
   threshold that is not a number >= 0 is refused in the page without a PUT;
   a refused PUT shows the error and keeps the saved value. */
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

const answer = (log_s, running) =>
  ({ status: 200, body: { log_s, default: 1, running, summary_window_s: 60 } });

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  // From the stall log card: the slow request card shares its loopLagParse.
  const code = slice("/* Event loop stall log (claunch-1o4bz.4)",
                     "/* Browser login lifetime (claunch-vagw7)");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { slowRequestSetting, slowRequestSettingCard, refreshSlowRequestSetting, saveSlowRequestSetting };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true);
  return { w, calls };
}

(async () => {
  {
    const { w } = build([]);
    const card = w.slowRequestSettingCard();
    check("before the first answer the card is reading", texts(card).includes("reading…"), texts(card));
    check("no field before the first answer", !byId(card, "slow-request-log-s"));
    check("the card explains itself", texts(card).some((t) => t.includes("slow request")), texts(card));
  }

  {
    const { w, calls } = build([answer(1, 1)]);
    await w.refreshSlowRequestSetting();
    check("refresh is a GET of the setting",
          calls[0].url === "/api/slow-request-setting" && calls[0].method === "GET", calls);
    const card = w.slowRequestSettingCard();
    check("the field shows the saved threshold", byId(card, "slow-request-log-s").value === "1");
    check("the Default line names the default and the summary window",
          texts(card).includes("Default: 1s. Repeats of one route: one summary line per 60s."), texts(card));
    check("the Now line names the running threshold",
          texts(card).includes("Now: requests slower than 1s are logged."), texts(card));
  }

  {
    const { w, calls } = build([answer(1, 1), answer(2.5, 2.5)]);
    await w.refreshSlowRequestSetting();
    const card = w.slowRequestSettingCard();
    const field = byId(card, "slow-request-log-s");
    field.value = "2.5";
    fire(field, "input");
    fire(button(card), "click");
    await tick();
    check("Save sends PUT {log_s: 2.5}",
          calls[1] && calls[1].method === "PUT" && calls[1].url === "/api/slow-request-setting"
          && calls[1].body.log_s === 2.5, calls);
    const after = w.slowRequestSettingCard();
    check("after the PUT the field shows the saved value", byId(after, "slow-request-log-s").value === "2.5");
    check("applied live: the Now line follows the answer",
          texts(after).includes("Now: requests slower than 2.5s are logged."), texts(after));
  }

  for (const bad of ["-1", "abc", ""]) {
    const { w, calls } = build([answer(1, 1)]);
    await w.refreshSlowRequestSetting();
    const card = w.slowRequestSettingCard();
    byId(card, "slow-request-log-s").value = bad;
    fire(button(card), "click");
    await tick();
    check(`threshold ${JSON.stringify(bad)} sends no PUT`, calls.length === 1, calls);
    check(`threshold ${JSON.stringify(bad)} shows an error`,
          w.slowRequestSettingCard().children.some((c) => c.cls === "error"));
  }

  {
    const { w } = build([answer(0, 0)]);
    await w.refreshSlowRequestSetting();
    check("threshold 0: the Now line says the log is off",
          texts(w.slowRequestSettingCard()).includes("Now: slow request log off (threshold 0)."));
  }

  {
    const { w } = build([answer(1, 1), { status: 400, body: { error: "'log_s' must be a number of seconds >= 0" } }]);
    await w.refreshSlowRequestSetting();
    await w.saveSlowRequestSetting({ log_s: 5 });
    const card = w.slowRequestSettingCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("must be a number")),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved threshold", byId(card, "slow-request-log-s").value === "1");
    check("a refused PUT leaves the field usable", byId(card, "slow-request-log-s").disabled === false);
  }

  if (failures) {
    console.log(`slowrequestsetting_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("slowrequestsetting_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
