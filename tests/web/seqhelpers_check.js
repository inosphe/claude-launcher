/* web/static/seq-helpers.js (docs/web-modules.md): the sequence diagram's
   lane geometry, label fitting and row keys. The module exports its
   functions; the constants (SEQ, seqX, seqW) are read by evaluating the file
   with an export line appended, which is what app.js sees as globals. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const file = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
                       "seq-helpers.js");
const h = require(file);
const ctx = {};
new Function("exports", fs.readFileSync(file, "utf8")
  + "\nObject.assign(exports, {SEQ, SEQ_LANE_MIN, SEQ_LANE_MAX, seqX, seqW});")(ctx);
const { SEQ, SEQ_LANE_MIN, SEQ_LANE_MAX, seqX, seqW } = ctx;

/* ---- seqFit: lane pitch for the page width ---- */
assert.equal(h.seqFit(0, 1000), SEQ_LANE_MIN, "no lanes: the minimum");
assert.equal(h.seqFit(3, 0), SEQ_LANE_MIN, "no width known: the minimum");
assert.equal(h.seqFit(3, undefined), SEQ_LANE_MIN);
assert.equal(h.seqFit(10, 600), SEQ_LANE_MIN, "too many lanes: never below the minimum");
assert.equal(h.seqFit(1, 5000), SEQ_LANE_MAX, "few lanes on a wide page: capped");
assert.equal(h.seqFit(3, SEQ.gutter + SEQ.right + 3 * 180), 180, "exact fit in between");
assert.equal(h.seqFit(3, SEQ.gutter + SEQ.right + 3 * 180 + 2), 180, "remainder is floored");

/* ---- seqX / seqW: geometry of the SVG ---- */
const saved = SEQ.lane;
assert.equal(seqX(0), SEQ.gutter + SEQ.lane / 2);
assert.equal(seqX(2) - seqX(1), SEQ.lane, "lanes are one pitch apart");
assert.equal(seqW(0), seqW(1), "an empty diagram is as wide as one lane");
assert.equal(seqW(3), SEQ.gutter + 3 * SEQ.lane + SEQ.right);
SEQ.lane = 200;   // app.js sets this per draw (SEQ.lane = seqFit(...))
assert.equal(seqX(1), SEQ.gutter + 100 + 200, "reads the current pitch");
assert.equal(seqW(2), SEQ.gutter + 400 + SEQ.right);
SEQ.lane = saved;

/* ---- seqClock: time of day from a timestamp ---- */
assert.equal(h.seqClock("2026-11-30T12:34:56.789Z"), "12:34:56");
assert.equal(h.seqClock("2026-11-30T12:34:56+09:00"), "12:34:56");
assert.equal(h.seqClock("2026-11-30T12:34:56Z"), "12:34:56");
assert.equal(h.seqClock("12:34:56"), "12:34:56", "no date part: kept");
assert.equal(h.seqClock(""), "");
assert.equal(h.seqClock(null), "");
assert.equal(h.seqClock(undefined), "");
assert.equal(h.seqClock("2026-11-30T"), "", "nothing after the T");

/* ---- seqClip: fit a label to a width ---- */
assert.equal(h.seqClip("short", 200), "short");
assert.equal(h.seqClip("  a \n b\t c ", 200), "a b c", "whitespace collapsed and trimmed");
assert.equal(h.seqClip(null, 200), "");
const clipped = h.seqClip("x".repeat(100), 63);   // room = 10
assert.equal(clipped, "x".repeat(9) + "…", "room-1 characters and an ellipsis");
assert.equal(h.seqClip("x".repeat(8), 1), "x".repeat(8), "room is at least 8");
assert.equal(h.seqClip("x".repeat(9), 1), "x".repeat(7) + "…");
assert.equal(h.seqClip("x".repeat(10), 63), "x".repeat(10), "exactly room: untouched");

/* ---- seqWrap: wrap a message body ---- */
assert.deepEqual(h.seqWrap("", 1000), [""]);
assert.deepEqual(h.seqWrap(null, 1000), [""]);
assert.deepEqual(h.seqWrap("one two three", 1000), ["one two three"]);
assert.deepEqual(h.seqWrap("a\nb", 1000), ["a", "b"], "newlines start a new line");

assert.deepEqual(h.seqWrap("aaaaaaaaaa bbbbbbbbbb cccccccccc", 140),
                 ["aaaaaaaaaa bbbbbbbbbb", "cccccccccc"], "wraps at room (22)");
assert.deepEqual(h.seqWrap("x".repeat(45), 130),
                 ["x".repeat(20), "x".repeat(20), "x".repeat(5)], "an unbreakable word is cut");
const long = h.seqWrap(Array.from({ length: 40 }, () => "w".repeat(15)).join(" "), 130);
assert.equal(long.length, 25, "24 lines then a marker");
assert.equal(long[24], "…");
const huge = h.seqWrap("y".repeat(20 * 30), 130);
assert.equal(huge.length, 25, "a cut word hits the same cap");
assert.equal(huge[24], "…");

/* ---- seqKeys: unique keys per drawn event ---- */
const msg = (id, at, from) => ({ kind: "msg", at, from, msg: id ? { id } : null });
let keys = h.seqKeys([msg("a", "t1", "x"), msg(null, "t2", "y"),
                      { kind: "flow", at: "t3", label: "L" },
                      { kind: "join", at: "t4", handle: "h" }]);
assert.deepEqual(keys, ["m:a", "m:t2|y", "f:t3|L", "j:h|t4"]);
keys = h.seqKeys([msg("a", "t1", "x"), msg("a", "t1", "x")]);
assert.deepEqual(keys, ["m:a#1", "m:a"], "duplicates: the earlier one gets the suffix, the last keeps the bare key");
keys = h.seqKeys([{ kind: "gap" }, msg("b", "t", "x"), { kind: "gap" }]);
assert.deepEqual(keys, ["g:m:b", "m:b", "g:end"], "a gap takes the key of the event after it");
assert.deepEqual(h.seqKeys([]), []);
const k1 = h.seqKeys([msg("a", "t", "x"), msg("b", "t", "x")]);
const k2 = h.seqKeys([msg("z", "t", "x"), msg("a", "t", "x"), msg("b", "t", "x")]);
assert.deepEqual(k2.slice(1), k1, "keys do not depend on earlier events");

console.log("seqhelpers_check: ok");
