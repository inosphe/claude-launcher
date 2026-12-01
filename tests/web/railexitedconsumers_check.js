/* An ended session's row is a pointer until its whole row has been read
   (claunch-dkqvr): the rail's poll carries only scope/status/session_status/
   session_category for it, and the whole row arrives later from `?names=`.
   The cache keeps the pointer when that read has not landed yet or failed,
   so for a while every painter reads a row with no `cwd`.

   What this harness pins, against the real sources:

   - The observer's run block draws such a row as its state alone -- a span,
     not a link to `#/wf/<scope>|undefined`, a page that does not exist.
   - The sub procedure chip's row lookup answers null for it, so the panel
     says "no v2 run" instead of asking the daemon for `cwd=undefined`.
   - A whole row keeps both: the run page link and the chip.
   - `cflow2RailWhole`/`cflow2RailHref` are the one place that decides, when
     the page carries them.

   The consumers are sliced whole out of the real files, so a reshaped guard
   fails here. Run against the sources of an older tip (the env vars below)
   the observer and sub procedure cases fail: that is this harness's base
   control, not a second defect. */

const fs = require("fs");
const path = require("path");
const assert = require("assert");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                          "web", "static");
const read = (envVar, file) => fs.readFileSync(
  process.env[envVar] || path.join(STATIC, file), "utf8");

const appSrc = read("RAILCONSUMERS_APP_JS", "app.js");
const observerSrc = read("RAILCONSUMERS_OBSERVER_JS", "observer.js");
const subprocsSrc = read("RAILCONSUMERS_SUBPROCS_JS", "subprocs.js");

/* Slice a top-level `function name(...) {...}` out of its file, by brace
   depth from its first `{`, or answer null when the file has no such
   function (an older tip, run as this harness's base control). */
function slice(src, name, file) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) return null;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name} in ${file}`);
}

/* ---- app.js: the two row questions (absent on an older tip) ------------ */
const parts = ["railRowIsPointer", "cflow2RailWhole", "cflow2RailHref"]
  .map((name) => slice(appSrc, name, "app.js")).filter(Boolean);
if (parts.length) {
  const names = ["railRowIsPointer", "cflow2RailWhole", "cflow2RailHref"]
    .filter((name) => appSrc.includes(`function ${name}(`));
  Object.assign(globalThis, new Function(
    `${parts.join("\n")}
     return { ${names.join(", ")} };`)());
}

const pointer = {
  scope: "s1@main",
  status: "done",
  session_status: "exited",
  session_category: "exited",
};
const whole = {
  scope: "s1@main",
  cwd: "/work/claunch",
  status: "done",
  session_status: "exited",
  session_category: "exited",
  workflow: "improv-worker-v2",
  owed: [],
};

if (typeof cflow2RailWhole === "function") {
  assert.strictEqual(railRowIsPointer(pointer), true, "four words are a pointer");
  assert.strictEqual(railRowIsPointer(whole), false, "a row with `owed` is whole");
  assert.strictEqual(cflow2RailWhole(pointer), false, "a pointer is not a run row");
  assert.strictEqual(cflow2RailWhole(whole), true, "a whole row is");
  assert.strictEqual(cflow2RailHref(pointer), "",
    "a pointer has no cwd, so it has no run page -- not `#/wf/s1@main|undefined`");
  assert.strictEqual(cflow2RailHref(whole),
    "#/wf/" + encodeURIComponent("s1@main|/work/claunch"),
    "a whole row addresses its run page");
}

/* ---- observer.js: the run block draws what the row can answer ---------- */
function stubNode(tag, text, cls) {
  const n = { tag, text: text == null ? "" : String(text), cls: cls || "",
              kids: [], href: undefined,
              append(...cs) { n.kids.push(...cs); } };
  return n;
}
globalThis.node = stubNode;
globalThis.cflow2RailMarkState = (r) => (r.status === "done" ? "done" : "running");
globalThis.cflow2RailLabel = (r) => String(r.status || "");
globalThis.run2Of = (s) => globalThis.cflow2RailCache[s.name] || null;
globalThis.sessionRuns = () => [];

const runBlockSrc = slice(observerSrc, "runBlock", "observer.js");
assert.ok(runBlockSrc, "observer.js still carries its run block");
const { runBlock } = new Function(
  `${runBlockSrc}
   return { runBlock };`)();

globalThis.cflow2RailCache = { s1: pointer };
const pointerBlock = runBlock({ name: "s1" });
assert.ok(pointerBlock, "a pointer row still draws its run line");
const pointerLine = pointerBlock.kids[0];
assert.strictEqual(pointerLine.tag, "span",
  "a pointer row is drawn as its state, not as a link to `scope|undefined`");
assert.strictEqual(pointerLine.href, undefined, "a pointer row gets no href");

globalThis.cflow2RailCache = { s1: whole };
const wholeLine = runBlock({ name: "s1" }).kids[0];
assert.strictEqual(wholeLine.tag, "a",
  "a whole row is drawn as the run page link");
assert.strictEqual(wholeLine.href,
  "#/wf/" + encodeURIComponent("s1@main|/work/claunch"),
  "the whole row's link is its run page");

/* ---- subprocs.js: a pointer is "no run", not `cwd=undefined` ----------- */
const subprocSrc = slice(subprocsSrc, "subprocRailRow", "subprocs.js");
assert.ok(subprocSrc, "subprocs.js still carries its row lookup");
const { subprocRailRow } = new Function(
  `${subprocSrc}
   return { subprocRailRow };`)();
globalThis.cflow2RailCache = { s1: pointer };
assert.strictEqual(subprocRailRow("s1"), null,
  "a pointer row cannot answer a sub procedure read (cwd=undefined)");
globalThis.cflow2RailCache = { s1: whole };
assert.strictEqual(subprocRailRow("s1"), whole,
  "a whole row still answers the chip and the panel");

console.log("rail exited-row consumers: pointer rows draw state, never a run");
