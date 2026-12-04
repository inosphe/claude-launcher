/* The Settings card for daemon.hold_until_clock / daemon.hold_until_interval
   (claunch-wq4z6.1), run against stub nodes.

   GET /api/hold-until-setting answers {clock, interval, default_clock,
   default_interval, min_interval}; PUT {clock} and/or {interval} saves and
   answers the same shape. Checked: "Reading..." first; the checkbox and the
   seconds field follow the saved values; the checkbox sends PUT {clock};
   Save sends PUT {interval}; an interval that is not a number >= the floor is
   refused in the page without a PUT; a refused PUT shows the error and keeps
   the saved values; the card says the change needs no restart. */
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
    min: "", step: "",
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

const answer = (clock, interval) => ({
  status: 200,
  body: { clock, interval, default_clock: true, default_interval: 60, min_interval: 5 },
});

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* HOLD-UNTIL clock (claunch-wq4z6.1)",
                     "/* Event loop stall log (claunch-1o4bz.4)");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { holdUntilSetting, holdUntilCard, refreshHoldUntilSetting, saveHoldUntilSetting };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true);
  return { w, calls };
}

(async () => {
  {
    const { w } = build([]);
    const card = w.holdUntilCard();
    check("before the first answer the card is reading", texts(card).includes("Reading…"), texts(card));
    check("no field before the first answer",
          !byId(card, "hold-until-clock") && !byId(card, "hold-until-interval"));
  }

  {
    const { w, calls } = build([answer(true, 60)]);
    await w.refreshHoldUntilSetting();
    check("refresh is a GET of the setting",
          calls[0].url === "/api/hold-until-setting" && calls[0].method === "GET", calls);
    const card = w.holdUntilCard();
    check("the checkbox follows the saved clock", byId(card, "hold-until-clock").checked === true);
    check("the seconds field shows the saved interval", byId(card, "hold-until-interval").value === "60");
    check("the seconds field carries the floor", byId(card, "hold-until-interval").min === "5");
    check("the defaults and the floor are named",
          texts(card).includes("Defaults: on, 60s. Shortest: 5s."), texts(card));
    check("the card says the change needs no restart",
          texts(card).some((t) => /without a restart/.test(t)), texts(card));
  }

  {
    const { w, calls } = build([answer(true, 60), answer(false, 60)]);
    await w.refreshHoldUntilSetting();
    const card = w.holdUntilCard();
    const box = byId(card, "hold-until-clock");
    box.checked = false;
    fire(box, "change");
    await tick();
    check("the checkbox sends PUT {clock: false} and nothing else",
          calls[1] && calls[1].method === "PUT"
          && JSON.stringify(calls[1].body) === JSON.stringify({ clock: false }), calls);
    check("after the PUT the checkbox is off", byId(w.holdUntilCard(), "hold-until-clock").checked === false);
    check("the interval is untouched by the switch",
          byId(w.holdUntilCard(), "hold-until-interval").value === "60");
  }

  {
    const { w, calls } = build([answer(true, 60), answer(true, 15)]);
    await w.refreshHoldUntilSetting();
    const card = w.holdUntilCard();
    byId(card, "hold-until-interval").value = "15";
    fire(button(card), "click");
    await tick();
    check("Save sends PUT {interval: 15} and nothing else",
          calls[1] && calls[1].method === "PUT"
          && JSON.stringify(calls[1].body) === JSON.stringify({ interval: 15 }), calls);
    check("after the PUT the field shows 15", byId(w.holdUntilCard(), "hold-until-interval").value === "15");
  }

  for (const bad of ["4", "0", "-3", "abc", "", "Infinity"]) {
    const { w, calls } = build([answer(true, 60)]);
    await w.refreshHoldUntilSetting();
    const card = w.holdUntilCard();
    byId(card, "hold-until-interval").value = bad;
    fire(button(card), "click");
    await tick();
    check(`interval ${JSON.stringify(bad)} sends no PUT`, calls.length === 1, calls);
    check(`interval ${JSON.stringify(bad)} shows an error naming the floor`,
          w.holdUntilCard().children.some((c) => c.cls === "error" && c.text.includes(">= 5")),
          w.holdUntilCard().children.map((c) => c.text));
  }

  {
    const { w } = build([
      answer(true, 60),
      { status: 400, body: { error: "'interval' must be at least 5 seconds" } },
    ]);
    await w.refreshHoldUntilSetting();
    await w.saveHoldUntilSetting({ interval: 1 });
    const card = w.holdUntilCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("at least 5 seconds")),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved interval", byId(card, "hold-until-interval").value === "60");
    check("a refused PUT keeps the saved switch", byId(card, "hold-until-clock").checked === true);
    check("a refused PUT leaves the controls usable",
          button(card).disabled === false && byId(card, "hold-until-clock").disabled === false);
  }

  if (failures) {
    console.log(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("holduntilsetting_check: ok");
})().catch((err) => { console.error(err); process.exit(1); });
