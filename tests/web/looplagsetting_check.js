/* The Settings card for daemon.loop_lag_log_s / daemon.loop_lag_sample
   (claunch-1o4bz.4), run against stub nodes.

   GET /api/loop-lag-setting answers {log_s, sample, defaults, running};
   PUT {log_s} or {sample} saves and answers the same shape. What is
   checked: "reading…" before the first answer; the field and the box
   follow the saved values; the "Now:" line follows running; a saved value
   that differs from running adds the restart line, and none when they
   agree; Save sends PUT {log_s: <number>}; a threshold that is not a
   number >= 0 is refused in the page without a PUT; the box sends PUT
   {sample}; a refused PUT shows the error and keeps the saved values. */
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

const DEFAULTS = { log_s: 1, sample: true };
const answer = (log_s, sample, running) =>
  ({ status: 200, body: { log_s, sample, defaults: DEFAULTS, running } });

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Event loop stall log (claunch-1o4bz.4)",
                     "/* Browser login lifetime (claunch-vagw7)");  // the delegate card was removed in claunch-cvife.1
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { loopLagSetting, loopLagSettingCard, refreshLoopLagSetting, saveLoopLagSetting };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true);
  return { w, calls };
}

(async () => {
  {
    const { w } = build([]);
    const card = w.loopLagSettingCard();
    check("before the first answer the card is reading", texts(card).includes("reading…"), texts(card));
    check("no field before the first answer", !byId(card, "loop-lag-log-s"));
  }

  {
    const { w, calls } = build([answer(1, true, { log_s: 1, sample: true })]);
    await w.refreshLoopLagSetting();
    check("refresh is a GET of the setting",
          calls[0].url === "/api/loop-lag-setting" && calls[0].method === "GET", calls);
    const card = w.loopLagSettingCard();
    check("the field shows the saved threshold", byId(card, "loop-lag-log-s").value === "1");
    check("the box shows the saved sampler", byId(card, "loop-lag-sample").checked === true);
    check("the Now line names the threshold and the sampler",
          texts(card).includes("Now: stalls of 1s or longer are logged; stall sampler on."), texts(card));
    check("saved equals running: no restart line",
          !texts(card).some((t) => t.startsWith("Saved.")), texts(card));
  }

  {
    const { w, calls } = build([
      answer(1, true, { log_s: 1, sample: true }),
      answer(2.5, true, { log_s: 1, sample: true }),
    ]);
    await w.refreshLoopLagSetting();
    const card = w.loopLagSettingCard();
    const field = byId(card, "loop-lag-log-s");
    field.value = "2.5";
    fire(field, "input");
    fire(button(card), "click");
    await tick();
    check("Save sends PUT {log_s: 2.5}",
          calls[1] && calls[1].method === "PUT" && calls[1].body.log_s === 2.5
          && !("sample" in calls[1].body), calls);
    const after = w.loopLagSettingCard();
    check("after the PUT the field shows the saved value", byId(after, "loop-lag-log-s").value === "2.5");
    check("saved differs from running: the restart line",
          texts(after).some((t) => t.startsWith("Saved. Applies at the next daemon restart")), texts(after));
    check("the Now line still says what runs now",
          texts(after).includes("Now: stalls of 1s or longer are logged; stall sampler on."), texts(after));
  }

  for (const bad of ["-1", "abc", ""]) {
    const { w, calls } = build([answer(1, true, { log_s: 1, sample: true })]);
    await w.refreshLoopLagSetting();
    const card = w.loopLagSettingCard();
    byId(card, "loop-lag-log-s").value = bad;
    fire(button(card), "click");
    await tick();
    check(`threshold ${JSON.stringify(bad)} sends no PUT`, calls.length === 1, calls);
    check(`threshold ${JSON.stringify(bad)} shows an error`,
          w.loopLagSettingCard().children.some((c) => c.cls === "error"));
  }

  {
    const { w, calls } = build([
      answer(1, true, { log_s: 1, sample: true }),
      answer(1, false, { log_s: 1, sample: true }),
    ]);
    await w.refreshLoopLagSetting();
    const box = byId(w.loopLagSettingCard(), "loop-lag-sample");
    box.checked = false;
    fire(box, "change");
    await tick();
    check("the box sends PUT {sample: false}",
          calls[1] && calls[1].method === "PUT" && calls[1].body.sample === false
          && !("log_s" in calls[1].body), calls);
    const card = w.loopLagSettingCard();
    check("after the PUT the box is unchecked", byId(card, "loop-lag-sample").checked === false);
    check("sampler change: the restart line",
          texts(card).some((t) => t.startsWith("Saved. Applies")), texts(card));
  }

  {
    const { w } = build([answer(0, true, { log_s: 0, sample: false })]);
    await w.refreshLoopLagSetting();
    const card = w.loopLagSettingCard();
    check("threshold 0: the Now line says the log is off",
          texts(card).some((t) => t.startsWith("Now: stall log off")), texts(card));
    check("threshold 0 with sampler on: the note that the sampler needs the log",
          texts(card).some((t) => t.includes("only while the stall log is on")), texts(card));
    check("threshold 0 and the daemon started with 0: no restart line",
          !texts(card).some((t) => t.startsWith("Saved.")), texts(card));
  }

  {
    const { w } = build([
      answer(1, true, { log_s: 1, sample: true }),
      { status: 400, body: { error: "'log_s' must be a number of seconds >= 0" } },
    ]);
    await w.refreshLoopLagSetting();
    await w.saveLoopLagSetting({ log_s: 5 });
    const card = w.loopLagSettingCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("must be a number")),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved threshold", byId(card, "loop-lag-log-s").value === "1");
    check("a refused PUT leaves the controls usable", byId(card, "loop-lag-sample").disabled === false);
  }

  if (failures) {
    console.log(`looplagsetting_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("looplagsetting_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
