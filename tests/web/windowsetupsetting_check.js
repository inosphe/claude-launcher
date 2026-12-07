/* The Settings card for daemon.window_setup (claunch-fdb2r), run against stub
   nodes.

   GET /api/window-setup-setting answers {enabled, default}; PUT {enabled}
   saves and answers the same shape. Checked: "Reading..." first; the checkbox
   follows the saved value; the checkbox sends PUT {enabled}; a refused PUT
   shows the error and keeps the saved value; the card names the setting key
   and the default. */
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
    children: [], on: {}, checked: false, disabled: false, id: "", type: "",
    appendChild(c) { this.children.push(c); return c; },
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
const fire = (n, ev) => (n.on[ev] || []).forEach((fn) => fn());
const tick = () => new Promise((r) => setTimeout(r, 0));
const answer = (enabled) => ({ status: 200, body: { enabled, default: false } });

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Tree setup before a test run (claunch-fdb2r)",
                     "/* HOLD-UNTIL clock (claunch-wq4z6.1)");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { windowSetupSetting, windowSetupCard, refreshWindowSetupSetting, saveWindowSetupSetting };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true);
  return { w, calls };
}

(async () => {
  {
    const { w } = build([]);
    const card = w.windowSetupCard();
    check("before the first answer the card is reading", texts(card).includes("Reading…"), texts(card));
    check("no checkbox before the first answer", !byId(card, "window-setup-enabled"));
  }

  {
    const { w, calls } = build([answer(true)]);
    await w.refreshWindowSetupSetting();
    check("refresh is a GET of the setting",
          calls[0].url === "/api/window-setup-setting" && calls[0].method === "GET", calls);
    const card = w.windowSetupCard();
    check("the checkbox follows the saved value", byId(card, "window-setup-enabled").checked === true);
    check("the default is named", texts(card).includes("Default: off."), texts(card));
    check("the card names the setting key",
          texts(card).some((t) => t.includes("daemon.window_setup")), texts(card));
  }

  {
    const { w, calls } = build([answer(false), answer(true)]);
    await w.refreshWindowSetupSetting();
    const box = byId(w.windowSetupCard(), "window-setup-enabled");
    box.checked = true;
    fire(box, "change");
    await tick();
    check("the checkbox sends PUT {enabled: true}",
          calls[1] && calls[1].method === "PUT"
          && JSON.stringify(calls[1].body) === JSON.stringify({ enabled: true }), calls);
    check("after the PUT the checkbox is on",
          byId(w.windowSetupCard(), "window-setup-enabled").checked === true);
  }

  {
    const { w } = build([answer(false), { status: 400, body: { error: "give 'enabled' (boolean)" } }]);
    await w.refreshWindowSetupSetting();
    await w.saveWindowSetupSetting("yes");
    const card = w.windowSetupCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("boolean")),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved value", byId(card, "window-setup-enabled").checked === false);
    check("a refused PUT leaves the checkbox usable",
          byId(card, "window-setup-enabled").disabled === false);
  }

  if (failures) {
    console.log(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("windowsetupsetting_check: ok");
})().catch((err) => { console.error(err); process.exit(1); });
