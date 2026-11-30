/* web/static/decision-text.js, required as a node module
   (docs/web-modules.md). Each exported function is checked on its own input
   and output; where one consumes another's output, the producer's real
   output is fed to the consumer here, so the chain is covered link by link
   without a page. decisionstack_check.js checks the stack's summaries and
   the form's markup from app.js's side. The elements are stubs that carry
   only what these functions read. */
const assert = require("assert");
const path = require("path");
const d = require(path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
                            "decision-text.js"));

/* ---- decisionOptionText: what a select shows ------------------------------ */
assert.equal(d.decisionOptionText(null), "");
assert.equal(d.decisionOptionText(undefined), "");
assert.equal(d.decisionOptionText({ selectedOptions: [{ textContent: "  claunch — /w/claunch " }], value: "x" }),
             "claunch — /w/claunch", "the chosen option's text, trimmed, not its value");
assert.equal(d.decisionOptionText({ selectedOptions: [], value: " raw " }), "raw",
             "no selected option: the value");
assert.equal(d.decisionOptionText({ value: "plain" }), "plain", "an input without options");
assert.equal(d.decisionOptionText({ selectedOptions: [], value: "" }), "");
assert.equal(d.decisionOptionText({ selectedOptions: [{ textContent: "" }], value: "v" }), "",
             "a selected option with no text shows nothing, not its value");

/* ---- decisionFirstLine: the first non-blank line -------------------------- */
assert.equal(d.decisionFirstLine("\n  fix the rail\nsecond"), "fix the rail");
assert.equal(d.decisionFirstLine("only"), "only");
assert.equal(d.decisionFirstLine("  \n \t\n"), "");
assert.equal(d.decisionFirstLine(null), "");
assert.equal(d.decisionFirstLine(undefined), "");
assert.equal(d.decisionFirstLine(42), "42");
assert.equal(d.decisionFirstLine("a  b\nc"), "a  b", "inner spacing is kept");

/* ---- decisionHead: a group's own header ------------------------------------ */
const legend = { tagName: "LEGEND" };
const summary = { tagName: "SUMMARY" };
assert.equal(d.decisionHead({ children: [{ tagName: "DIV" }, legend, summary] }), legend, "the first legend or summary");
assert.equal(d.decisionHead({ children: [{ tagName: "DIV" }, summary, legend] }), summary);
assert.equal(d.decisionHead({ children: [{ tagName: "DIV" }] }), null);
assert.equal(d.decisionHead({ children: [] }), null);
assert.equal(d.decisionHead({ children: [{ tagName: "DIV", children: [legend] }] }), null,
             "only direct children count");

/* ---- decisionTitle: the header's words ------------------------------------- */
function header(text, drop) {
  const make = (t) => ({
    textContent: t,
    cloneNode(deep) { assert.equal(deep, true, "the clone is deep, the page's header is not edited"); return make(t); },
    querySelectorAll(sel) {
      assert.equal(sel, ".sess-spawn-step, #new-runtime-sum", "the badge and the fold's summary are what it strips");
      return { forEach: (fn) => drop.forEach((piece) => fn({ remove: () => { this.textContent = this.textContent.replace(piece, ""); } })) };
    },
  });
  return make(text);
}
{
  const h = header("1  Where\n   it runs   — claunch · /w", ["— claunch · /w"]);
  const copy = h.cloneNode(true);
  assert.equal(h.textContent, "1  Where\n   it runs   — claunch · /w", "the original is untouched by a clone");
  assert.equal(d.decisionTitle(h), "1 Where it runs",
               "stripped pieces are gone and whitespace runs collapse to one space");
  assert.equal(h.textContent, "1  Where\n   it runs   — claunch · /w", "decisionTitle leaves the header's text alone");
  assert.equal(copy.textContent, h.textContent);
}
assert.equal(d.decisionTitle(header("  Task  ", [])), "Task");

/* ---- decisionHead -> decisionRowsPassed: which groups stack ---------------- */
function section(id, headTop, classes = [], tag = "LEGEND") {
  const head = { tagName: tag, getBoundingClientRect: () => ({ top: headTop }) };
  return { id, children: [head], classList: { contains: (c) => classes.includes(c) }, head };
}
const ids = (list) => list.map((r) => r.section.id);
const ROW = 24;
assert.deepStrictEqual(ids(d.decisionRowsPassed([section("a", 10), section("b", 200)], 0, ROW)), [],
                       "nothing above the stack's top");
assert.deepStrictEqual(ids(d.decisionRowsPassed([section("a", -40), section("b", 200)], 0, ROW)), ["a"]);
{
  const a = section("a", -40);
  const rows = d.decisionRowsPassed([a], 0, ROW);
  assert.equal(rows[0].section, a);
  assert.equal(rows[0].head, a.head, "the row carries the header decisionHead found");
}
assert.deepStrictEqual(ids(d.decisionRowsPassed([section("a", -1), section("b", 23), section("c", 48)], 0, ROW)), ["a", "b"],
                       "the edge moves a row per group taken: b at 23 < 24 stacks, c at 48 is not < 48");
assert.deepStrictEqual(ids(d.decisionRowsPassed([section("a", -1), section("b", 24)], 0, ROW)), ["a"],
                       "a header exactly on the edge is not yet past it");
assert.deepStrictEqual(ids(d.decisionRowsPassed([section("a", 10), section("b", -5)], 0, ROW)), ["b"],
                       "a later group can stack while an earlier one has not");
assert.deepStrictEqual(ids(d.decisionRowsPassed([section("a", -40), section("b", 30, [], "SUMMARY")], 10, ROW)), ["a", "b"],
                       "the stack's own top and a fold's summary count");
assert.deepStrictEqual(ids(d.decisionRowsPassed([section("a", -40, ["session-field-hidden"]), section("b", -40, ["hidden"]),
                                                 section("c", -40)], 0, ROW)), ["c"],
                       "hidden groups never stack and do not move the edge");
assert.deepStrictEqual(ids(d.decisionRowsPassed([null, section("a", -40)], 0, ROW)), ["a"], "a missing section is skipped");
assert.deepStrictEqual(ids(d.decisionRowsPassed([{ id: "x", children: [], classList: { contains: () => false } }], 0, ROW)), [],
                       "a group with no header never stacks");
assert.deepStrictEqual(d.decisionRowsPassed([], 0, ROW), []);

console.log("decisiontext_check: ok");
