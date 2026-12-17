/* The Settings card for the reminder/reply reduction and compaction keys
   (claunch-2ybw3.9), run against stub nodes.

   GET /api/reduce-settings answers {values, defaults}; PUT {values: {key:
   value}} saves and answers the same shape. What is checked: "reading…"
   before the first answer; one row per key, each with its default and a
   note; boxes and fields follow the saved values; a toggle sends PUT with
   that one key; a number Save sends PUT with the number; a value out of
   range or not whole (for a whole-number key) is refused in the page
   without a PUT; after the PUT the card shows the answer's values; a
   refused PUT shows the error and keeps the saved values. */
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
    dataset: {},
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
const input = (card, key) => all(card).find((n) => n.tag === "input" && n.dataset.setting === key);
const select = (card, key) => all(card).find((n) => n.tag === "select" && n.dataset.setting === key);
const control = (card, key) => input(card, key) || select(card, key);
const saveBtn = (card, key) => all(card).find((n) => n.tag === "button" && n.dataset.setting === key);
const rows = (card) => card.children.filter((c) => c.cls === "reduce-settings-row");
function label(n) {
  if (typeof n === "string") return n;
  return (n.text || "") + (n.children || []).map(label).join("");
}
const fire = (n, ev) => (n.on[ev] || []).forEach((fn) => fn());
const tick = () => new Promise((r) => setTimeout(r, 0));

const DEFAULTS = {
  session_reminder_reduce: false, session_reminder_full_every: 8,
  flow_reply_reduce: false, flow_reply_full_every: 8, flow_reply_schema: "v2",
  "compaction.hook": true, "compaction.pty": true, "compaction.ctxsize": true,
  "compaction.ctx_drop": 0.3, "compaction.ctx_cooltime": 300.0, "compaction.measure": false,
  cflow2_renudge_interval: 600.0, cflow2_fork_queue_max: 600.0,
  cflow2_fork_callee_max: 1800.0,
};
// The thread tool and limit keys (claunch-2ybw3.16): their own two cards.
const THREAD_DEFAULTS = {
  thread_reply_brief: true, thread_read_context: 5, thread_guest_tail: 10,
  thread_guest_unread: 50, thread_list_excerpt: 160,
};
const LIMIT_DEFAULTS = { restart_wait_timeout: 1800.0, sessions_default_limit: 50 };
Object.assign(DEFAULTS, THREAD_DEFAULTS, LIMIT_DEFAULTS);
const REDUCE_KEYS = Object.keys(DEFAULTS).filter((k) => !(k in THREAD_DEFAULTS) && !(k in LIMIT_DEFAULTS));
const answer = (values) => ({ status: 200, body: { values: { ...DEFAULTS, ...values }, defaults: DEFAULTS } });

function build(answers) {
  const calls = [];
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  // text nodes appended as plain strings by label.append(box, " text")
  const code = slice("/* Reminder and reply reduction (General, claunch-2ybw3.9)",
                     "/* Hide reg.exe from new sessions (General)");
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { reduceSettings, reduceSettingsCard, threadToolSettingsCard, toolLimitSettingsCard, " +
    "refreshReduceSettings, saveReduceSettings };")(
    node,
    { createElement: (tag) => node(tag), createTextNode: (t) => node("#text", "", t) },
    api, () => {}, true);
  return { w, calls };
}

(async () => {
  {
    const { w } = build([]);
    const card = w.reduceSettingsCard();
    check("before the first answer the card is reading", texts(card).includes("reading…"), texts(card));
    check("no inputs before the first answer", !input(card, "session_reminder_reduce"));
  }

  {
    const { w, calls } = build([answer({ flow_reply_reduce: true, flow_reply_full_every: 3 })]);
    await w.refreshReduceSettings();
    check("refresh is a GET of the settings",
          calls[0].url === "/api/reduce-settings" && calls[0].method === "GET", calls);
    const card = w.reduceSettingsCard();
    check("one row per key", rows(card).length === REDUCE_KEYS.length, rows(card).length);
    for (const key of REDUCE_KEYS) {
      check(`an input for ${key}`, !!control(card, key));
    }
    for (const key of [...Object.keys(THREAD_DEFAULTS), ...Object.keys(LIMIT_DEFAULTS)]) {
      check(`the reduction card leaves ${key} to its own card`, !input(card, key));
    }
    check("every row has a note", rows(card).every((r) => r.children.some((c) => c.tag === "p" && c.text)));
    check("a box follows the saved value (on)", input(card, "flow_reply_reduce").checked === true);
    check("a box follows the saved value (off)", input(card, "session_reminder_reduce").checked === false);
    check("a field follows the saved value", input(card, "flow_reply_full_every").value === "3");
    check("a float field shows its value", input(card, "compaction.ctx_drop").value === "0.3");
    const reduceRow = rows(card).find((r) => all(r).some((n) => n.dataset && n.dataset.setting === "session_reminder_reduce"));
    check("a bool row names its default", label(reduceRow).includes("(default off)"), label(reduceRow));
    const everyRow = rows(card).find((r) => all(r).some((n) => n.dataset && n.dataset.setting === "flow_reply_full_every"));
    check("a number row names its default", label(everyRow).includes("(default 8)"), label(everyRow));
    check("range attributes on the whole-number field",
          input(card, "session_reminder_full_every").min === "1"
          && input(card, "session_reminder_full_every").max === "1000", input(card, "session_reminder_full_every"));
  }

  {
    const { w, calls } = build([answer({}), answer({ session_reminder_reduce: true })]);
    await w.refreshReduceSettings();
    const card = w.reduceSettingsCard();
    const box = input(card, "session_reminder_reduce");
    box.checked = true;
    fire(box, "change");
    await tick();
    check("a toggle sends PUT with that one key",
          calls[1] && calls[1].method === "PUT" && calls[1].url === "/api/reduce-settings"
          && JSON.stringify(calls[1].body) === JSON.stringify({ values: { session_reminder_reduce: true } }),
          calls);
    const after = w.reduceSettingsCard();
    check("after the PUT the box shows the saved value", input(after, "session_reminder_reduce").checked === true);
    check("after the PUT the card says saved", texts(after).some((t) => t.startsWith("Saved.")), texts(after));
  }

  {
    const { w, calls } = build([answer({}), answer({ "compaction.ctx_drop": 0.5 })]);
    await w.refreshReduceSettings();
    const card = w.reduceSettingsCard();
    input(card, "compaction.ctx_drop").value = "0.5";
    fire(saveBtn(card, "compaction.ctx_drop"), "click");
    await tick();
    check("a number Save sends PUT with the number",
          calls[1] && calls[1].method === "PUT"
          && calls[1].body.values["compaction.ctx_drop"] === 0.5
          && Object.keys(calls[1].body.values).length === 1, calls);
    check("after the PUT the field shows the saved value",
          input(w.reduceSettingsCard(), "compaction.ctx_drop").value === "0.5");
  }

  for (const [key, bad] of [["session_reminder_full_every", "0"], ["session_reminder_full_every", "2.5"],
                            ["flow_reply_full_every", "-1"], ["compaction.ctx_drop", "0.99"],
                            ["compaction.ctx_cooltime", ""], ["compaction.ctx_cooltime", "abc"]]) {
    const { w, calls } = build([answer({})]);
    await w.refreshReduceSettings();
    const card = w.reduceSettingsCard();
    input(card, key).value = bad;
    fire(saveBtn(card, key), "click");
    await tick();
    check(`${key}=${JSON.stringify(bad)} is refused without a PUT`, calls.length === 1, calls);
    check(`${key}=${JSON.stringify(bad)} shows an error`,
          w.reduceSettingsCard().children.some((c) => c.cls === "error"), key);
  }

  {
    const { w, calls } = build([answer({}), answer({ flow_reply_full_every: 0 })]);
    await w.refreshReduceSettings();
    const card = w.reduceSettingsCard();
    input(card, "flow_reply_full_every").value = "0";
    fire(saveBtn(card, "flow_reply_full_every"), "click");
    await tick();
    check("flow_reply_full_every 0 is allowed", calls[1] && calls[1].body.values.flow_reply_full_every === 0, calls);
  }

  // --- the reply schema select row (claunch-kj99i.2) ----------------------
  {
    const { w } = build([answer({ flow_reply_schema: "v2" })]);
    await w.refreshReduceSettings();
    const card = w.reduceSettingsCard();
    const sel = select(card, "flow_reply_schema");
    check("a select control for flow_reply_schema", !!sel);
    check("the select offers v2 and v3",
          !!sel && JSON.stringify(sel.children.map((o) => o.value)) === JSON.stringify(["v2", "v3"]),
          sel && sel.children.map((o) => o.value));
    check("the select follows the saved value", !!sel && sel.value === "v2", sel && sel.value);
    check("the select options carry their catalog text",
          !!sel && sel.children[0].textContent === "v2 — current reply format"
          && sel.children[1].textContent === "v3 — versioned envelope (cflow2.mcp.v3)",
          sel && sel.children.map((o) => o.textContent));
    const row = rows(card).find((r) => all(r).some((n) => n.dataset && n.dataset.setting === "flow_reply_schema"));
    check("the select row names its default", !!row && label(row).includes("(default v2)"), row && label(row));
    check("the select row carries its label", !!row && label(row).includes("cflow v2 reply schema"), row && label(row));
    check("the select row has a note", !!row && row.children.some((c) => c.tag === "p" && c.text));
    check("the select row says when it applies",
          !!row && all(row).some((n) => n.dataset && n.dataset.applies === "flow_reply_schema"), row && label(row));
  }

  {
    const { w, calls } = build([answer({}), answer({ flow_reply_schema: "v3" })]);
    await w.refreshReduceSettings();
    const card = w.reduceSettingsCard();
    const sel = select(card, "flow_reply_schema");
    sel.value = "v3";
    fire(sel, "change");
    await tick();
    check("a select change sends PUT with that one key",
          calls[1] && calls[1].method === "PUT" && calls[1].url === "/api/reduce-settings"
          && JSON.stringify(calls[1].body) === JSON.stringify({ values: { flow_reply_schema: "v3" } }),
          calls);
    const after = w.reduceSettingsCard();
    check("after the PUT the select shows the saved value",
          select(after, "flow_reply_schema").value === "v3", select(after, "flow_reply_schema").value);
    check("after the PUT the card says saved", texts(after).some((t) => t.startsWith("Saved.")), texts(after));
    check("the other rows are still there after the select save",
          !!input(after, "flow_reply_reduce") && !!input(after, "compaction.ctx_drop"));
  }

  {
    const { w } = build([
      answer({}),
      { status: 400, body: { error: "compaction.ctx_drop must be between 0.01 and 0.95" } },
    ]);
    await w.refreshReduceSettings();
    await w.saveReduceSettings({ "compaction.ctx_drop": 2 });
    const card = w.reduceSettingsCard();
    check("a refused PUT shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("must be between")),
          card.children.map((c) => c.text));
    check("a refused PUT keeps the saved value", input(card, "compaction.ctx_drop").value === "0.3");
    check("a refused PUT leaves the controls usable", input(card, "compaction.hook").disabled === false);
  }

  // --- the thread tool and limit cards (claunch-2ybw3.16) ---------------
  const deep = (card) => all(card).map((n) => n.text).filter(Boolean);
  {
    const { w } = build([answer({ thread_read_context: 7, thread_reply_brief: false,
                                  sessions_default_limit: 0 })]);
    await w.refreshReduceSettings();
    const threads = w.threadToolSettingsCard();
    const limits = w.toolLimitSettingsCard();
    check("the thread card has one row per thread key",
          rows(threads).length === Object.keys(THREAD_DEFAULTS).length, rows(threads).length);
    check("the limit card has one row per limit key",
          rows(limits).length === Object.keys(LIMIT_DEFAULTS).length, rows(limits).length);
    for (const [card, keys] of [[threads, THREAD_DEFAULTS], [limits, LIMIT_DEFAULTS]]) {
      for (const key of Object.keys(keys)) {
        const row = rows(card).find((r) => all(r).some((n) => n.dataset && n.dataset.setting === key));
        check(`${key}: a row with an input`, !!row && !!input(card, key));
        check(`${key}: the row names its default`, !!row && label(row).includes("(default "), row && label(row));
        const applies = row && all(row).find((n) => n.dataset && n.dataset.applies === key);
        check(`${key}: the row says when a save applies`,
              !!applies && applies.text.startsWith("Applies:") && applies.text.includes("No restart"),
              applies && applies.text);
      }
    }
    check("a thread number follows the saved value", input(threads, "thread_read_context").value === "7");
    check("the brief box follows the saved value", input(threads, "thread_reply_brief").checked === false);
    check("the list limit shows 0 (all)", input(limits, "sessions_default_limit").value === "0");
    check("the thread rows say the next thread call",
          deep(threads).some((t) => t.includes("next thread_* tool call")), deep(threads));
    check("the restart row says the next await_daemon_restart",
          deep(limits).some((t) => t.includes("next await_daemon_restart call")), deep(limits));
    check("the list row says the next claunch sessions",
          deep(limits).some((t) => t.includes("next claunch sessions run")), deep(limits));
    check("range attributes on a thread field",
          input(threads, "thread_list_excerpt").min === "20" && input(threads, "thread_list_excerpt").max === "2000");
    const reduceRow = rows(w.reduceSettingsCard())[0];
    check("the reduction card rows say when they apply",
          all(reduceRow).some((n) => n.dataset && n.dataset.applies), label(reduceRow));
  }

  {
    const { w, calls } = build([answer({}), answer({ thread_guest_unread: 20 })]);
    await w.refreshReduceSettings();
    const card = w.threadToolSettingsCard();
    input(card, "thread_guest_unread").value = "20";
    fire(saveBtn(card, "thread_guest_unread"), "click");
    await tick();
    check("a thread Save sends PUT with that one key",
          calls[1] && calls[1].method === "PUT"
          && JSON.stringify(calls[1].body) === JSON.stringify({ values: { thread_guest_unread: 20 } }), calls);
    check("the saved notice shows on the card that saved",
          texts(w.threadToolSettingsCard()).some((t) => t.startsWith("Saved.")));
    check("the saved notice stays off the other cards",
          !texts(w.reduceSettingsCard()).some((t) => t.startsWith("Saved."))
          && !texts(w.toolLimitSettingsCard()).some((t) => t.startsWith("Saved.")));
  }

  for (const [key, bad] of [["thread_read_context", "101"], ["thread_guest_tail", "0"],
                            ["thread_list_excerpt", "19"], ["restart_wait_timeout", "29"],
                            ["sessions_default_limit", "-1"], ["sessions_default_limit", "1.5"]]) {
    const { w, calls } = build([answer({})]);
    await w.refreshReduceSettings();
    const pick = key in THREAD_DEFAULTS ? w.threadToolSettingsCard : w.toolLimitSettingsCard;
    const card = pick();
    input(card, key).value = bad;
    fire(saveBtn(card, key), "click");
    await tick();
    check(`${key}=${JSON.stringify(bad)} is refused without a PUT`, calls.length === 1, calls);
    check(`${key}=${JSON.stringify(bad)} shows the error on its card`,
          pick().children.some((c) => c.cls === "error"), key);
    check(`${key}=${JSON.stringify(bad)} keeps the error off the reduction card`,
          !w.reduceSettingsCard().children.some((c) => c.cls === "error"), key);
  }

  if (failures) {
    console.log(`reducesettings_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("reducesettings_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
