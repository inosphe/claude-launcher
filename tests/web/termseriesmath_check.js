/* web/static/term-series-math.js, required as a node module
   (docs/web-modules.md). Each exported function is checked on its own input
   and output; where one consumes another's output, the producer's real
   output is fed to the consumer here, so the chain is covered link by link
   without a page. termseries_check.js checks the chart drawn on top of this. */
const assert = require("assert");
const path = require("path");
const m = require(path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
                            "term-series-math.js"));
const near = (a, b, msg) => assert.ok(Math.abs(a - b) < 1e-9, `${msg}: ${a} vs ${b}`);

/* ---- termSeriesTotal: the billed input of one request ------------------- */
assert.equal(m.termSeriesTotal({ cache_read: 1, cache_write: 2, input: 4, output: 99 }), 7,
             "output is not part of the context a request sent");

/* ---- termSeriesTick: one rule's label ------------------------------------ */
const labels = [[0, "0"], [-3, "0"], [7, "7"], [7.5, "7.5"], [12.34, "12.3"], [999, "999"], [1000, "1k"],
                [300000, "300k"], [1e6, "1M"], [1.5e6, "1.5M"], [2.5e9, "2.5B"]];
for (const [v, want] of labels) assert.equal(m.termSeriesTick(v), want, String(v));

/* ---- termSeriesTickLabelY: where a rule's label sits, in svg pixels ------ */
assert.equal(m.termSeriesTickLabelY(1e6, 0), 93, "a rule at the baseline: 2px above the bottom rule");
assert.equal(m.termSeriesTickLabelY(1e6, 1e6), 8, "a rule on the ceiling is held at the least anchor");
near(m.termSeriesTickLabelY(1e6, 5e5), 24.8787312866164, "mid value on the log axis");
assert.equal(m.termSeriesTickLabelY(1e6, -5), 93, "below zero clamps to the baseline");
assert.equal(m.termSeriesTickLabelY(1e6, 2e6), 8, "above the top clamps to the ceiling");

/* ---- termSeriesTicks -> termSeriesTick / termSeriesTickLabelY ------------ */
assert.deepStrictEqual(m.termSeriesTicks(0), []);
assert.deepStrictEqual(m.termSeriesTicks(NaN), []);
assert.deepStrictEqual(m.termSeriesTicks(1e6), [100000, 200000, 300000, 500000, 700000]);
assert.deepStrictEqual(m.termSeriesTicks(10), [1, 2, 3, 5, 7]);
assert.deepStrictEqual(m.termSeriesTicks(200000), [10000, 25000, 50000, 80000, 150000]);
for (const top of [10, 200000, 1e6, 3.7e5, 4e7]) {
  const ticks = m.termSeriesTicks(top);
  assert.ok(ticks.length <= 5, `${top}: at most ${5} rules`);
  assert.deepStrictEqual(ticks.slice().sort((a, b) => a - b), ticks, `${top}: ascending`);
  assert.ok(ticks.every((t) => t > 0 && t < top), `${top}: below the top, which has its own rule`);
  const ys = ticks.map((t) => m.termSeriesTickLabelY(top, t));
  for (let i = 1; i < ys.length; i++) {
    assert.ok(Math.abs(ys[i] - ys[i - 1]) >= 11, // the label box height plus a pixel
             
              `${top}: labels ${ticks[i - 1]} and ${ticks[i]} are a label box apart`);
  }
  for (const t of ticks) assert.ok(m.termSeriesTick(t).length > 0, `${top}: ${t} has a label`);
}
assert.equal(m.termSeriesTicks(1e6).map(m.termSeriesTick).join(" "), "100k 200k 300k 500k 700k");

/* ---- termSeriesIndexAt: a time on the request-order axis ----------------- */
const pts = [
  { t: 10, input: 1, cache_read: 2, cache_write: 3 },
  { t: 20, input: 10, cache_read: 20, cache_write: 30 },
  { t: 30, input: 100, cache_read: 0, cache_write: 0 },
];
assert.equal(m.termSeriesIndexAt(pts, 5), 0, "before the first request: the left end");
assert.equal(m.termSeriesIndexAt(pts, 10), 0, "at a request's own time: the left end of it");
assert.equal(m.termSeriesIndexAt(pts, 15), 0.5, "between two: the step between them");
assert.equal(m.termSeriesIndexAt(pts, 20), 0.5);
assert.equal(m.termSeriesIndexAt(pts, 30), 1.5);
assert.equal(m.termSeriesIndexAt(pts, 99), 2, "after the last request: the right end");
assert.equal(m.termSeriesIndexAt([], 1), 0, "no points");

/* ---- termSeriesScale: the height axis and its marks ---------------------- */
const sides = [{ label: "a", compact: 9e5 }, { label: "b", compact: 9e5 }, { label: "c", compact: 2e6 },
               { label: "d", compact: 5e5 }, { label: "e", compact: 0 }];
const named = m.termSeriesScale(pts, { top: 1e6, sides });
assert.equal(named.peak, 100);
assert.equal(named.top, 1e6, "the daemon's window is the ceiling");
assert.equal(named.fixed, true);
assert.deepStrictEqual(named.compact, [{ at: 9e5, labels: ["a", "b"] }, { at: 5e5, labels: ["d"] }],
                       "equal thresholds share a line; one beyond the axis or without a value is dropped");
assert.equal(named.ratio(0), 0);
assert.equal(named.ratio(1e6), 1);
near(named.ratio(250000), 0.5, "the middle of a 1M window falls at 250k with base 9");
assert.equal(named.ratio(5e6), 1, "a value above the top clamps");
assert.equal(named.ratio(-1), 0, "a value below zero clamps");
const unnamed = m.termSeriesScale(pts, null);
assert.deepStrictEqual([unnamed.peak, unnamed.top, unnamed.fixed], [100, 100, false],
                       "no named window: drawn to the largest request");
assert.deepStrictEqual(unnamed.compact, []);
assert.equal(unnamed.ratio(unnamed.top), 1);
const over = m.termSeriesScale(pts, { top: 50 });
assert.deepStrictEqual([over.top, over.fixed], [100, false], "a request above the window lifts the ceiling");
assert.equal(m.termSeriesScale([{ cache_read: 0, cache_write: 0, input: 0 }], null).top, 1, "an empty session still has a ceiling");

/* termSeriesScale -> termSeriesTicks / termSeriesTickLabelY: the axis' own ticks
   are the picker's output for its top, and each one lands inside the plot */
assert.deepStrictEqual(named.ticks, m.termSeriesTicks(1e6));
assert.deepStrictEqual(unnamed.ticks, m.termSeriesTicks(100));
for (const t of named.ticks) {
  const r = named.ratio(t);
  assert.ok(r > 0 && r < 1, `${t} sits between baseline and ceiling`);
}

/* ---- termSeriesWindow -> termSeriesIndexAt / termSeriesScale ------------- */
const now = 100000 * 1000;
const since = 100000 - 24 * 60 * 60;
const data = {
  points: [
    { t: since - 1, input: 1000, cache_read: 1, cache_write: 1, output: 1 },
    { t: since + 5, input: 2, cache_read: 3, cache_write: 4, output: 5 },
    { t: since + 9, input: 1, cache_read: 0, cache_write: 0, output: 1 },
  ],
  swaps: [{ at: since - 5 }, { at: since + 6 }],
  compactions: [since - 3, since + 7],
  totals: { input: 99 },
};
const cut = m.termSeriesWindow(data, now);
assert.deepStrictEqual(cut.points.map((p) => p.t), [since + 5, since + 9]);
assert.deepStrictEqual(cut.swaps, [{ at: since + 6 }]);
assert.deepStrictEqual(cut.compactions, [since + 7]);
assert.deepStrictEqual(cut.totals, { input: 3, cache_read: 3, cache_write: 4, output: 6 },
                       "the totals are summed from the points that are drawn");
assert.equal(cut.start, since);
assert.equal(m.termSeriesWindow(data, (since + 9) * 1000), data, "nothing dropped: the daemon's own object and totals");
assert.equal(m.termSeriesWindow(null), null);
const edge = m.termSeriesWindow({ points: [{ t: since, input: 1, cache_read: 0, cache_write: 0, output: 0 },
                                          { t: since - 0.5, input: 1 }], swaps: [], compactions: [] }, now);
assert.deepStrictEqual(edge.points.map((p) => p.t), [since], "a request exactly 24 hours back is kept");
assert.deepStrictEqual(m.termSeriesWindow({ points: [] }), { points: [] });
const none = m.termSeriesWindow({ points: [{ t: 1 }], swaps: [], compactions: [] }, 1e12);
assert.deepStrictEqual(none.points, [], "a window with no request comes back with no points");
/* the windowed marks land on the windowed axis: an old compaction does not
   reach x=0 through termSeriesIndexAt's clamp */
assert.equal(m.termSeriesIndexAt(cut.points, cut.compactions[0]), 0.5);
assert.equal(m.termSeriesIndexAt(data.points, data.compactions[0]), 0, "uncut, the old mark sits on the left end");
const cutScale = m.termSeriesScale(cut.points, null);
assert.equal(cutScale.peak, 9, "the scale reads the cut points: the dropped request does not set the peak");

/* ---- termSeriesRange: a dragged range summed ------------------------------ */
const rp = [{ n: 1, input: 1, output: 2 }, { n: 2, input: 3, cache_read: 4, count: 5 }, { n: 3, count: 2, cache_write: 7 }];
assert.deepStrictEqual(m.termSeriesRange(rp, 0, 1),
  { sum: { input: 4, cache_read: 4, cache_write: 0, output: 2 }, requests: 6, grouped: true, from: 1, to: 2 });
assert.deepStrictEqual(m.termSeriesRange(rp, 0, 0),
  { sum: { input: 1, cache_read: 0, cache_write: 0, output: 2 }, requests: 1, grouped: false, from: 1, to: 1 });
assert.equal(m.termSeriesRange([{ n: 9, input: "x" }], 0, 0).sum.input, 0, "a non-number counts as 0");
assert.equal(m.termSeriesRange(rp, 2, 2).sum.cache_write, 7);
assert.equal(m.termSeriesRange(rp, 2, 2).grouped, true, "a point standing for two requests is already a group");

/* termSeriesWindow -> termSeriesRange: a range over the windowed points */
const picked = m.termSeriesRange(cut.points.map((p, i) => ({ ...p, n: i + 1 })), 0, 1);
assert.deepStrictEqual(picked.sum, { input: 3, cache_read: 3, cache_write: 4, output: 6 },
                       "the range over every kept point equals the window's totals");

console.log("termseriesmath_check: ok");
