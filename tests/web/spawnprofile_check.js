/* The Profile row's inherit entry, and the tab that takes it away.

   A form opened under a parent stands its Profile row on "" — the
   "(inherit the parent's profile: X)" entry — and the Harness row on ""
   too. Opening the same box's New session tab drops the parent, and with it
   that entry: the row has to name a profile of its own.

   It names X. The answer the person gave is "whatever the parent runs", and
   X is what that was; the tab did not change the answer. Falling to the
   list's first entry instead made a parent on `nc` become `codex` (a
   profile sorted above it, and the Harness row followed it to the codex
   harness) — a profile the person never picked.

   A <select> does part of this itself: when the selected option is removed
   it selects the first one, so a check written after the removal reads an
   answered row either way. That is what this harness pins, along with the
   answer chosen: the fallback is the profile the entry stood for.

   Runs the real syncSpawnProfileRow sliced out of app.js against a stub
   <select>, like the other *_check.js harnesses. No browser. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");

let failures = 0;
function check(label, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) return;
  failures++;
  console.error(`FAIL ${label}\n  got  ${g}\n  want ${w}`);
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

const baseProfileName = (selector) => String(selector || "").split(":", 1)[0];

/* A <select> reduced to what the row uses: an ordered option list whose
   `value` follows the selected option, and the browser's own rule that
   removing the selected option selects the first one. */
/* `new Option(text, value)` — the DOM's argument order. */
class Option {
  constructor(textContent, value, disabled = false) {
    this.textContent = textContent;
    this.value = value;
    this.disabled = disabled;
  }
}
function select(options) {
  const sel = {
    options,
    _index: 0,
    _inheritProfile: undefined,
    get value() {
      const at = sel.options[sel._index];
      return at ? at.value : "";
    },
    set value(v) {
      const at = sel.options.findIndex((o) => o.value === v);
      if (at >= 0) sel._index = at;
    },
    get selectedIndex() { return sel._index; },
    insertBefore(option, ref) {
      const at = ref ? sel.options.indexOf(ref) : sel.options.length;
      sel.options.splice(at < 0 ? sel.options.length : at, 0, option);
      if (sel._index >= (at < 0 ? sel.options.length : at)) sel._index++;
    },
    remove(at) {
      const wasSelected = at === sel._index;
      sel.options.splice(at, 1);
      if (wasSelected) sel._index = sel.options.length ? 0 : -1;
      else if (at < sel._index) sel._index--;
    },
  };
  return sel;
}

const syncSpawnProfileRow = eval(`(${slice("syncSpawnProfileRow")})`);

/* The list refreshProfiles builds, as the form shows it: names, sorted. */
const list = (names) => names.map((n) => new Option(n, n));

const rowOf = (sel) => ({
  value: sel.value,
  label: (sel.options.find((o) => o.value === "") || {}).textContent,
  selected: (sel.options[sel._index] || {}).value,
});

/* ---- under a parent: the inherit entry --------------------------------- */
{
  const sel = select(list(["aaa", "nc", "codex"]));
  const f = { profile: sel };
  syncSpawnProfileRow(f, { name: "w1", profile: "nc" });
  check("a child's row stands on the parent's profile", rowOf(sel),
        { value: "", label: "(inherit the parent's profile: nc)", selected: "" });
  check("...and remembers what that stood for", sel._inheritProfile, "nc");
}

/* ---- the tab that drops the parent ------------------------------------- */
/* The list starts with a profile that sorts above the parent's: the answer
   is the parent's profile, not the list's first entry. */
{
  const sel = select([new Option("(inherit the parent's profile: nc)", ""),
                      ...list(["aaa", "nc", "codex"])]);
  sel._inheritProfile = "nc";
  syncSpawnProfileRow({ profile: sel }, null);
  check("the New tab names the profile the inherit entry stood for",
        rowOf(sel), { value: "nc", label: undefined, selected: "nc" });
}

/* A qualified session profile ("nc:claude") is the same answer by its base
   name — the row's values are base names. */
{
  const sel = select([new Option("(inherit the parent's profile: nc:claude)", ""),
                      ...list(["aaa", "nc"])]);
  sel._inheritProfile = "nc:claude";
  syncSpawnProfileRow({ profile: sel }, null);
  check("a qualified parent profile lands on its base name", sel.value, "nc");
}

/* A profile the list no longer offers (retired, or not selectable): the row
   cannot name it, so the first entry it can take is the answer. */
{
  const sel = select([new Option("(inherit the parent's profile: gone)", ""),
                      ...list(["aaa", "nc"])]);
  sel._inheritProfile = "gone";
  syncSpawnProfileRow({ profile: sel }, null);
  check("a retired parent profile falls to the first entry", sel.value, "aaa");
}
{
  const sel = select([new Option("(inherit the parent's profile: nc)", ""),
                      new Option("aaa", "aaa", true), new Option("nc", "nc")]);
  sel._inheritProfile = "nc";
  syncSpawnProfileRow({ profile: sel }, null);
  check("a disabled entry is not a fallback either", sel.value, "nc");
}

/* ---- a row the person answered is left alone --------------------------- */
{
  const sel = select([new Option("(inherit the parent's profile: nc)", ""),
                      ...list(["aaa", "nc", "codex"])]);
  sel._inheritProfile = "nc";
  sel.value = "codex";           // the operator picked one from the list
  syncSpawnProfileRow({ profile: sel }, null);
  check("an answer the person made survives the tab", sel.value, "codex");
}

/* ---- back under a parent: the entry comes back ------------------------- */
{
  const sel = select(list(["aaa", "nc"]));
  sel.value = "nc";
  syncSpawnProfileRow({ profile: sel }, { name: "w1", profile: "nc" });
  check("a parent again puts the inherit entry back, on top",
        [sel.options[0].value, rowOf(sel).value], ["", ""]);
}

if (failures) {
  console.error(`\n${failures} failure(s)`);
  process.exit(1);
}
console.log("spawnprofile_check: ok");
