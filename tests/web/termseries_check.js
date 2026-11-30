/* The token timeline at the foot of the overlay and its detail modal
   (claunch-0af4e, gds6-zvwm), run against the real functions from app.js.

   What has to hold:
     drawn      -- one stacked area and line per part (cached input, write,
                   input), one value per request on an axis of request order
                   (claunch-0af4e.1.2), a dashed mark per compaction on the
                   step down it causes, a solid diamond-headed mark per
                   profile swap (claunch-0af4e.1.1), and the grown chart adds
                   the height axis' maximum, the axis and the legend.
     read       -- /api/sessions/<name>/token-series is asked out of the batch,
                   once per TTL; both charts read window=full, because the
                   24-hour window below is cut in the page.
     window     -- only the requests of the last 24 hours, counted back from
                   now, are drawn; the totals are the kept points', and an
                   empty window says so (gds6-zvwm.3).
     nothing    -- an unavailable answer or one without points draws nothing.
     panel      -- the block is the small chart, and that chart is the control:
                   a click (or Enter/Space) on it opens the detail modal, it
                   carries a pointer cursor and a hover highlight through
                   style.css, and it still listens to no hover and carries no
                   hover title (gds6-zvwm, gds6-zvwm.3.2).
     caption    -- the estimate's second line abbreviates its four parts as
                   r / cr / cw / w, in the order and with the rounding
                   claunch-kr3wr fixed (gds6-zvwm.3.2).
     range      -- a dragged range sums the four billed parts, counts the
                   requests it stands for, marks a range of grouped points
                   approximate, and writes the sentence under the chart. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
/* app.js and the module the chart's axis and window arithmetic moved to
   (term-series-math.js, docs/web-modules.md), sliced as one text */
const appSrc = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const mathSrc = fs.readFileSync(path.join(STATIC, "term-series-math.js"), "utf8");
const priceSrc = fs.readFileSync(path.join(STATIC, "price-math.js"), "utf8");
const src = appSrc + "\n" + mathSrc + "\n" + priceSrc;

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
const constStart = src.indexOf("const TERM_SERIES_TTL_MS");
const constEnd = src.indexOf("function termSeriesRead(");
if (constStart < 0 || constEnd < 0) throw new Error("cannot locate the series tables");
const consts = src.slice(constStart, constEnd) +
  mathSrc.slice(0, mathSrc.indexOf("\nfunction termSeriesWindow("));

function node(tag, cls, text) {
  const n = {
    tag, className: cls || "", textContent: text ?? "", title: "", kids: [], attrs: {}, handlers: {},
    style: { setProperty() {} },
    setAttribute(k, v) { n.attrs[k] = String(v); },
    addEventListener(ev, fn) { n.handlers[ev] = fn; },
    getBoundingClientRect() { return { left: 0, width: 100 }; },
    append(...cs) { n.kids.push(...cs); },
    appendChild(c) { n.kids.push(c); return c; },
    replaceChildren(...cs) { n.kids = cs; },
    classList: {
      toggle(c, on) {
        const has = n.className.split(/\s+/).filter(Boolean);
        const i = has.indexOf(c);
        if (on === undefined) on = i < 0;
        if (on && i < 0) has.push(c);
        if (!on && i >= 0) has.splice(i, 1);
        n.className = has.join(" ");
      },
      contains(c) { return n.className.split(/\s+/).includes(c); },
    },
  };
  return n;
}
const docListeners = [];
const document = {
  /* An SVG element's className is a read-only SVGAnimatedString: assigning
     it throws under "use strict", as app.js runs (claunch-a27zc.1). */
  createElementNS: (_ns, tag) => {
    const n = node(tag);
    delete n.className;
    Object.defineProperty(n, "className", { get: () => ({ baseVal: n.attrs.class || "" }) });
    return n;
  },
  addEventListener(ev, fn, capture) { docListeners.push([ev, fn, capture]); },
  removeEventListener(ev, fn, capture) {
    const i = docListeners.findIndex(([e, f, c]) => e === ev && f === fn && c === capture);
    if (i >= 0) docListeners.splice(i, 1);
  },
};
/* What lies under the pointer used to matter to the hover release; the
   chart no longer watches the pointer at all (gds6-zvwm), so the stub only
   has to exist for the code paths that ask. */
const overlayNode = { closest: () => null };
const calls = [];
let reply = null;
const api = async (p, opts) => { calls.push([p, opts]); return reply; };
let renders = 0;
const renderTermTps = () => { renders++; };

const ctx = {};
/* The modal opener the panel calls — the check only records it (the modal's
   own behaviour is termseries_browser.cjs's). */
const detailCalls = [];
new Function(
  "exports", "el", "document", "api", "renderTermTps", "fmtAge", "usageShort",
  "modelPrices", "openTermSeriesDetail",
  '"use strict";\n' + consts + ["termSeriesRead", "termSeriesData", "termSeriesWindow", "termSeriesTotal", "termSeriesIndexAt", "termSeriesScale",
    "termSeriesTicks", "termSeriesTick", "termSeriesTickLabelY", "termSeriesPrice",
    "termSeriesCostText", "termSeriesCostParts", "termSeriesCostBox", "termSeriesChart",
    "termSeriesRange", "termSeriesRangeText", "termSeriesPanel",
    "priceCurrency", "priceAnyProvider", "priceRateFor", "sessionPriceProvider",
    "cacheWriteRate", "readingCost", "usageCost"].map(slice).join("\n") + `
exports.read = termSeriesRead;
exports.data = termSeriesData;
exports.window = termSeriesWindow;
exports.chart = termSeriesChart;
exports.scale = termSeriesScale;
exports.tickLabelY = termSeriesTickLabelY;
exports.indexAt = termSeriesIndexAt;
exports.panel = termSeriesPanel;
exports.range = termSeriesRange;
exports.rangeText = termSeriesRangeText;
exports.reads = termSeriesReads;
exports.price = termSeriesPrice;
exports.setPrices = (v) => { modelPrices = v; };
exports.consts = { TERM_SERIES_LOG_BASE, TERM_SERIES_TICK_COUNT, TERM_SERIES_ZOOM_HEIGHT,
  TERM_SERIES_PLOT_INSET, TERM_SERIES_TICK_LABEL_HEIGHT,
  TERM_SERIES_TICK_LABEL_LIFT, TERM_SERIES_TICK_LABEL_MIN,
  TERM_SERIES_DETAIL_WIDTH, TERM_SERIES_DRAG_MIN };
`)(ctx, node, document, api, renderTermTps,
  (s) => `${Math.floor(s / 60)}m`, (n) => String(n), null,
  (name, price) => detailCalls.push([name, price]));

let failures = 0;
function check(label, actual, expected) {
  const a = JSON.stringify(actual), e = JSON.stringify(expected);
  if (a !== e) { failures++; console.error(`FAIL ${label}\n  got      ${a}\n  expected ${e}`); }
}
const settle = () => new Promise((r) => setTimeout(r, 0));
const answer = (data, ok = true) => ({ ok, status: ok ? 200 : 400, json: async () => data });
/* Four requests whose contexts are 13, 33, 10 and 44: the compaction at
   start+150 comes between the second and the third, which is the fall. */
const CONTEXTS = [[1, 10, 2], [1, 30, 2], [1, 5, 4], [2, 40, 2]];
const series = (win, start = 1000) => ({
  available: true, window: win, start, until: start + 400, requests: 4, count: 4,
  points: CONTEXTS.map(([input, cache_read, cache_write], i) =>
    ({ t: start + i * 100, n: i + 1, count: 1, input, cache_read, cache_write, output: 0 })),
  totals: { input: 5, cache_read: 85, cache_write: 10, output: 0 },
  compactions: [start + 150],
  swaps: [{ at: start + 250, from: "opencode", to: "opencode2" }],
});

(async () => {
  // The drawing.
  const small = ctx.chart(series("cap"), false);
  const svg = small.kids[0];
  check("small chart: an area and a line per part, then one compaction mark",
        svg.kids.map((k) => k.attrs.class),
        ["term-series-area cache_write", "term-series-line cache_write",
         "term-series-area input", "term-series-line input",
         "term-series-area cache_read", "term-series-line cache_read", "term-series-compaction",
         "term-series-swap"]);
  check("the compaction sits between request 2 and 3 (a step of 40px each on a 120px chart)",
        svg.kids[6].attrs.x1, "60.0");
  const swap = svg.kids[7];
  check("the swap sits between request 3 and 4, as a stem, a diamond head and a name",
        [swap.kids.map((k) => k.tag), swap.kids[0].attrs.x1, swap.kids[0].attrs.y2],
        [["line", "polygon", "title"], "100.0", "26"]);
  check("the swap mark is solid where the compaction mark is dashed (own class, not the compaction's)",
        [swap.attrs.class, swap.kids[0].attrs.class], ["term-series-swap", undefined]);
  check("the swap names the profiles and when", swap.kids[2].textContent,
        "profile swap opencode \u2192 opencode2, 2m ago");
  check("the small chart draws no height label", svg.kids.some((k) => k.attrs.class === "term-series-ymax"), false);
  check("the small chart has no hover title either -- the values are in the detail modal",
        small.title, "");
  const big = ctx.chart(series("full"), true);
  check("zoomed chart: svg, axis, legend (no hover readout any more)",
        big.kids.map((k) => k.attrs.class || k.className),
        ["term-series-chart", "term-series-axis", "term-series-legend"]);
  check("the legend names the parts, the compaction and the swap",
        big.kids[2].kids.map((k) => k.textContent),
        ["cached input", "input", "write", "compaction", "profile swap"]);
  const zsvg = big.kids[0];
  const ymax = zsvg.kids.filter((k) => k.attrs.class === "term-series-ymax");
  check("the zoomed chart labels its height axis with the maximum",
        ymax.map((k) => k.textContent), ["44 max"]);
  const rule = zsvg.kids.filter((k) => k.attrs.class === "term-series-ymax-rule");
  check("the maximum has a rule level with the largest context, among the axis' own rules",
        [rule.some((k) => k.attrs.y1 === "2.0"), rule.every((k) => k.attrs.y1 === k.attrs.y2)], [true, true]);
  /* The chart carries no pointer readout: the grown chart and the range the
     pointer drags live in the detail modal (gds6-zvwm), so the chart's own
     svg listens to nothing. */
  check("the chart itself listens to no pointer event",
        Object.keys(zsvg.handlers), []);

  // The height axis (claunch-nw9ca, retuned in claunch-nw9ca.1): a log axis
  // whose middle is 1/(1+sqrt(B)) of the top, so 250k of a 1M window sits at
  // half height at B=9; ticked at round values near even steps; a line at the
  // compact threshold.
  const big1 = (n) => [{ input: 2, cache_read: n - 2, cache_write: 0 }];
  const sc = (n, limits) => {
    const r = ctx.scale(big1(n), limits);
    return [r.top, r.fixed];
  };
  const ticks = (n, limits) => ctx.scale(big1(n), limits).ticks;
  check("top is the largest request without a window", sc(367e3, null), [367e3, false]);
  check("top is the window, not the largest request", sc(367e3, { top: 1e6 }), [1e6, true]);
  check("a request over the window pushes the top up to it", sc(2e6, { top: 1e6 }), [2e6, false]);
  check("a 1M window is ticked 100k, 200k, 300k, 500k, 700k",
        ticks(1e3, { top: 1e6 }), [100e3, 200e3, 300e3, 500e3, 700e3]);
  check("a 200k window is ticked 10k, 25k, 50k, 80k, 150k",
        ticks(1e3, { top: 2e5 }), [10e3, 25e3, 50e3, 80e3, 150e3]);
  check("a session of a few dozen tokens is ticked in round small values",
        ctx.scale(big1(44), null).ticks, [2.5, 6, 11, 18, 29]);
  const ratioOf = (n, v, limits) => ctx.scale(big1(n), limits).ratio(v);
  check("the middle of a 1M axis is 250k, where a linear axis put 500k",
        ratioOf(5e3, 250e3, { top: 1e6 }).toFixed(4), "0.5000");
  check("300k sits above the middle of a 1M axis at B=9",
        ratioOf(5e3, 300e3, { top: 1e6 }).toFixed(4), "0.5570");
  check("500k sits well above the middle of a 1M axis",
        ratioOf(5e3, 500e3, { top: 1e6 }).toFixed(3), "0.732");
  check("the axis has its top at the ceiling and zero on the baseline",
        [ratioOf(5e3, 0, { top: 1e6 }), ratioOf(5e3, 1e6, { top: 1e6 })], [0, 1]);
  check("a value over the top is clamped to it", ratioOf(5e3, 1.5e6, { top: 1e6 }), 1);
  check("the largest request changing does not move a position when the window is named",
        [ratioOf(5e3, 3e4, { top: 1e6 }), ratioOf(9e5, 3e4, { top: 1e6 })].map((r) => r.toFixed(6)).every((r, _, a) => r === a[0]), true);
  check("a 44k session sits well above the baseline of a 1M axis",
        ratioOf(44e3, 44e3, { top: 1e6 }).toFixed(3), "0.137");
  const tiny = ctx.scale([{ input: 200, cache_read: 0, cache_write: 0 }, { input: 500, cache_read: 0, cache_write: 0 }], { top: 1e6 });
  check("a session of a few hundred tokens is lifted off the baseline too",
        [tiny.top, tiny.ratio(200).toFixed(4), tiny.ratio(500).toFixed(4)], [1e6, "0.0007", "0.0018"]);
  const sameSize = ctx.scale([{ input: 700, cache_read: 0, cache_write: 0 }], { top: 1e6 });
  check("one request of one size keeps a non-zero axis", [sameSize.top, sameSize.ratio(700).toFixed(4)], [1e6, "0.0025"]);
  // The base is the only knob on this axis, and each value of it is worth
  // holding: 1.4 leaves the chart looking linear (458k near the middle), 5.44
  // put 300k at half height, and 9 — what claunch-nw9ca.1 moved to — puts 250k
  // there.
  const biased = (v, top, b) => Math.log(1 + (b - 1) * (v / top)) / Math.log(b);
  check("base 1.4 would leave 458k near the middle, a linear-looking chart",
        [biased(458e3, 1e6, 1.4).toFixed(3), biased(500e3, 1e6, 1.4).toFixed(3)], ["0.500", "0.542"]);
  check("base 5.44 put 300k at half height of a 1M window",
        biased(300e3, 1e6, 5.44).toFixed(4), "0.4999");
  check("the shipped base 9 puts 250k at half height of a 1M window",
        biased(250e3, 1e6, 9).toFixed(4), "0.5000");
  check("the middle of the axis is top*(sqrt(B)-1)/(B-1) for the base in use",
        Math.round(1e6 * (Math.sqrt(9) - 1) / 8), 250000);
  // The label-overlap check claunch-nw9ca.1 asked for: the tick picker may
  // only place two rules whose labels' boxes clear each other. Before the fix
  // the guard was a bare 0.06 (5.58px) against a 10px box, and 19 of 89
  // measured windows drew overlapping labels. This measures the drawn y of
  // each rule exactly as the chart does and requires every gap to hold a
  // label box.
  const plotH = (96 - 3);
  // The measured height of a 9px label's box in Chromium (claunch-nw9ca.1),
  // not the guard: the guard is this plus a pixel of daylight.
  const labelBox = 10;
  /* The anchor the chart draws each tick's label at, through the function the
     chart itself calls -- so this measures the drawn text, not a parallel
     calculation that could disagree with it (near the ceiling the anchor is
     clamped, which a plain fraction of the plot height does not show). */
  const tickYs = (pts, limits) => {
    const s = ctx.scale(pts, limits);
    return s.ticks.map((v) => ctx.tickLabelY(s.top, v));
  };
  const minGap = (pts, limits) => {
    const ys = tickYs(pts, limits);
    let min = Infinity;
    for (let i = 1; i < ys.length; i++) min = Math.min(min, Math.abs(ys[i] - ys[i - 1]));
    return min;
  };
  for (const win of [1e6, 400e3, 260e3, 200e3]) {
    check(`a ${Math.round(win / 1e3)}k window's tick labels do not overlap (gap >= ${labelBox}px)`,
          minGap(big1(1e3), { top: win }) >= labelBox, true);
  }
  check("the labels of a session of a few dozen tokens do not overlap either",
        minGap(big1(44), null) >= labelBox, true);
  // The picker and the chart must share one geometry. This is the case the
  // fraction-based guard missed: near the ceiling the label anchor is clamped
  // at TERM_SERIES_TICK_LABEL_MIN, so two rules 12.9px apart in the plot can
  // still put their text closer than a box.
  const clamped = [];
  for (let i = 0; i < 400; i++) clamped.push(20000 + i * 3313);
  check("no window in a wide sweep draws two labels closer than a box",
        clamped.every((win) => minGap(big1(win), { top: win }) >= labelBox), true);
  // Boxes exactly a box apart touch: the guard keeps a pixel of daylight so a
  // font-metric or rounding difference cannot flip a touch into an overlap.
  check("the picker keeps more than the bare box between two labels",
        ctx.consts.TERM_SERIES_TICK_LABEL_HEIGHT > labelBox, true);
  check("the label anchor is clamped near the ceiling, which is why the picker uses it",
        [ctx.tickLabelY(1e6, 1e6), ctx.tickLabelY(1e6, 900e3)],
        [ctx.consts.TERM_SERIES_TICK_LABEL_MIN, ctx.consts.TERM_SERIES_TICK_LABEL_MIN]);
  check("the chart's plot height is the zoom height less the inset",
        ctx.consts.TERM_SERIES_ZOOM_HEIGHT - ctx.consts.TERM_SERIES_PLOT_INSET, plotH);
  const side = (label, window, compact) => ({ label, window, compact });
  const lines = (limits, n = 367e3) => ctx.scale(big1(n), limits).compact.map((l) => [l.at, l.labels]);
  check("one threshold, one line", lines({ top: 1e6, sides: [side("a", 1e6, 9e5)] }), [[9e5, ["a"]]]);
  check("equal thresholds of the two sides of a borrowed session are one line",
        lines({ top: 1e6, sides: [side("a", 1e6, 9e5), side("b", 1e6, 9e5)] }), [[9e5, ["a", "b"]]]);
  check("different thresholds are two lines, each knowing its side",
        lines({ top: 1e6, sides: [side("a", 1e6, 9e5), side("b", 2e5, 1.5e5)] }), [[9e5, ["a"]], [1.5e5, ["b"]]]);
  check("no threshold, no line", lines({ top: 1e6, sides: [side("a", 1e6, null)] }), []);
  check("no limits at all, no line", lines(null), []);
  const lineAt = (limits, n = 367e3, zoom = false) => {
    const pts = [0, 1].map((i) => ({ t: 1000 + i * 100, n: i + 1, count: 1, input: 2, cache_read: n - 2, cache_write: 0 }));
    return ctx.chart({ ...series("cap"), points: pts, compactions: [], swaps: [], limits }, zoom).kids[0].kids
      .filter((k) => k.attrs.class === "term-series-compact-line");
  };
  const lim = { top: 1e6, sides: [side("a", 1e6, 9e5)] };
  const one = lineAt(lim);
  check("the threshold line is horizontal across the chart at its height",
        [one.length, one[0].attrs.x1, one[0].attrs.x2, one[0].attrs.y1 === one[0].attrs.y2,
         one[0].attrs.y1], [1, "0", "120", true, "3.0"]);
  check("two sides with the same threshold draw one line", lineAt({ ...lim, sides: [side("a", 1e6, 9e5), side("b", 1e6, 9e5)] }).length, 1);
  check("two sides with different thresholds draw two", lineAt({ ...lim, sides: [side("a", 1e6, 9e5), side("b", 2e5, 1.5e5)] }).length, 2);
  check("a session without a threshold draws no line", lineAt({ top: 1e6, sides: [side("a", 1e6, null)] }).length, 0);
  check("the threshold line stays where it was when the largest request grows",
        lineAt(lim, 5e3)[0].attrs.y1, lineAt(lim, 9e5)[0].attrs.y1);
  const zl = ctx.chart({ ...series("full"), points: [0, 1].map((i) => ({ t: 1000 + i * 100, n: i + 1, count: 1, input: 2, cache_read: 4e5, cache_write: 0 })),
    compactions: [], swaps: [], limits: { top: 1e6, sides: [side("work", 1e6, 9e5), side("lender", 5e5, 4.5e5)] } }, true).kids[0].kids;
  check("the zoomed label names the window as the top",
        zl.filter((k) => k.attrs.class === "term-series-ymax").map((k) => k.textContent), ["1M max, context window"]);
  check("each threshold line is labelled with its side when there are two",
        zl.filter((k) => k.attrs.class === "term-series-ytick" && k.textContent.startsWith("compact")).map((k) => k.textContent),
        ["compact 900000 (work)", "compact 450000 (lender)"]);

  // Request order: one value per request, so a compaction is a fall.
  const edge = (svgEl, part) => svgEl.kids.filter((k) => k.attrs.class === `term-series-line ${part}`)[0]
    .attrs.points.split(" ").map((pt) => Number(pt.split(",")[1]));
  const tops = (svgEl) => edge(svgEl, "cache_read");
  const ys = tops(svg);
  check("the top edge has one point per request", ys.length, 4);
  check("the context falls after the compaction (larger y is lower) and then rises again",
        [ys[2] > ys[1], ys[3] < ys[2]], [true, true]);
  check("the largest context is at the chart's top edge", ys[3] === 2 && ys.every((y) => y >= 2), true);
  // The log height axis: write at the bottom, input above it, cached input at
  // the top, each at its own boundary on the axis of the 44-token request.
  const logY = (v, h = 26, top = 44) =>
    Number((h - 1 - (Math.log(1 + 8 * (v / top)) / Math.log(9)) * (h - 3)).toFixed(1));
  check("the stack's boundaries are on the log axis, last request: write 2, +input 4, +cached 44",
        [edge(svg, "cache_write"), edge(svg, "input"), edge(svg, "cache_read")].map((e) => e[e.length - 1]),
        [logY(2), logY(4), logY(44)]);
  check("the smallest boundary sits above the baseline, the largest context at the top",
        [logY(2), logY(44)], [21.8, 2.0]);
  const huge = ctx.chart({ ...series("full"), points: [0, 1, 2, 3].map((i) => ({
    t: 1000 + i * 100, n: i + 1, count: 1, input: 1e5 * (i + 1), cache_read: 2e8 * (i + 1), cache_write: 3e3 })) }, true);
  check("a large axis is ticked at round values, none above the maximum",
        huge.kids[0].kids.filter((k) => k.attrs.class === "term-series-ytick").map((k) => k.textContent),
        ["40M", "100M", "200M", "300M"]);
  check("the tick whose label would land on the maximum's own label is not drawn "
      + "(gds6-zvwm.3: 500M of a 600M axis sat on \"600M max\")",
        huge.kids[0].kids.some((k) => k.attrs.class === "term-series-ytick" && k.textContent === "500M"), false);
  check("a small axis is ticked in round small values too",
        big.kids[0].kids.filter((k) => k.attrs.class === "term-series-ytick").map((k) => k.textContent),
        ["2.5", "6", "11", "18"]);
  /* Every drawn tick label clears the maximum's label: the band is the one
     the chart draws that label in (top rule + TERM_SERIES_YMAX_LABEL_DROP,
     its box TERM_SERIES_YMAX_LABEL_HEIGHT tall). */
  const maxBox = (() => {
    const y = Number(big.kids[0].kids.find((k) => k.attrs.class === "term-series-ymax").attrs.y);
    return [y - 11, y];
  })();
  check("no drawn tick label reaches into the maximum's label box",
        big.kids[0].kids
          .filter((k) => k.attrs.class === "term-series-ytick")
          .every((k) => Number(k.attrs.y) - 11 >= maxBox[1] || Number(k.attrs.y) <= maxBox[0]),
        true);
  check("the axis row names the first, the middle and the last request with their times",
        big.kids[1].kids.map((k) => k.textContent), ["#1 · 6m ago", "#3 · 3m ago", "#4 · 1m ago"]);
  const lone = ctx.chart({ ...series("cap"), points: [series("cap").points[0]], compactions: [], swaps: [] }, true);
  check("a single request is drawn across the chart, its axis names it once",
        [lone.kids[0].kids[1].attrs.points.split(" ").length, lone.kids[1].kids.map((k) => k.textContent)],
        [2, ["#1 · 6m ago"]]);
  const ps = series("cap").points;
  check("a time maps to a place between the requests around it",
        [ctx.indexAt(ps, 500), ctx.indexAt(ps, 1000), ctx.indexAt(ps, 1150), ctx.indexAt(ps, 1250), ctx.indexAt(ps, 9999)],
        [0, 0, 1.5, 2.5, 3]);
  const bare = ctx.chart({ ...series("cap"), swaps: undefined, compactions: [] }, false);
  check("a series without swap records draws no swap mark",
        bare.kids[0].kids.some((k) => k.attrs.class === "term-series-swap"), false);

  /* ---- the estimated cost (claunch-i6xl2) ---- */
  /* The real price helpers run here, over a table handed in as `modelPrices`
     (the same shape /api/model-prices answers). The chart prices the window's
     totals at the session's model under its profile's provider. */
  const RATES = { input: 1, cache_read: 0.5, cache_write: 2, output: 3 };
  ctx.setPrices({ currency: "$", any: "*", profiles: { work: "deepseek" },
                  prices: { deepseek: { "deepseek-v4.1-flash": RATES } } });
  const price = ctx.price({ context: { model: "deepseek-v4.1-flash" }, profile: "work" });
  check("the overlay prices the session's model under its profile's provider",
        [price.model, price.provider, price.rates === RATES],
        ["deepseek-v4.1-flash", "deepseek", true]);
  const unknown = ctx.price({ context: { model: "unpriced-model" }, profile: "work" });
  check("a model the table does not price resolves to no rates",
        [unknown.model, unknown.rates], ["unpriced-model", null]);
  const costPoints = [
    { t: 1000, n: 1, count: 1, input: 1000, cache_read: 9000, cache_write: 500, output: 200 },
    { t: 1100, n: 2, count: 1, input: 1000, cache_read: 9000, cache_write: 500, output: 200 },
  ];
  const costData = { ...series("cap"), points: costPoints, requests: 2, count: 2,
    totals: { input: 100000, cache_read: 1000000, cache_write: 50000, output: 20000 },
    compactions: [], swaps: [] };
  const priced = ctx.chart(costData, false, price);
  check("the small chart captions what its requests are estimated to cost",
        [priced.kids.length, priced.kids[1].className,
         priced.kids[1].kids.map((k) => [k.className, k.textContent])],
        [2, "term-series-cost",
         [["term-series-cost-total", "≈ $0.7600"],
          ["term-series-cost-parts",
           "r $0.1000 · cr $0.5000 · cw $0.1000 · w $0.0600"]]]);
  check("the split's parts add up to the total it is printed under", (() => {
    const parts = (priced.kids[1].kids[1].textContent.match(/\d+\.\d+/g) || []).map(Number);
    return Math.abs(parts.reduce((a, b) => a + b, 0) - 0.76) < 1e-9;
  })(), true);
  const pricedZoom = ctx.chart(costData, true, price);
  check("the zoomed chart carries the window's estimate under its legend",
        pricedZoom.kids.map((k) => k.attrs.class || k.className),
        ["term-series-chart", "term-series-axis", "term-series-legend", "term-series-cost"]);
  check("...with the same two lines as the small one",
        pricedZoom.kids[3].kids.map((k) => k.textContent),
        ["≈ $0.7600",
         "r $0.1000 · cr $0.5000 · cw $0.1000 · w $0.0600"]);
  /* The Stats table's rule, reused here: cache write is named only when the
     window wrote any (claunch-60y0d.1). */
  const noWrite = ctx.chart({ ...costData, totals: { ...costData.totals, cache_write: 0 } }, false, price);
  check("a window that wrote no cache leaves cw out of the split",
        noWrite.kids[1].kids[1].textContent,
        "r $0.1000 · cr $0.5000 · w $0.0600");
  const unpriced = ctx.chart(costData, false, unknown);
  check("an unpriced model draws no caption", unpriced.kids.length, 1);
  ctx.setPrices(null);
  check("no price table at all draws no caption either",
        ctx.chart(costData, false, ctx.price({ context: { model: "deepseek-v4.1-flash" } })).kids.length, 1);

  // Reading. Both charts read the whole conversation: the 24-hour window is
  // cut in the page (see the window section below), and the capped window (the
  // last 200 requests) can start inside it on a busy session.
  const nowSec = Math.floor(Date.now() / 1000);
  const recent = (win) => series(win, nowSec - 400);
  reply = answer(recent("full"));
  check("nothing before the first answer", ctx.data("s1"), null);
  check("asked out of the batch with the whole conversation",
        calls.map(([p, o]) => [p, o.noBatch]), [["/api/sessions/s1/token-series?window=full", true]]);
  ctx.data("s1");
  check("a read in flight is not asked again", calls.length, 1);
  await settle(); await settle();
  check("the series is drawn once it arrived", ctx.data("s1").window, "full");
  check("the answer repaints the overlay", renders >= 1, true);
  ctx.reads.full.at -= 60000;
  ctx.data("s1");
  check("a stale read is asked again", calls.length, 2);

  // Another session starts afresh; an unavailable answer draws nothing.
  reply = answer({ available: false, reason: "no transcript" });
  ctx.data("s2");
  await settle(); await settle();
  check("an unavailable answer draws nothing", ctx.data("s2"), null);

  // ---- The 24-hour window (gds6-zvwm.3): counted back from now ----
  const now = Date.now();
  const at = (n, hoursAgo) => ({
    t: now / 1000 - hoursAgo * 3600, n, count: 1, input: 1, cache_read: 0, cache_write: 0, output: 0,
  });
  const dayAgo = (h) => now / 1000 - h * 3600;
  const win = ctx.window({
    ...series("full"),
    points: [at(1, 30), at(2, 20), at(3, 1)],
    totals: { input: 99, cache_read: 99, cache_write: 99, output: 99 },
    compactions: [dayAgo(30), dayAgo(2)],
    swaps: [{ at: dayAgo(30), from: "a", to: "b" }, { at: dayAgo(2), from: "b", to: "c" }],
  }, now);
  check("only the requests of the last 24 hours stay", win.points.map((p) => p.n), [2, 3]);
  check("the totals are the kept points', not the whole conversation's",
        win.totals, { input: 2, cache_read: 0, cache_write: 0, output: 0 });
  check("a swap older than the window is dropped", win.swaps.map((s) => s.from), ["b"]);
  /* A compaction is a time, placed with termSeriesIndexAt, which clamps to the
     ends: one left in from before the window is drawn at x=0, as if it had
     happened just now (gds6-zvwm.3, caught in review). */
  check("a compaction older than the window is dropped", win.compactions, [dayAgo(2)]);
  check("the window starts 24 hours back", Math.round(now / 1000 - win.start), 24 * 3600);
  check("a series wholly inside the window is kept as it came, exact totals and all",
        ctx.window({ ...series("full"), points: [at(1, 1)], compactions: [], swaps: [] }, now)
          .totals, series("full").totals);
  check("an old compaction alone still cuts the series, so it is not kept as it came",
        ctx.window({ ...series("full"), points: [at(1, 1)], compactions: [dayAgo(30)] }, now)
          .compactions, []);
  check("a series with every mark inside the window keeps the daemon's exact totals",
        ctx.window({ ...series("full"), points: [at(1, 1)],
                     compactions: [dayAgo(2)],
                     swaps: [{ at: dayAgo(2), from: "b", to: "c" }] }, now).totals,
        series("full").totals);
  check("a day without a request leaves no points",
        ctx.window({ ...series("full"), points: [at(1, 25)] }, now).points, []);

  // ---- The panel: the small chart is the control (gds6-zvwm.3.2) ----
  const panel = ctx.panel("s1", series("cap"), null);
  check("the block holds the small chart and nothing else",
        panel.kids.map((k) => k.className), ["term-series"]);
  check("no detail button is added beside it",
        panel.kids.some((k) => k.className === "term-series-detail" || k.textContent === "detail"), false);
  check("the chart stays small in the block",
        [panel.kids[0].kids[0].attrs.width, panel.kids[0].kids[0].attrs.height], ["120", "26"]);
  check("the chart itself has no hover handler and no hover title",
        [Object.keys(panel.kids[0].kids[0].handlers), panel.kids[0].kids[0].title], [[], ""]);
  check("the block is a button: role, tab stop, and the click it takes",
        [panel.kids[0].attrs.role, panel.kids[0].attrs.tabindex,
         Object.keys(panel.kids[0].handlers).sort()], ["button", "0", ["click", "keydown"]]);
  check("the block says what clicking it does",
        panel.kids[0].title, "open the context chart and drag to sum a range");
  /* A click opens the detail modal, and so do Enter and Space from the
     keyboard — the button this replaced took both. */
  const opened = detailCalls;
  panel.kids[0].handlers.click({});
  check("a click on the chart opens the detail modal", opened, [["s1", null]]);
  const key = (k) => { opened.length = 0; panel.kids[0].handlers.keydown({ key: k }); return opened.length; };
  check("Enter and Space open it from the keyboard, and other keys do not",
        [key("Enter"), key(" "), key("a")], [1, 1, 0]);
  const quiet = ctx.panel("s1", { ...series("full"), points: [] }, null);
  check("a window with no request says so in place of the plot, and opens nothing",
        quiet.kids.map((k) => [k.className, Object.keys(k.handlers)]),
        [["term-series-empty", []]]);
  check("and says which window it means", quiet.kids[0].textContent,
        "no requests in the last 24 hours");

  // ---- A dragged range (gds6-zvwm) ----
  const pts4 = series("full").points;
  const sum = ctx.range(pts4, 1, 3);
  check("a range sums the four billed parts and counts the requests it stands for",
        [sum.sum, sum.requests, sum.grouped, sum.from, sum.to],
        [{ input: 4, cache_read: 75, cache_write: 8, output: 0 }, 3, false, 2, 4]);
  const groups4 = pts4.map((p) => ({ ...p, count: 3 }));
  const gsum = ctx.range(groups4, 0, 1);
  check("a range of grouped points is approximate and counts each group's requests",
        [gsum.grouped, gsum.requests, gsum.from, gsum.to], [true, 6, 1, 2]);
  check("the sentence names the range, its requests, what it sent and its estimate",
        ctx.rangeText(sum, price),
        "#2–#4 · 3 requests · in 4 · cached 75 · write 8 · out 0 · ≈ $0.0001");
  check("a range without rates leaves the estimate out",
        ctx.rangeText(sum, null), "#2–#4 · 3 requests · in 4 · cached 75 · write 8 · out 0");
  check("a grouped range writes ≈ and says why",
        ctx.rangeText(gsum, null),
        "≈ #1–#2 · 6 requests · in 2 · cached 40 · write 4 · out 0" +
        " (a grouped point carries its group's largest request)");
  check("a single request is one request", ctx.rangeText(ctx.range(pts4, 2, 2), null),
        "#3–#3 · 1 request · in 1 · cached 5 · write 4 · out 0");
  check("the detail chart is wider than the small one so a range can be dragged",
        [ctx.consts.TERM_SERIES_DETAIL_WIDTH > 120, ctx.consts.TERM_SERIES_DRAG_MIN > 0], [true, true]);

  if (failures) { console.error(`${failures} failure(s)`); process.exit(1); }
  console.log("termseries_check: ok");
})();
