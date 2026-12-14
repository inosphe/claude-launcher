/* The Settings card for the session memory watch (daemon.session_memory_*),
   run against stub nodes.

   GET /api/session-memory-setting answers {watch, kill_guard, limit_mb,
   system_pct, hard_limit_mb, defaults, ranges, hard_limit, used_pct, sessions,
   recent}; PUT saves and answers the same shape. Checked: "Reading..." first;
   the fields follow the saved values; the checkbox sends PUT {watch}; the
   kill-guard checkbox follows `kill_guard` both ways (`true` and `false` --
   asserting one side leaves the field's default invisible, claunch-uvo8y), an
   answer whose body omits the key still answers a checked box (that reading is
   what `!!data.kill_guard` would reverse, claunch-uvo8y.1), and
   sends PUT {kill_guard} alone; Save sends the three numbers; a value out of
   its range or a hard limit below the per-session limit is refused in the page
   without a PUT; a refused PUT shows the error and keeps the saved values; the
   hard limit's backend and the largest trees and recent actions are shown. */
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

const answer = (over = {}) => ({
  status: 200,
  body: Object.assign({
    watch: true, kill_guard: true, limit_mb: 8192, system_pct: 90, hard_limit_mb: 16384,
    defaults: { watch: true, limit_mb: 8192, system_pct: 90, hard_limit_mb: 16384 },
    ranges: { limit_mb: [256, 1048576], system_pct: [50, 100], hard_limit_mb: [0, 1048576] },
    hard_limit: { backend: "systemd-scope", available: true, reason: "" },
    used_pct: 42.5, sessions: [], recent: [],
  }, over),
});

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Session memory watch -- daemon.session_memory_watch",
                     "/* Retries of the daemon's own LLM calls");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { sessionMemorySetting, sessionMemoryCard, refreshSessionMemorySetting, " +
    "saveSessionMemorySetting };")(
    node, { createElement: (tag) => node(tag) }, api, () => {}, true);
  return { w, calls };
}

const allText = (card) => all(card).map((n) => n.text).join("\n");

(async () => {
  {
    const { w } = build([]);
    const card = w.sessionMemoryCard();
    check("before the first answer the card is reading", texts(card).includes("Reading…"), texts(card));
    check("no field before the first answer", !byId(card, "session-memory-limit-mb"));
  }

  {
    const { w, calls } = build([answer()]);
    await w.refreshSessionMemorySetting();
    check("refresh is a GET of the setting",
          calls[0].url === "/api/session-memory-setting" && calls[0].method === "GET", calls);
    const card = w.sessionMemoryCard();
    check("the checkbox follows the saved switch", byId(card, "session-memory-watch").checked === true);
    check("the per-session field shows the saved limit",
          byId(card, "session-memory-limit-mb").value === "8192");
    check("the machine field shows the saved share",
          byId(card, "session-memory-system-pct").value === "90");
    check("the hard limit field shows the saved limit",
          byId(card, "session-memory-hard-limit-mb").value === "16384");
    check("the hard limit field accepts 0 (off)", byId(card, "session-memory-hard-limit-mb").min === "0");
    check("the defaults are named",
          texts(card).includes("Defaults: per-session 8192 MB, machine 90%, hard limit 16384 MB."),
          texts(card));
    check("the backend is named",
          texts(card).includes("Hard limit on this platform: systemd-scope (available)."), texts(card));
    check("the card says the change needs no restart",
          texts(card).some((t) => /without a restart/.test(t)), texts(card));
  }

  {
    const { w } = build([answer({
      hard_limit: { backend: "none", available: false, reason: "no limit here" },
      sessions: [{ session: "s1", bytes: 2147483648, peak_bytes: 4294967296, peak_at: 1 }],
      recent: [{ at: 1, session: "s1", pid: 42, cmd: "node x.js", rss: 9663676416,
                 tree: 10737418240, reason: "session_limit", ended: true }],
    })]);
    await w.refreshSessionMemorySetting();
    const card = w.sessionMemoryCard();
    const text = allText(card);
    check("an unavailable backend says why and that the watch alone holds",
          /not available \(none: no limit here\)/.test(text) && /watch alone/.test(text), text);
    check("a tree is listed now and at its peak", /s1: 2\.0 GB now, 4\.0 GB peak/.test(text), text);
    check("an ended process is listed", /ended pid 42 \(9\.0 GB\) node x\.js \[session_limit\]/.test(text), text);
  }

  {
    const { w, calls } = build([answer(), answer({ watch: false })]);
    await w.refreshSessionMemorySetting();
    const box = byId(w.sessionMemoryCard(), "session-memory-watch");
    box.checked = false;
    fire(box, "change");
    await tick();
    check("the checkbox sends PUT {watch: false} and nothing else",
          calls[1] && calls[1].method === "PUT"
          && JSON.stringify(calls[1].body) === JSON.stringify({ watch: false }), calls);
    check("after the PUT the checkbox is off",
          byId(w.sessionMemoryCard(), "session-memory-watch").checked === false);
  }

  {
    const on = build([answer({ kill_guard: true })]);
    await on.w.refreshSessionMemorySetting();
    check("kill_guard: true answers a checked kill-guard box",
          byId(on.w.sessionMemoryCard(), "session-memory-kill-guard").checked === true,
          byId(on.w.sessionMemoryCard(), "session-memory-kill-guard"));
  }

  {
    const off = build([answer({ kill_guard: false })]);
    await off.w.refreshSessionMemorySetting();
    const card = off.w.sessionMemoryCard();
    const box = byId(card, "session-memory-kill-guard");
    check("kill_guard: false answers an unchecked kill-guard box",
          box.checked === false, box);
    box.checked = true;
    fire(box, "change");
    await tick();
    check("the kill-guard box sends PUT {kill_guard: true} and nothing else",
          off.calls[1] && off.calls[1].method === "PUT"
          && JSON.stringify(off.calls[1].body) === JSON.stringify({ kill_guard: true }),
          off.calls);
  }

  {
    // "the key is absent" and "the key is false" are different inputs.
    // `app.js:54700`'s `killGuard: data.kill_guard !== false` reads an absent
    // key as ON (`undefined !== false`); reversing it to `!!data.kill_guard`
    // would read it as OFF, and the two branches above cannot catch that --
    // both hand the key over explicitly. Only an answer whose body omits the
    // key separates the two readings (claunch-uvo8y.1).
    const missing = answer();
    delete missing.body.kill_guard;
    const abs = build([missing]);
    await abs.w.refreshSessionMemorySetting();
    check("kill_guard: an answer without the key still answers a checked kill-guard box",
          byId(abs.w.sessionMemoryCard(), "session-memory-kill-guard").checked === true,
          byId(abs.w.sessionMemoryCard(), "session-memory-kill-guard"));
  }

  {
    const { w, calls } = build([answer(), answer({ limit_mb: 4096, system_pct: 85, hard_limit_mb: 0 })]);
    await w.refreshSessionMemorySetting();
    const card = w.sessionMemoryCard();
    byId(card, "session-memory-limit-mb").value = "4096";
    byId(card, "session-memory-system-pct").value = "85";
    byId(card, "session-memory-hard-limit-mb").value = "0";
    fire(button(card), "click");
    await tick();
    check("Save sends the three numbers",
          calls[1] && calls[1].method === "PUT" && JSON.stringify(calls[1].body)
            === JSON.stringify({ limit_mb: 4096, system_pct: 85, hard_limit_mb: 0 }), calls);
    check("after the PUT the hard limit field shows 0",
          byId(w.sessionMemoryCard(), "session-memory-hard-limit-mb").value === "0");
  }

  for (const [id, bad] of [["session-memory-limit-mb", "100"], ["session-memory-system-pct", "101"],
                           ["session-memory-hard-limit-mb", "-1"], ["session-memory-limit-mb", "abc"],
                           ["session-memory-hard-limit-mb", "4096"]]) {
    const { w, calls } = build([answer()]);
    await w.refreshSessionMemorySetting();
    const card = w.sessionMemoryCard();
    byId(card, id).value = bad;
    fire(button(card), "click");
    await tick();
    check(`${id}=${bad} sends no PUT`, calls.length === 1, calls);
    check(`${id}=${bad} shows an error`,
          w.sessionMemoryCard().children.some((c) => c.cls === "error"),
          w.sessionMemoryCard().children.map((c) => c.text));
  }

  {
    const { w } = build([answer(), { status: 400, body: { error: "'limit_mb' must be between 256 and 1048576" } }]);
    await w.refreshSessionMemorySetting();
    await w.saveSessionMemorySetting({ limit_mb: 1 });
    const card = w.sessionMemoryCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("between 256")),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved limit", byId(card, "session-memory-limit-mb").value === "8192");
    check("a refused PUT leaves the controls usable", button(card).disabled === false);
  }

  if (failures) {
    console.log(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("sessionmemorysetting_check: ok");
})().catch((err) => { console.error(err); process.exit(1); });
