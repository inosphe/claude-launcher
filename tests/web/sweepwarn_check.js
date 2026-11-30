/* The leader's sweep-script strip (#term-sweep-warn, claunch-jkrxm).

   sweep-warn.js turns the `sweep_warning` the daemon stamps on a session's
   /api/cflow2/rail row into the strip's one sentence; renderTermSweepWarn in
   app.js draws it for the current session and hides it when the row stops
   carrying one. Checked here: the sentence for each case, the markup and
   styles it shares with the provider warning, and the painter run against
   stubs on rows shaped like the daemon's answer. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const m = require(path.join(STATIC, "sweep-warn.js"));
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const css = fs.readFileSync(path.join(STATIC, "style.css"), "utf8");

/* ---- sweepWarnText ---- */
const MISSING = { kind: "missing", path: "/w/gds6/tools/sweep.py" };
const UNUSABLE = { kind: "unusable", path: "/w/gds6/tools/sweep.py",
                   error: "import failed: SystemExit(2)", job: "abc" };
assert.equal(m.sweepWarnText(MISSING),
  "sweep script missing: /w/gds6/tools/sweep.py does not exist, so merges in this " +
  "repository are recorded as skipped and not swept");
assert.equal(m.sweepWarnText(UNUSABLE),
  "sweep script unusable: /w/gds6/tools/sweep.py cannot be used (import failed: " +
  "SystemExit(2)), so merges in this repository are recorded as skipped and not swept");
assert.equal(m.sweepWarnText({ ...UNUSABLE, error: "" }).includes("(no error recorded)"), true);
for (const nothing of [undefined, null, "missing", {}, { kind: "missing" },
                       { kind: "other", path: "/x" }]) {
  assert.equal(m.sweepWarnText(nothing), null, JSON.stringify(nothing));
}
assert.deepEqual(Object.keys(m), ["sweepWarnText"]);

/* ---- markup and styles ---- */
const provider = html.indexOf('id="term-provider-warn"');
const sweep = html.indexOf('id="term-sweep-warn"');
const brief = html.indexOf('id="term-brief-pane"');
assert.ok(sweep > provider && brief > sweep, "the strip sits under the provider warning");
assert.ok(/<div id="term-sweep-warn" class="hidden"/.test(html));
assert.ok(html.indexOf('src="static/sweep-warn.js"') < html.indexOf('src="static/app.js"'));
assert.ok(/#term-provider-warn, #term-sweep-warn \{/.test(css));
assert.ok(/#term-sweep-warn\.hidden \{ display: none; \}/.test(css));

/* ---- the painter, against stubs ---- */
const start = src.indexOf("function renderTermSweepWarn(");
assert.ok(start > 0, "renderTermSweepWarn is in app.js");
let depth = 0, end = -1;
for (let i = src.indexOf("{", start); i < src.length; i++) {
  if (src[i] === "{") depth++;
  else if (src[i] === "}" && --depth === 0) { end = i + 1; break; }
}
function node(tag, className, text) {
  const set = new Set(String(className || "").split(/\s+/).filter(Boolean));
  const n = { tag, className, textContent: text || "", dataset: {}, children: [],
              classList: { add: (c) => set.add(c), remove: (c) => set.delete(c),
                           has: (c) => set.has(c) },
              appendChild(c) { this.children.push(c); return c; } };
  Object.defineProperty(n, "innerHTML", { set() { n.children.length = 0; }, get() { return ""; } });
  return n;
}
const box = node("div", "hidden");
const ctx = { currentName: "lead", rail: {} };
let refits = 0;
const render = new Function("ctx", "$", "el", "refitSoon", "sweepWarnText",
  "let currentName, cflow2RailCache;\n" + src.slice(start, end) +
  "\nreturn () => { currentName = ctx.currentName; cflow2RailCache = ctx.rail; " +
  "renderTermSweepWarn(); };")(
  ctx, (id) => (id === "term-sweep-warn" ? box : null),
  (tag, cls, text) => node(tag, cls, text), () => { refits++; }, m.sweepWarnText);
const text = () => box.children.map((c) => c.textContent).join(" ");

render();
assert.ok(box.classList.has("hidden"), "no row, no strip");
ctx.rail = { lead: { workflow: "improv-leader-v2", sweep_warning: MISSING },
             other: { workflow: "improv-worker-v2" } };
render();
assert.ok(!box.classList.has("hidden"));
assert.equal(text(), "⚠ " + m.sweepWarnText(MISSING));
const before = refits;
render();
assert.equal(refits, before, "an unchanged answer is not repainted");
ctx.rail.lead.sweep_warning = UNUSABLE;
render();
assert.ok(text().includes("SystemExit(2)"));
ctx.currentName = "other";
render();
assert.ok(box.classList.has("hidden"), "another session's view shows nothing");
ctx.currentName = "lead";
delete ctx.rail.lead.sweep_warning;
render();
assert.ok(box.classList.has("hidden"), "the strip goes when the row drops the warning");

console.log("sweep warn: ok");
