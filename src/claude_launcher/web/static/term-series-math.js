/* Moved out of app.js by tools/split_app.cjs (docs/web-modules.md).
   index.html loads it as a classic script before app.js, so its top-level
   names are globals there as they were; node can require() it. It declares
   no mutable state and reads no name of app.js. */

/* The base of the chart's log height axis (claunch-nw9ca). The axis maps a
   value v to log_B(1 + (B-1)*v/top) / log_B(B), so 0 sits on the baseline and
   the top on the ceiling. What B sets is where the middle of the axis falls:
   1/(1+sqrt(B)) of the top. The linear axis put 500k at mid-height of a 1M
   window; B=1.4 barely moves it (458k, still a linear look), and B=5.44 puts
   300k there. A pure log floor axis cannot express this: normalizing
   log_b(v/f) to the same floor and top draws the same heights for every base,
   so the midpoint there is set by the floor alone, and reaching 300k would
   need a floor of 90k with every smaller request pinned to the baseline.
   B=9 is what the request asked for next (claunch-nw9ca.1): stronger
   compression, with the middle of a 1M window at 250k instead of 300k. */
const TERM_SERIES_LOG_BASE = 9;
/* How many rules the zoomed chart draws below the top; the top has its own. */
const TERM_SERIES_TICK_COUNT = 6;
/* The zoomed chart's height and the inset its plot area keeps at the top and
   bottom, so a value on the ceiling is not drawn on the border. */
const TERM_SERIES_ZOOM_HEIGHT = 96;
const TERM_SERIES_PLOT_INSET = 3;
/* The height of one tick label's box in pixels, for the 9px label in
   style.css (Chrome getBBox on a rendered chart), plus one pixel of daylight:
   two boxes exactly a box apart touch, and a font-metric or rounding change
   would flip that to an overlap. The tick picker keeps this many pixels
   between the label anchors it chooses (claunch-nw9ca.1: the guard was a bare
   0.06 of the plot height, 5.58px, and 19 of 89 measured windows drew
   overlapping labels). The picker measures in the pixels the chart draws with,
   through termSeriesTickLabelY, rather than in axis fractions: the label
   anchor is clamped near the ceiling, so a fraction of the plot height and the
   drawn box are not the same distance. Measured through Chromium over 911
   windows: 10 leaves 0.005px of clearance, 11 leaves 1.0px, and both fill
   every window with five rules, so the margin costs nothing. */
const TERM_SERIES_TICK_LABEL_HEIGHT = 11;
/* The zoomed chart's label anchor: 2px above the rule, and never above 8px, so
   a rule near the ceiling still leaves its text on the chart. */
const TERM_SERIES_TICK_LABEL_LIFT = 2;
const TERM_SERIES_TICK_LABEL_MIN = 8;

/* The window both charts draw: the last 24 hours counted back from now. That
   anchor is the clock, not the newest request -- the user's choice
   (gds6-zvwm.3), so a session idle for a day draws an explicit note instead
   of showing an old day as if it were now. */
const TERM_SERIES_WINDOW_SECONDS = 24 * 60 * 60;

/* The points of `data` inside the last 24 hours, and the totals of those
   points, as the copy the charts draw. Returns `data` itself when nothing is
   dropped — every point, swap and compaction is inside the window — so the
   daemon's exact totals are kept; otherwise the totals are summed from the
   drawn points (a grouped point carries the largest request of its group, so
   the sum undercounts, and the caption's "≈" stands for that). A window with
   no request comes back with no points: the charts say so rather than draw an
   empty plot as if it were data.

   Everything that is marked on the request-order axis is filtered, not just
   the points: `swaps` (objects with `at`) and `compactions` (epoch seconds)
   are placed with termSeriesIndexAt, which clamps to the ends, so an old mark
   left in would be drawn at x=0 as if it had happened just now
   (gds6-zvwm.3, caught in review). */
function termSeriesWindow(data, now = Date.now()) {
  if (!data || !Array.isArray(data.points) || !data.points.length) return data;
  const until = now / 1000;
  const since = until - TERM_SERIES_WINDOW_SECONDS;
  const points = data.points.filter((p) => Number(p.t) >= since);
  const swaps = (data.swaps || []).filter((m) => Number(m.at) >= since);
  const compactions = (data.compactions || []).filter((m) => Number(m) >= since);
  const kept =
    points.length === data.points.length &&
    swaps.length === (data.swaps || []).length &&
    compactions.length === (data.compactions || []).length;
  if (kept) return data;
  const totals = { input: 0, cache_read: 0, cache_write: 0, output: 0 };
  for (const p of points) {
    for (const key of Object.keys(totals)) totals[key] += Number(p[key]) || 0;
  }
  return { ...data, points, totals, start: since, swaps, compactions };
}

function termSeriesTotal(p) {
  return p.cache_read + p.cache_write + p.input;
}

/* Where a time falls on the request-order axis, as an index into the points:
   between the last request before it and the first one after it, so a
   compaction (which is written before the request that carries the summary)
   sits on the step down. */
function termSeriesIndexAt(pts, at) {
  let lo = 0, hi = pts.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (pts[mid].t < at) lo = mid + 1; else hi = mid;
  }
  if (lo === 0) return 0;
  if (lo >= pts.length) return pts.length - 1;
  return lo - 0.5;
}

/* The height axis of one chart: a log axis whose middle falls at 1/(1+sqrt(B))
   of the top — 250k of a 1M window at B=9 (claunch-nw9ca.1; B=5.44 put 300k
   there, claunch-nw9ca). Zero sits on the baseline and the context window the
   daemon names in `limits.top` on the ceiling, so a small session is lifted
   off the floor instead of flattened against it, and the area under a line is
   still not the tokens sent. A request larger than the window pushes the top
   up to it; a session with no named window is drawn to its largest request.
   Also the auto-compact thresholds to draw as horizontal lines: one per
   distinct value (the two sides of a borrowed session often agree), none that
   fall outside the axis. */
function termSeriesScale(pts, limits) {
  const totals = pts.map(termSeriesTotal);
  const peak = Math.max(1, ...totals);
  const named = limits && Number.isFinite(limits.top) && limits.top > 0 ? limits.top : 0;
  const top = Math.max(named, peak);
  const fixed = named >= peak && named > 0;
  const bias = TERM_SERIES_LOG_BASE - 1;
  const denom = Math.log(TERM_SERIES_LOG_BASE);
  const ratio = (v) => {
    const clamped = Math.max(0, Math.min(v, top));
    return Math.min(1, Math.log(1 + bias * (clamped / top)) / denom);
  };
  const sides = ((limits && limits.sides) || [])
    .filter((x) => x && Number.isFinite(x.compact) && x.compact > 0 && x.compact <= top);
  const lines = [];
  for (const x of sides) {
    const same = lines.find((l) => l.at === x.compact);
    if (same) same.labels.push(x.label); else lines.push({ at: x.compact, labels: [x.label] });
  }
  return {
    peak, top, fixed, ratio, compact: lines,
    ticks: termSeriesTicks(top),
  };
}

/* Where the zoomed chart puts a tick's label anchor, in pixels from the top of
   the svg: above the rule by TERM_SERIES_TICK_LABEL_LIFT, and never above
   TERM_SERIES_TICK_LABEL_MIN. The chart draws with this and the tick picker
   spaces with it, so the distance the picker enforces between two anchors is
   the distance the labels are actually drawn at — the clamp near the ceiling
   would otherwise make a fraction of the plot height enforce more space than
   the labels occupy, and the picker would reject candidates it did not need
   to (claunch-nw9ca.1). */
function termSeriesTickLabelY(top, v) {
  const inset = TERM_SERIES_ZOOM_HEIGHT - TERM_SERIES_PLOT_INSET;
  const ratio = Math.log(1 + (TERM_SERIES_LOG_BASE - 1) * (Math.min(Math.max(v, 0), top) / top)) /
    Math.log(TERM_SERIES_LOG_BASE);
  const rule = TERM_SERIES_ZOOM_HEIGHT - 1 - Math.min(1, ratio) * inset;
  return Math.max(TERM_SERIES_TICK_LABEL_MIN, rule - TERM_SERIES_TICK_LABEL_LIFT);
}

/* The values marked on that axis below `top`: for each even step of the axis'
   height, the round value nearest it, so the rules are spread by eye and the
   labels are numbers a reader recognises (100k, 200k, 300k, 500k, 700k on a 1M
   window at B=9). A round value already carrying a rule is not used twice, and
   the top is not among them -- the chart draws its own rule and label for it.
   Two candidates are only both used when their label anchors are at least one
   label box plus a pixel of daylight apart (TERM_SERIES_TICK_LABEL_HEIGHT),
   measured through termSeriesTickLabelY so the picker and the chart agree on
   where the text goes. The box height is the measured one, not a guess, so
   raising the label's font size in style.css without touching this picker
   cannot quietly reintroduce the overlap of claunch-nw9ca.1. The picker
   under-fills rather than overlaps: it leaves a step empty when no candidate
   clears its neighbours, and the rules that are drawn stay spread. */
function termSeriesTicks(top) {
  if (!(top > 0)) return [];
  const bias = TERM_SERIES_LOG_BASE - 1;
  /* The round values a chart can mark: 1, 1.5, 2, 2.5, 3, 4, 5, 6, 7, 7.5, 8
     times each power of ten below the top, and whole numbers under a
     hundred. */
  const cands = [];
  for (let v = 1; v < 100 && v < top; v++) cands.push(v);
  const decade = Math.pow(10, Math.floor(Math.log10(Math.max(1, top))));
  for (const d of [decade / 10, decade, decade * 10]) {
    for (const m of [1, 1.5, 2, 2.5, 3, 4, 5, 6, 7, 7.5, 8]) {
      const v = d * m;
      if (v >= 1 && v < top && !cands.includes(Number(v.toPrecision(6)))) {
        cands.push(Number(v.toPrecision(6)));
      }
    }
  }
  const place = (v) => Math.log(1 + bias * (v / top)) / Math.log(TERM_SERIES_LOG_BASE);
  const out = [];
  for (let i = 1; i < TERM_SERIES_TICK_COUNT; i++) {
    const want = i / TERM_SERIES_TICK_COUNT;
    let best = null;
    for (const v of cands) {
      if (out.includes(v)) continue;
      const y = termSeriesTickLabelY(top, v);
      if (out.some((o) => Math.abs(termSeriesTickLabelY(top, o) - y) < TERM_SERIES_TICK_LABEL_HEIGHT)) continue;
      if (best === null || Math.abs(place(v) - want) < Math.abs(place(best) - want)) best = v;
    }
    if (best !== null) out.push(best);
  }
  return out.sort((a, b) => a - b);
}

/* A tick's label: 0, 7.5, 300k, 1M. A value under a thousand keeps one
   decimal when it has one, so a small session's axis does not round two
   rules onto the same label. */
function termSeriesTick(v) {
  if (!(v > 0)) return "0";
  for (const [size, unit] of [[1e9, "B"], [1e6, "M"], [1e3, "k"]]) {
    if (v >= size) return `${Math.round((v / size) * 100) / 100}${unit}`;
  }
  return Number.isInteger(v) ? String(v) : String(Math.round(v * 10) / 10);
}

/* The requests a dragged range holds: the four billed parts summed over the
   drawn points, the number of requests they stand for, and whether any point
   is a group's largest request rather than a request (sessionstats.series
   groups past `points`, and a grouped point carries the largest of its
   group) — `grouped` makes the sum approximate and says so. */
function termSeriesRange(pts, lo, hi) {
  const sum = { input: 0, cache_read: 0, cache_write: 0, output: 0 };
  let requests = 0, grouped = false;
  for (let i = lo; i <= hi; i++) {
    const p = pts[i];
    for (const key of Object.keys(sum)) sum[key] += Number(p[key]) || 0;
    const count = Number(p.count) || 1;
    requests += count;
    if (count > 1) grouped = true;
  }
  return { sum, requests, grouped, from: pts[lo].n, to: pts[hi].n };
}

if (typeof module !== "undefined" && module.exports) module.exports = {
  termSeriesWindow, termSeriesTotal, termSeriesIndexAt, termSeriesScale, termSeriesTickLabelY,
  termSeriesTicks, termSeriesTick, termSeriesRange,
};
