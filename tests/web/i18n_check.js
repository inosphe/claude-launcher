/* The web UI message catalog (static/i18n.js) and the call sites that read it
   (claunch-2ybw3.13).

   What is checked:
   - every entry has a non-empty en and ko, and both name the same
     {placeholders}: a Korean text that drops one shows the raw "{name}" to
     nobody's notice, since the English side still renders;
   - every literal key app.js passes to tx() and search-anything.js passes to
     tr() is in the catalog, and every catalog entry is read by one of them or
     by a table-driven call site below (a key nobody reads is a translation
     nobody sees, and it goes stale without a sound);
   - the table-driven call sites (window enforcement rows, reduce rows, the
     provider form's notes, mesh strategy types, keyboard help rows) find an
     entry for every row of their table, and its en is the row's own text;
   - lookup order: the chosen language, then en, then the call site's
     original, then the key; ko is the default; an unknown language is
     refused; {name} fills from vars and an unknown name stays as written;
   - a localStorage that throws on read and write leaves ko, and setLang still
     switches the running page. */
const fs = require("fs");
const path = require("path");
const assert = require("node:assert/strict");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const i18nSrc = fs.readFileSync(path.join(STATIC, "i18n.js"), "utf8");
const app = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const search = fs.readFileSync(path.join(STATIC, "search-anything.js"), "utf8");

// A fresh copy of the catalog on a given global object.
function load(root) {
  new Function("globalThis", "window", "self", i18nSrc)(root, root, root);
  return root.L10N;
}

const L10N = load({});
const CATALOG = L10N.CATALOG;
const keys = Object.keys(CATALOG);
assert(keys.length > 100, `the catalog holds ${keys.length} entries`);

// --- entries -------------------------------------------------------------
const names = (s) => [...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
for (const key of keys) {
  const entry = CATALOG[key];
  for (const lang of L10N.LANGS) {
    assert(typeof entry[lang] === "string" && entry[lang].trim(), `${key}: empty ${lang}`);
  }
  assert.deepEqual(names(entry.ko), names(entry.en), `${key}: ko and en name different placeholders`);
}

// --- call sites ----------------------------------------------------------
const literal = new Set([
  ...[...app.matchAll(/\btx\("([^"]+)"/g)].map((m) => m[1]),
  ...[...search.matchAll(/\btr\("([^"]+)"/g)].map((m) => m[1]),
]);
for (const key of literal) assert(key in CATALOG, `call site reads a key the catalog lacks: ${key}`);

// The table-driven sites: slice each table out of app.js and build the keys
// the call site will ask for, with the text it passes as the fallback.
function table(name) {
  const at = app.indexOf(`const ${name} = [`);
  assert(at >= 0, `app.js has no ${name}`);
  return app.slice(at, app.indexOf("\n];", at) + 3);
}
const TABLES = ["WINDOW_ENFORCEMENT_ROWS", "REDUCE_SETTINGS_ROWS", "PROVIDER_FORM_FIELDS",
  "MESH_STRATEGY_TYPES", "RAIL_CARD_KEYS", "KEY_HELP_EXTRA", "NOTICE_DELIVERY_KIND_NOTES",
  "WINDOW_LIMIT_GROUPS", "WINDOW_LIMIT_ROWS"];
const t = new Function(TABLES.map(table).join("\n") + `\nreturn {${TABLES.join(",")}};`)();
// The function's own source, cut at its closing brace by counting braces.
// Searching for a "\n}\n" line does not survive a CRLF checkout (claunch-5xqhd.1):
// there is no "\n}\n" in it, so the slice came back empty. Brace depth does not
// care which line ending the checkout has. The table-driven harnesses already
// cut this way (see autocompact_check.js's slice()).
function slice(name, src = app) {
  const start = src.indexOf(`function ${name}(`);
  assert(start >= 0, `app.js has no ${name}`);
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let i = body; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") {
      depth--;
      if (!depth) return src.slice(start, i + 1);
    }
  }
  throw new Error(`unbalanced ${name}`);
}
const keyHelpSrc = slice("keyHelpId");
const keyHelpId = new Function(keyHelpSrc + "\nreturn keyHelpId;")();

// The cut must not care which line ending the checkout has (claunch-5xqhd.1):
// the same function comes out of an all-CRLF and an all-LF copy of app.js, and
// it is the whole function — a slice that stops early would silently take the
// table keys' text with it.
const lf = (s) => s.replace(/\r\n/g, "\n");
assert(keyHelpSrc.startsWith("function keyHelpId("), "the keyHelpId slice starts at the function");
assert(keyHelpSrc.trimEnd().endsWith("}"), "the keyHelpId slice ends at its closing brace");
assert(keyHelpSrc.includes("settings.keyHelp."), "the keyHelpId slice carries the body");
assert.equal(
  lf(slice("keyHelpId", app.replace(/\r?\n/g, "\r\n"))),
  lf(slice("keyHelpId", app.replace(/\r?\n/g, "\n"))),
  "the keyHelpId slice differs between a CRLF and an LF app.js",
);

const dynamic = new Map(); // key -> the original text the call site falls back to
for (const [k, , , note] of t.WINDOW_ENFORCEMENT_ROWS) dynamic.set(`settings.windowEnforcement.row.${k}`, note);
for (const [k, kind, label, note, , , , choices] of t.REDUCE_SETTINGS_ROWS) {
  dynamic.set(`settings.reduceSettings.row.${k}`, note);
  if (kind === "select") {
    dynamic.set(`settings.reduceSettings.label.${k}`, label);
    for (const choice of choices) {
      dynamic.set(`settings.reduceSettings.option.${k}.${choice.value}`, choice.label);
    }
  }
}
for (const f of t.PROVIDER_FORM_FIELDS) if (f.note) dynamic.set(`settings.providerForm.note.${f.key}`, f.note);
for (const [type, what] of t.MESH_STRATEGY_TYPES) dynamic.set(`settings.meshStrategy.type.${type}`, what);
for (const [kind, what] of t.NOTICE_DELIVERY_KIND_NOTES) dynamic.set(`settings.noticeDelivery.kind.${kind}`, what);
for (const [group, title] of t.WINDOW_LIMIT_GROUPS) dynamic.set(`window.limits.group.${group}`, title);
for (const [key, , name, note] of t.WINDOW_LIMIT_ROWS) {
  dynamic.set(`window.limit.${key}.name`, name);
  dynamic.set(`window.limit.${key}.note`, note);
}
for (const [group, rows] of [["rail", t.RAIL_CARD_KEYS], ["page", t.KEY_HELP_EXTRA]]) {
  for (const r of rows) {
    dynamic.set(`${keyHelpId(group, r.label)}.what`, r.what);
    dynamic.set(`${keyHelpId(group, r.label)}.when`, r.when);
  }
}
// The chart group's own Enter row; its other rows are the rail's (group "rail").
const enter = keyHelpId("chart", "Enter / Space");
assert(app.includes('{ label: "Enter / Space", what: "open the session (rail) or select the row (#/chart)"'));
dynamic.set(`${enter}.what`, "open the session (rail) or select the row (#/chart)");
dynamic.set(`${enter}.when`, "any row");
assert(dynamic.size > 40, `table-driven keys: ${dynamic.size}`);
for (const [key, original] of dynamic) {
  assert(key in CATALOG, `table row without a catalog entry: ${key}`);
  assert.equal(CATALOG[key].en, original, `${key}: en drifted from the table's text`);
}

// Delivery preset names (claunch-cl3tg): deliveryPresetBar asks for
// tx(`settings.deliveryPreset.name.${name}`) for every name in the one-line
// DELIVERY_PRESETS table, and for "custom", the value the bar shows when the
// daemon matches neither preset (`opts.current || "custom"`). Those call sites
// fall back to the bare name, so the keys have no table text for the en drift
// check above; they are counted as read and nothing more. Only these names are
// credited: a catalog entry for a name outside the table stays unread.
const presetDecl = app.match(/^const DELIVERY_PRESETS = (\[[^\]\n]*\]);\r?$/m);
assert(presetDecl, "app.js has no one-line DELIVERY_PRESETS table");
const PRESETS = JSON.parse(presetDecl[1]);
assert(PRESETS.length >= 1 && PRESETS.every((n) => typeof n === "string" && n),
  `DELIVERY_PRESETS: ${presetDecl[1]}`);
assert(app.includes("tx(`settings.deliveryPreset.name.${name}`"),
  "app.js no longer reads settings.deliveryPreset.name.${name}");
assert(app.includes('opts.current || "custom"'), "deliveryPresetBar no longer falls back to \"custom\"");
assert(app.includes("tx(`settings.deliveryPreset.name.${current}`"),
  "the preset badge no longer reads settings.deliveryPreset.name.${current}");
const presetNames = [...PRESETS, "custom"].map((n) => `settings.deliveryPreset.name.${n}`);
for (const key of presetNames) assert(key in CATALOG, `preset name without a catalog entry: ${key}`);

// Pool reason phrases (claunch-gwc65): poolReasonText asks for
// tx(`pool.reason.${item.code}`, ...) with the gate code of an unassignable
// worker. The codes are the one-line POOL_WORKER_ROW_CODES set. Like the preset
// names above, the call site falls back to the daemon's own words, so the keys
// are counted as read and nothing more. Only those codes are credited.
const reasonDecl = app.match(/^const POOL_WORKER_ROW_CODES = new Set\((\[[^\]\n]*\])\);\r?$/m);
assert(reasonDecl, "app.js has no one-line POOL_WORKER_ROW_CODES set");
const REASON_CODES = JSON.parse(reasonDecl[1]);
assert(REASON_CODES.length >= 1 && REASON_CODES.every((n) => typeof n === "string" && n),
  `POOL_WORKER_ROW_CODES: ${reasonDecl[1]}`);
assert(app.includes("tx(`pool.reason.${item.code}`"),
  "app.js no longer reads pool.reason.${item.code}");
const reasonKeys = REASON_CODES.map((c) => `pool.reason.${c}`);
for (const key of reasonKeys) assert(key in CATALOG, `pool reason without a catalog entry: ${key}`);

const read = new Set([...literal, ...dynamic.keys(), ...presetNames, ...reasonKeys]);
const unread = keys.filter((k) => !read.has(k));
assert.deepEqual(unread, [], "catalog entries no call site reads");

// --- lookup order --------------------------------------------------------
const store = new Map();
const ok = load({ localStorage: {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
} });
ok.CATALOG["t.both"] = { en: "English", ko: "한국어" };
ok.CATALOG["t.en"] = { en: "English only" };
ok.CATALOG["t.vars"] = { en: "{n} of {m}", ko: "{m} 중 {n}" };
assert.equal(ok.lang(), "ko", "ko by default");
assert.equal(ok.tx("t.both"), "한국어");
assert.equal(ok.tx("t.en"), "English only", "no ko: en");
assert.equal(ok.tx("t.none", null, "the original"), "the original", "no entry: the call site's text");
assert.equal(ok.tx("t.none"), "t.none", "nothing at all: the key");
assert.equal(ok.tx("t.vars", { n: 1, m: 2 }), "2 중 1");
assert.equal(ok.tx("t.vars", { n: 1 }), "{m} 중 1", "an unfilled placeholder stays as written");
assert.equal(ok.setLang("fr"), false, "an unknown language is refused");
assert.equal(ok.lang(), "ko");
assert.equal(ok.setLang("en"), true);
assert.equal(store.get(L10N.STORAGE_KEY), "en", "the choice is kept");
assert.equal(ok.tx("t.both"), "English");
assert.equal(ok.tx("t.vars", { n: 1, m: 2 }), "1 of 2");
// A stored value nobody knows reads as the default.
store.set(L10N.STORAGE_KEY, "xx");
assert.equal(load({ localStorage: { getItem: (k) => store.get(k), setItem() {} } }).lang(), "ko");
// A kept choice is read by the next page.
store.set(L10N.STORAGE_KEY, "en");
assert.equal(load({ localStorage: { getItem: (k) => store.get(k), setItem() {} } }).lang(), "en");

// --- refused storage -----------------------------------------------------
const deny = () => { throw new Error("denied"); };
const locked = load({ localStorage: { getItem: deny, setItem: deny } });
assert.equal(locked.lang(), "ko", "throwing reads: ko");
assert.equal(locked.setLang("en"), true, "throwing writes do not refuse the choice");
assert.equal(locked.lang(), "en", "the choice holds for the running page");
const getterThrows = {};
Object.defineProperty(getterThrows, "localStorage", { get: deny });
const noAccess = load(getterThrows);
assert.equal(noAccess.lang(), "ko", "a throwing localStorage getter: ko");
assert.equal(noAccess.setLang("en"), true);
assert.equal(load({}).lang(), "ko", "no localStorage at all: ko");

console.log(`ok i18n_check (${keys.length} entries, ${literal.size} literal + ${dynamic.size} table keys)`);
