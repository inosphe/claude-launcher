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
    /* What the form hears when the row picks a profile itself: the handlers
       that redraw the harness, model and borrow rows below it. `_onChange`
       stands in for the tracking listener app.js hangs on the form, which
       is what decides whether a change was the person's answer. */
    dispatchEvent(event) {
      const type = (event && event.type) || "change";
      (sel._fired ||= []).push(type);
      // A listener hears the row as the event's target — app.js's own events
      // carry none until a DOM dispatches them, so the stub supplies it here.
      // Without that, a listener that takes "no target" for "not a row"
      // would swallow every change and read green whatever `_seeding` says.
      if (typeof sel._onChange === "function") sel._onChange({ type, target: sel });
      return true;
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

/* ---- the box that never saw a parent: a spawn request's Manual --------- */
/* The request's Manual opens on the New tab, whose row has no inherit entry
   at all: the list is free to put its own first profile there, which is
   `codex`, sorted above the requester's and picked by nobody (gds6-k3r4.1).
   openSessionModal holds the opener's profile on the form, and this first
   pass — before the request's seed lands — is what spends it. */
{
  const sel = select(list(["aaa", "claude", "codex"]));
  const f = { profile: sel, _openerProfile: "claude" };
  syncSpawnProfileRow(f, null);
  check("a request's first screen names the requester's profile",
        sel.value, "claude");
  check("...and the rows below are told to follow it",
        sel._fired, ["change"]);
  check("the hold is spent: from here the row is the person's",
        f._openerProfile, "");
}

/* A qualified session profile ("nc:claude") is the same answer by its base
   name, as on the tab that drops a parent. */
{
  const sel = select(list(["aaa", "nc"]));
  const f = { profile: sel, _openerProfile: "nc:claude" };
  syncSpawnProfileRow(f, null);
  check("a qualified requester profile lands on its base name", sel.value, "nc");
}

/* One shot. The seed that lands after this (a profile the request itself
   named) and anything the person picks are newer words for the row. */
{
  const sel = select(list(["aaa", "claude", "codex"]));
  const f = { profile: sel, _openerProfile: "claude" };
  syncSpawnProfileRow(f, null);
  sel.value = "codex";
  syncSpawnProfileRow(f, null);
  check("a later pass leaves the row where it stands", sel.value, "codex");
}

/* Nothing held: the row is left where the list put it, as before. */
{
  const sel = select(list(["aaa", "claude"]));
  const f = { profile: sel };
  syncSpawnProfileRow(f, null);
  check("no hold leaves the row alone", sel.value, "aaa");
}

/* A profile this list will not take (retired, or shut): the row cannot name
   it, and the hold is not kept for a later pass — it would land over an
   answer given minutes later. */
{
  const sel = select([new Option("aaa", "aaa"), new Option("claude", "claude", true)]);
  const f = { profile: sel, _openerProfile: "claude" };
  syncSpawnProfileRow(f, null);
  check("a held profile the list will not take leaves the row alone",
        sel.value, "aaa");
  check("...and the hold does not survive to a later pass", f._openerProfile, "");
}

/* ---- the request's own word, over the one the box opened with ---------- */
/* The hold above is what a box opened FOR a request starts on. The request
   may also name a profile of its own, and that seed is the newer word: it
   lands through applySessionModalSeed, which writes the row and dispatches
   its change so the rows below follow — under `_seeding`, because that
   change is the form's write and not the person's. The seed then refuses
   rows the person has answered (`_answeredRows`).

   Both halves hang on one rule, and it is the hold's pass that has to keep
   it: if the hold writes its row OUTSIDE `_seeding`, the tracking listener
   records it as an answer, and the request's own profile is refused by the
   guard a moment later. The headless probe caught that (ds4 stayed claude);
   no harness did — `_seeding` could be deleted from syncSpawnProfileRow and
   everything stayed green (gds6-k3r4.1.1). These cases pin it.

   `applySessionModalSeed` is run as the real function, not a stand-in: the
   guard under test is the one it applies, and a rewrite of it here would
   only test the rewrite. Only the `profile` key is seeded, so every other
   branch of it stays shut. */
const holdOpenerProfile = eval(`(${slice("holdOpenerProfile")})`);
const applySessionModalSeed = eval(`(${slice("applySessionModalSeed")})`);

/* app.js's tracking listener, reduced to its one decision — the `for (const
   kind of ["change", "input"])` block over the form:

     if (form._seeding || !control) return;
     (form._answeredRows ||= new Set()).add(control);
*/
function trackAnswers(f, select) {
  select._onChange = (e) => {
    const control = e && e.target;
    if (f._seeding || !control) return;
    (f._answeredRows ||= new Set()).add(control);
  };
}

/* The order: hold, then the request's seed, then the person. */
{
  const sel = select(list(["aaa", "claude", "ds4"]));
  const f = { profile: sel, _answeredRows: new Set() };
  trackAnswers(f, sel);
  holdOpenerProfile(f, "claude");
  syncSpawnProfileRow(f, null);
  check("the hold's own write is not recorded as the person's answer",
        f._answeredRows.size, 0);
  applySessionModalSeed(f, { profile: "ds4" }, {});
  check("a profile the request named lands over the hold", sel.value, "ds4");
  check("...and the seed spends the hold", f._openerProfile, "");
}

/* The other direction, so the guard is pinned from both sides: an answer the
   person gave outlives the seed. */
{
  const sel = select(list(["aaa", "claude", "ds4"]));
  const f = { profile: sel, _answeredRows: new Set() };
  trackAnswers(f, sel);
  holdOpenerProfile(f, "claude");
  syncSpawnProfileRow(f, null);
  sel.value = "aaa";                       // the person picks one
  // Not under _seeding, and carrying the row like a DOM event does: this is
  // the person's answer.
  sel.dispatchEvent(new Event("change"));
  applySessionModalSeed(f, { profile: "ds4" }, {});
  check("a profile the person picked outlives the seed", sel.value, "aaa");
  check("...and the person's pick is what the form recorded",
        f._answeredRows.size, 1);
}

if (failures) {
  console.error(`\n${failures} failure(s)`);
  process.exit(1);
}
console.log("spawnprofile_check: ok");
