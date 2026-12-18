/* The throughput reading, as the dashboard draws it, run against the real
   functions from app.js.

   The daemon hangs a `tps` block on a session that goes through the metering
   shim — the cumulative window's tokens/s, the last call's time to first
   token, the model, a short rolling median — or nothing at all for a session
   that never does (the OAuth routes). Three places draw it: the rail row's own
   line, the open briefing card's chip, and the overlay on the PTY (whose
   stacked glance block carries the pills that used to sit in the header,
   claunch-nj8xk). The rules these checks hold (claunch-7tehu):

   - The aggregated rate is drawn always and in its own area: the cumulative
     30-second window's tokens/s (`tps_window` from the daemon, or the live
     board's estimate while a call is in flight). A state word — waiting,
     working, waiting for input, idle, streaming — is drawn in a separate
     area and never replaces the rate.
   - Absence is drawn as nothing. No `tps` block means no line, no chip, a
     hidden badge and a hidden overlay — never "0 tok/s".
   - A call that was not counted (an error answer) still shows that the
     session called out: its HTTP status stands where the number would.
   - A session that has gone quiet shows `idle` in the state area and no rate
     number (its last one would be stale); a reading older than the daemon's
     bound dims (`stale`) instead of vanishing.
   - A payload from a daemon that predates `tps_window` falls back to the last
     call's `tps`, so old daemons keep drawing a number.
   - The rate is tokens over the whole call, one definition for every row.
     The latency beside it is the first token when the answer streamed and the
     first byte when it arrived in one piece.
   - The cache's share of the prompt rides with the rate of the same call, and
     the window's mean time to first token rides with the last call's. Both
     are absent rather than zero when the record cannot say, and neither is
     claimed for a call in flight.
   - The overlay's rate area carries the big number, its chart and the last
     call's metrics; the state area is its own block beneath it. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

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

/* A DOM just deep enough: elements with a class list, children and a
   title; `$` hands out the header/terminal nodes by id. */
function node(tag, cls, text) {
  const n = {
    tag, className: cls || "", textContent: text ?? "", title: "", kids: [],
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
    append(...cs) { n.kids.push(...cs); },
    appendChild(c) { n.kids.push(c); return c; },
    replaceChildren(...cs) { n.kids = cs; },
  };
  return n;
}
const dom = {
  "term-tps-overlay": node("div", "hidden"),
  "terminal": node("div", ""),
};

/* tpsSparkline builds real SVG through document.createElementNS, which this
   DOM does not carry; the checks below read the rate/state structure around
   it, so the chart is a marker node here. */
const tpsSparkline = () => node("svg", "term-tps-chart");

const ctx = {};
new Function(
  "exports", "el", "$", "sessionsCache", "currentName", "railOpen", "tpsSparkline",
  ["fmtAge", "modelShort", "terminalOnScreen", "tpsFmt", "tpsAgeSecs", "ttftFmt",
   "tpsRateInfo", "tpsLatencyText", "tpsAvgLatencyText", "tpsSecs", "tpsLiveText",
   "tpsCacheText", "tpsText", "tpsStateText", "tpsTooltip", "tpsStaleClass", "tpsRailLine",
   "tpsErrorText", "tpsErrorClass", "tpsChip", "renderTermTps",
   "tpsTtftBaseline", "tpsWaitBaselineText", "tpsSpan", "tpsWorkingText",
   "tpsAwaiting"].map(slice).join("\n") + `
exports.text = tpsText;
exports.state = tpsStateText;
exports.errorText = tpsErrorText;
exports.tooltip = tpsTooltip;
exports.rail = tpsRailLine;
exports.chip = tpsChip;
exports.render = renderTermTps;
exports.live = tpsLiveText;
exports.working = tpsWorkingText;
exports.span = tpsSpan;
exports.awaiting = tpsAwaiting;
exports.setSessions = (s) => { sessionsCache = s; };
exports.setCurrent = (n) => { currentName = n; };
exports.setRailOpen = (v) => { railOpen = v; };
`)(ctx, node, (id) => dom[id], [], null, false, tpsSparkline);

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

const AT = new Date(Date.now() - 45_000).toISOString();          // 45s ago
const OLD = new Date(Date.now() - 3_600_000).toISOString();      // 1h ago
/* 38.06, not 38.05: toFixed(1) on the binary neighbour of 38.05 gives 38.0,
   and the check is about the format, not about float rounding. */
const FAST = {
  ts: AT, model: "deepseek-flash", status: 200, counted: true, tps: 38.06,
  idle: false, age_s: 45, max_age_s: 600,
  ttft_ms: 715, ttfb_ms: 733, output_tokens: 16, input_tokens: 36, cache_read: 0,
  window: 4, tps_median: 35.2, tps_median_n: 4, ttft_ms_median: 900,
  upstream: "https://api.deepseek.com/v1",
};
/* The same session with the daemon's cumulative 30-second window aggregate
   (claunch-7tehu): the number the surfaces now show by default. */
const WINDOWED = { ...FAST, tps_window: 29.4, tps_window_s: 30, tps_window_calls: 6 };
/* What the daemon sends for a session that has been quiet past its window:
   the last call is still dated and named, and there is no rate anywhere. */
const IDLE = {
  ts: OLD, model: "deepseek-flash", status: 200, counted: true,
  idle: true, age_s: 3600, max_age_s: 600,
  tps: null, ttft_ms: null, ttfb_ms: null,
  output_tokens: null, input_tokens: null, cache_read: null,
  window: 0, tps_median: null, tps_median_n: 0, ttft_ms_median: null,
  tps_window: null, tps_window_s: 30, tps_window_calls: 0,
  upstream: "https://api.deepseek.com/v1",
};
const BIG = { ...FAST, tps: 248.75, ttft_ms: 1054, ttfb_ms: 1067 };
const ERR = { ts: AT, model: null, status: 502, counted: false, tps: null, ttft_ms: null,
              window: 1, tps_median: null, ttft_ms_median: null };
/* A rate limit from the upstream (claunch-waakh.1). */
const RATE = { ts: AT, model: null, status: 429, counted: false, tps: null,
               ttft_ms: null, ttfb_ms: 1801, window: 1, tps_median: null,
               tps_median_n: 0, ttft_ms_median: null, max_age_s: 600, idle: false };
const BODY_ERR = { ...RATE, status: 200, error: { type: "overloaded_error",
                                                 message: "Overloaded" } };
const RATE_WITH_TYPE = { ...RATE, error: { type: "rate_limit_error",
                                           message: "rate limit exceeded" } };
/* A reading from a daemon that predates the window bound. */
const STALE = { ...FAST, ts: OLD, age_s: 3600, max_age_s: undefined,
                window: 1, tps_median: 38.06 };
/* A whole-body answer: its rate is the call's own, latency is the first byte. */
const WHOLE = { ...FAST, tps: 2.41, ttft_ms: null, ttfb_ms: 3158 };
const CACHED = { ...FAST, cache_read: 124570, cache_write: 0,
                 prompt_tokens: 128393, cache_hit_ratio: 0.9702,
                 cache_hit_ratio_window: 0.9684, cache_hit_n: 4 };
const CACHE_BREAK = { ...FAST, cache_read: 30464, cache_write: 0,
                      prompt_tokens: 327897, cache_hit_ratio: 0.0929,
                      cache_hit_ratio_window: 0.9008, cache_hit_n: 10,
                      cache_miss_n: 1 };

const PI = { name: "pi", harness: "pi", tps: FAST };
const WINDOWED_S = { name: "windowed", harness: "claude", status: "busy", tps: WINDOWED };
const CLAUDE = { name: "ds4", harness: "claude", tps: BIG };
const BROKEN = { name: "broken", harness: "claude", tps: ERR };
const QUIET = { name: "quiet", harness: "claude", tps: STALE };
const GONE = { name: "gone-quiet", harness: "claude", tps: IDLE };
const WHOLEBODY = { name: "whole", harness: "claude", tps: WHOLE };
const OAUTH = { name: "nc", harness: "claude" };                 // never metered

/* ---- the rate glance ---- */
check("tokens/s with one decimal, and the time to first token",
      ctx.text(FAST), "38.1 tok/s · ttft 715ms");
check("a cumulative window aggregate wins over the last call's rate",
      ctx.text(WINDOWED), "29.4 tok/s · ttft 715ms");
check("a big number drops the decimal, a slow first token reads in seconds",
      ctx.text(BIG), "249 tok/s · ttft 1.1s");
check("an uncounted error answer shows its status where the number would be",
      ctx.text(ERR), "HTTP 502");
check("no block at all is an empty string, never a zero", ctx.text(null), "");
check("a session that has gone quiet draws no stale number, only its state",
      [ctx.text(IDLE), ctx.state(null, IDLE)], ["", "idle"]);

/* ---- why the last call failed (claunch-waakh.1) ---- */
check("a rate limit shows its HTTP status where the number would be",
      ctx.text(RATE), "HTTP 429");
check("...and the backend's error type when it sent one",
      ctx.text(RATE_WITH_TYPE), "HTTP 429 · rate_limit_error");
check("an error inside a 200 has no status to show, so its type stands in",
      ctx.text(BODY_ERR), "overloaded_error");
check("...and an error with no type of its own still reads as the status",
      ctx.text({ ...RATE, status: 500, error: {} }), "HTTP 500");
check("a session with nothing in flight keeps its failure and its state apart",
      [ctx.text({ ...RATE, live: { state: "idle", inflight: 0, rate: 0 } }),
       ctx.state(null, { ...RATE, live: { state: "idle", inflight: 0, rate: 0 } })],
      ["HTTP 429", "idle"]);
check("a retry that is already streaming keeps the failure on the line",
      ctx.text({ ...RATE, live: { state: "streaming", inflight: 1, rate: 42 } }),
      "HTTP 429 · ≈42.0 tok/s");
check("a quiet row draws no alarm about a call outside its window",
      [ctx.text({ ...RATE, idle: true }), ctx.errorText({ ...RATE, idle: true })],
      ["", ""]);
check("a call that went through has no error token",
      [ctx.errorText(FAST), ctx.errorText(null)], ["", ""]);
check("the tooltip names the failure and repeats the backend's words",
      ctx.tooltip(RATE_WITH_TYPE)
        .includes("that call failed: HTTP 429 · rate_limit_error -- rate limit exceeded"),
      true);
check("...and an error carried inside a 200 is dated like any other call",
      ctx.tooltip(BODY_ERR).split("\n")[0], "last call 45s ago (HTTP 200)");
check("the failed reading is classed for the alarm colour, a good one is not",
      [ctx.rail({ name: "rate", tps: RATE }).className,
       ctx.rail({ name: "ok", tps: FAST }).className],
      ["rail-tps-line err", "rail-tps-line"]);

/* ---- the cache's share of that call (claunch-k196e) ---- */
check("a measured cache share rides on the glance, in words where there is room",
      ctx.text(CACHED), "38.1 tok/s · ttft 715ms · cache 97%");
check("...and as the bare percentage in the places it has to fit",
      ctx.text(CACHED, true), "38.1 tok/s · ttft 715ms · 97%");
check("a call that read nothing from the cache is a measured 0%, not absence",
      ctx.text({ ...FAST, prompt_tokens: 36, cache_hit_ratio: 0 }), "38.1 tok/s · ttft 715ms · cache 0%");
check("a record that cannot give a share draws nothing extra",
      [ctx.text({ ...FAST, cache_hit_ratio: null }),
       ctx.text({ ...FAST, cache_hit_ratio: null }, true)],
      ["38.1 tok/s · ttft 715ms", "38.1 tok/s · ttft 715ms"]);
check("a single cache break shows the window share and miss count beside the low last call",
      ctx.text(CACHE_BREAK), "38.1 tok/s · ttft 715ms · cache 9% · win 90%, 1 miss/10");
check("...and in the compact rail form too", ctx.text(CACHE_BREAK, true),
      "38.1 tok/s · ttft 715ms · 9% · win 90%, 1 miss/10");
check("a window share that differs without a miss rides without a miss count",
      ctx.text({ ...CACHE_BREAK, cache_miss_n: 0, cache_hit_n: 5,
                 cache_hit_ratio_window: 0.97 }),
      "38.1 tok/s · ttft 715ms · cache 9% · win 97%");

/* ---- the window's mean time to first token (claunch-k196e.1) ---- */
const AVG = { ...FAST, ttft_ms_mean: 900, ttft_ms_n: 4 };
check("the window's mean rides beside the last call's time to first token",
      ctx.text(AVG), "38.1 tok/s · ttft 715ms · avg 900ms");
check("...and in the compact rail form too", ctx.text(AVG, true),
      "38.1 tok/s · ttft 715ms · avg 900ms");
check("one call is not an average of itself",
      ctx.text({ ...AVG, ttft_ms_n: 1 }), "38.1 tok/s · ttft 715ms");
check("a first-byte call gets no ttft average — different clock",
      ctx.text({ ...WHOLE, ttft_ms_mean: 900, ttft_ms_n: 4 }),
      "2.4 tok/s · first byte 3.2s");
check("the tooltip names the mean and how many calls it is over",
      ctx.tooltip(AVG).includes("mean time to first token 900ms over the last 4 calls"),
      true);
check("a window of one call has no mean line", ctx.tooltip(FAST).includes("mean time"), false);

/* ---- the story ---- */
const tip = ctx.tooltip(FAST);
check("the tooltip dates the call and names the model",
      tip.split("\n")[0], "last call 45s ago on deepseek-flash (HTTP 200)");
check("...gives the token counts behind the rate",
      tip.includes("38.1 tokens/s over the whole call, 16 out, 36 in"), true);
check("...and the rolling median with both bounds of its window",
      tip.includes("median over 4 calls in the last 10m: 35.2 tok/s, ttft 900ms"), true);
check("...and where the call went", tip.includes("via https://api.deepseek.com/v1"), true);
check("an error answer's tooltip has no rate lines",
      ctx.tooltip(ERR).includes("tokens/s"), false);
const cachedTip = ctx.tooltip(CACHED);
check("the tooltip names the share and the two counts behind it",
      cachedTip.includes("cache hit 97.0%: 124570 of 128393 prompt tokens"), true);
check("...and the share over the window, with both of its bounds",
      cachedTip.includes("cache hit 96.8% over the last 4 calls in 10m"), true);
check("...and the window's miss count, with what counts as a miss",
      ctx.tooltip(CACHE_BREAK).includes(
        "cache hit 90.1% over the last 10 calls in 10m — 1 miss (under 50% cached)"),
      true);
check("a window with no misses carries no miss count",
      ctx.tooltip({ ...CACHED, cache_miss_n: 0 }).includes("miss"), false);
check("a record without a share says nothing about the cache",
      ctx.tooltip(FAST).includes("cache hit"), false);
check("one call in the window is not a window: no share line",
      ctx.tooltip({ ...CACHED, cache_hit_n: 1 }).includes("over the last"), false);

/* ---- a session that went quiet ---- */
const quiet = ctx.tooltip(IDLE);
check("the quiet row still dates the last call and names the model",
      quiet.split("\n")[0], "last call 1h00m ago on deepseek-flash (HTTP 200)");
check("...and says why there is no number",
      quiet.includes("no call in the last 10m"), true);
check("...and carries no rate line at all", quiet.includes("tokens/s"), false);
check("...and no median either", quiet.includes("median over"), false);

/* ---- a whole-body answer: a rate, with the first byte for its latency ---- */
check("a whole-body answer is drawn like any other, on its own rate",
      ctx.text(WHOLE), "2.4 tok/s · first byte 3.2s");
check("...and its tooltip names the same window as everyone else's",
      ctx.tooltip(WHOLE).includes("2.4 tokens/s over the whole call, 16 out, 36 in"), true);
check("...and gives the first byte where a streamed call would give a ttft",
      ctx.tooltip(WHOLE).includes("first byte 3.2s"), true);

/* ---- the rail row's line ---- */
const line = ctx.rail(PI);
check("the rail line is a bolt, the glance and the age, with the story on hover",
      [line.className, line.kids.map((k) => k.textContent), line.title === tip],
      ["rail-tps-line", ["⚡", "38.1 tok/s · ttft 715ms", "45s ago"], true]);
const wline = ctx.rail(WINDOWED_S);
check("the rail line draws the window aggregate and the state in its own span",
      [wline.kids.map((k) => [k.className, k.textContent])],
      [[["rail-tps-bolt", "⚡"], ["rail-tps", "29.4 tok/s · ttft 715ms"],
        ["rail-tps-state", "working"], ["rail-tps-age", "45s ago"]]]);
check("a reading an hour old from a daemon with no bound still dims",
      ctx.rail(QUIET).className, "rail-tps-line stale");
check("a quiet session's line has no rate and its state word in the separate span",
      [ctx.rail(GONE).className,
       ctx.rail(GONE).kids.map((k) => [k.className, k.textContent])],
      ["rail-tps-line stale idle",
       [["rail-tps-bolt", "⚡"], ["rail-tps", ""], ["rail-tps-state", "idle"],
        ["rail-tps-age", "1h00m ago"]]]);
check("an error answer still gets a line", ctx.rail(BROKEN).kids[1].textContent, "HTTP 502");
check("a whole-body answer's rate reaches the rail line too",
      ctx.rail(WHOLEBODY).kids[1].textContent, "2.4 tok/s · first byte 3.2s");
check("a session that never went through the shim gets no line at all",
      ctx.rail(OAUTH), null);
check("the rail line carries the share in its compact form",
      ctx.rail({ name: "cached", tps: CACHED }).kids.map((k) => k.textContent),
      ["⚡", "38.1 tok/s · ttft 715ms · 97%", "45s ago"]);
check("...and adds the window share and miss count when the last call hides a break",
      ctx.rail({ name: "break", tps: CACHE_BREAK }).kids.map((k) => k.textContent),
      ["⚡", "38.1 tok/s · ttft 715ms · 9% · win 90%, 1 miss/10", "45s ago"]);

/* ---- the card chip ---- */
const chipParts = (n) => n && n.kids.map((k) => [k.className, k.textContent]);
const CACHED_LIVE = { ...CACHED, live: { window_s: 30, bin_s: 0.5,
                                         inflight: 1, state: "streaming", rate: 41.25 } };
const LIVE_ONLY = { live: { window_s: 30, bin_s: 0.5, inflight: 1,
                            state: "waiting", rate: 0, since_s: 0.5 } };
const LIVE_IDLE = { ...CACHED, live: { window_s: 30, bin_s: 0.5, inflight: 0,
                                      state: "idle", rate: 0 } };
ctx.setSessions([PI, CLAUDE, BROKEN, QUIET, GONE, WHOLEBODY, OAUTH,
                 { name: "cached", harness: "claude", tps: CACHED },
                 { name: "livec", harness: "claude", tps: CACHED_LIVE },
                 { name: "liveonly", harness: "claude", tps: LIVE_ONLY },
                 { name: "rate", harness: "claude", tps: RATE },
                 { name: "busyidle", harness: "claude", status: "busy", tps: LIVE_IDLE },
                 { name: "busywait", harness: "claude", status: "busy", tps: LIVE_ONLY },
                 { name: "busyflat", harness: "claude", status: "busy", tps: CACHED },
                 { name: "busygone", harness: "claude", status: "busy", tps: IDLE },
                 { name: "idleflat", harness: "claude", status: "idle", tps: CACHED },
                 { name: "windowed", harness: "claude", status: "busy", tps: WINDOWED }]);
check("the chip is the rate with the story on hover",
      [chipParts(ctx.chip("pi")), ctx.chip("pi").className, ctx.chip("pi").title === tip],
      [[["sess-brief-tps-rate", "38.1 tok/s · ttft 715ms"]], "sess-brief-tps", true]);
check("a busy session's chip puts its state in its own span, beside the rate",
      chipParts(ctx.chip("windowed")),
      [["sess-brief-tps-rate", "29.4 tok/s · ttft 715ms"],
       ["sess-brief-tps-state", "working"]]);
check("and dims when stale", ctx.chip("quiet").className, "sess-brief-tps stale");
check("a session that went quiet draws its state word and no stale rate",
      [chipParts(ctx.chip("gone-quiet")), ctx.chip("gone-quiet").className],
      [[["sess-brief-tps-rate", ""], ["sess-brief-tps-state", "idle"]],
       "sess-brief-tps stale idle"]);
check("and a whole-body answer's rate is drawn on the chip too",
      chipParts(ctx.chip("whole")), [["sess-brief-tps-rate", "2.4 tok/s · first byte 3.2s"]]);
check("no chip for an unmetered session, nor for one the rail no longer knows",
      [ctx.chip("nc"), ctx.chip("gone")], [null, null]);
check("the chip carries the share compactly, as the rail does",
      chipParts(ctx.chip("cached")), [["sess-brief-tps-rate", "38.1 tok/s · ttft 715ms · 97%"]]);
check("the chip carries a failed call's status, in the alarm colour",
      [chipParts(ctx.chip("rate")), ctx.chip("rate").className],
      [[["sess-brief-tps-rate", "HTTP 429"]], "sess-brief-tps err"]);

/* ---- the PTY overlay (its stacked glance block carries the old header pills) ---- */
ctx.setCurrent("ds4");
ctx.render();
const overlayAreas = () => dom["term-tps-overlay"].kids
  .map((k) => [k.className, k.kids.map((c) => [c.className, c.textContent])]);
check("the overlay draws the aggregate in the rate area, with the call's reading",
      [dom["term-tps-overlay"].className, overlayAreas()],
      ["term-tps-overlay",
       [["term-tps-rate",
         [["term-tps-big", "249 tok/s"],
          ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
          ["term-tps-small term-tps-metrics", "ttft 1.1s"]]],
        ["term-tps-glance",
         [["term-tps-glance-rate", "249 tok/s · ttft 1.1s"]]]]]);

ctx.setCurrent("windowed");
ctx.render();
check("a busy session stacks the rate and state pills separately in the glance block",
      overlayAreas(),
      [["term-tps-rate",
        [["term-tps-big", "29.4 tok/s"],
         ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
         ["term-tps-small term-tps-metrics", "ttft 715ms"]]],
       ["term-tps-state", [["term-tps-state-text", "working"]]],
       ["term-tps-glance",
        [["term-tps-glance-rate", "29.4 tok/s · ttft 715ms"],
         ["term-tps-glance-state", "working"]]]]);

ctx.setRailOpen(true);                       // the rail covers the terminal (phone)
ctx.render();
check("the overlay leaves with the terminal (there is no header badge left)",
      dom["term-tps-overlay"].classList.contains("hidden"), true);
ctx.setRailOpen(false);

ctx.setCurrent("broken");
ctx.render();
const glanceOf = () => dom["term-tps-overlay"].kids.find((k) => k.className === "term-tps-glance");
const glanceRateOf = () => {
  const g = glanceOf();
  const r = g && g.kids.find((k) => k.className === "term-tps-glance-rate");
  return r ? r.textContent : null;
};
check("an error answer's rate pill and overlay say so instead of a rate",
      [dom["term-tps-overlay"].kids[0].kids[0].textContent, glanceRateOf()],
      ["HTTP 502", "HTTP 502"]);

ctx.setCurrent("quiet");
ctx.render();
check("a stale reading dims the overlay", dom["term-tps-overlay"].className,
      "term-tps-overlay stale");

ctx.setCurrent("gone-quiet");
ctx.render();
check("a quiet session's glance keeps only the state pill",
      [dom["term-tps-overlay"].className, overlayAreas()],
      ["term-tps-overlay stale idle",
       [["term-tps-rate",
         [["term-tps-small term-tps-when", "deepseek flash · 1h00m ago"]]],
        ["term-tps-state", [["term-tps-state-text", "idle"]]],
        ["term-tps-glance",
         [["term-tps-glance-state", "idle"]]]]]);

ctx.setCurrent("cached");
ctx.render();
check("the glance names the share beside the call's latency",
      [glanceRateOf(), overlayAreas()],
      ["38.1 tok/s · ttft 715ms · cache 97%",
       [["term-tps-rate",
         [["term-tps-big", "38.1 tok/s"],
          ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
          ["term-tps-small term-tps-metrics", "ttft 715ms · cache 97%"]]],
        ["term-tps-glance",
         [["term-tps-glance-rate", "38.1 tok/s · ttft 715ms · cache 97%"]]]]]);

ctx.setCurrent("livec");
ctx.render();
check("a streaming call puts its estimate in the rate area and streaming in the state area",
      overlayAreas(),
      [["term-tps-rate",
        [["term-tps-big", "≈41.3 tok/s"],
         ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
         ["term-tps-small term-tps-metrics", "ttft 715ms · cache 97%"]]],
       ["term-tps-state", [["term-tps-state-text", "streaming"]]],
       ["term-tps-glance",
        [["term-tps-glance-rate", "≈41.3 tok/s"],
         ["term-tps-glance-state", "streaming"]]]]);

ctx.setCurrent("liveonly");
ctx.render();
check("a live call with no finished call behind it keeps the state area and its pill alone",
      overlayAreas(),
      [["term-tps-state", [["term-tps-state-text", "waiting 0.5s"]]],
       ["term-tps-glance",
        [["term-tps-glance-state", "waiting 0.5s"]]]]);

/* ---- endpoint wait vs. local work vs. idle (claunch-i6xl2.1) ---- */
ctx.setCurrent("busywait");
ctx.render();
check("a call out with nothing back yet is the endpoint's wait, even while busy",
      overlayAreas(),
      [["term-tps-state", [["term-tps-state-text", "waiting 0.5s"]]],
       ["term-tps-glance",
        [["term-tps-glance-state", "waiting 0.5s"]]]]);

ctx.setCurrent("busyidle");
ctx.render();
check("no call out and a busy harness reads working, beside the last rate",
      overlayAreas(),
      [["term-tps-rate",
        [["term-tps-big", "38.1 tok/s"],
         ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
         ["term-tps-small term-tps-metrics", "ttft 715ms · cache 97%"]]],
       ["term-tps-state", [["term-tps-state-text", "working"]]],
       ["term-tps-glance",
        [["term-tps-glance-rate", "38.1 tok/s · ttft 715ms · cache 97%"],
         ["term-tps-glance-state", "working"]]]]);

ctx.setCurrent("busyflat");
ctx.render();
check("a busy session with no live board keeps its last rate beside working",
      overlayAreas(),
      [["term-tps-rate",
        [["term-tps-big", "38.1 tok/s"],
         ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
         ["term-tps-small term-tps-metrics", "ttft 715ms · cache 97%"]]],
       ["term-tps-state", [["term-tps-state-text", "working"]]],
       ["term-tps-glance",
        [["term-tps-glance-rate", "38.1 tok/s · ttft 715ms · cache 97%"],
         ["term-tps-glance-state", "working"]]]]);

ctx.setCurrent("busygone");
ctx.render();
check("...and a busy session whose last call fell out of the window has no rate to keep",
      overlayAreas(),
      [["term-tps-rate",
        [["term-tps-small term-tps-when", "deepseek flash · 1h00m ago"]]],
       ["term-tps-state", [["term-tps-state-text", "working"]]],
       ["term-tps-glance",
        [["term-tps-glance-state", "working"]]]]);

ctx.setCurrent("idleflat");
ctx.render();
check("a session that is not busy keeps the rate and names idle in its own block",
      overlayAreas(),
      [["term-tps-rate",
        [["term-tps-big", "38.1 tok/s"],
         ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
         ["term-tps-small term-tps-metrics", "ttft 715ms · cache 97%"]]],
       ["term-tps-state", [["term-tps-state-text", "idle"]]],
       ["term-tps-glance",
        [["term-tps-glance-rate", "38.1 tok/s · ttft 715ms · cache 97%"],
         ["term-tps-glance-state", "idle"]]]]);

ctx.setCurrent("whole");
ctx.render();
check("a whole-body answer reaches the rate area and the glance, with its first byte",
      [glanceRateOf(), overlayAreas()],
      ["2.4 tok/s · first byte 3.2s",
       [["term-tps-rate",
         [["term-tps-big", "2.4 tok/s"],
          ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
          ["term-tps-small term-tps-metrics", "first byte 3.2s"]]],
        ["term-tps-glance",
         [["term-tps-glance-rate", "2.4 tok/s · first byte 3.2s"]]]]]);

/* The live poll repaints twice a second, and most of those answers read the
   same (claunch-i3es6): an unchanged overlay keeps its nodes, and one that
   reads differently is rebuilt. */
{
  const overlay = dom["term-tps-overlay"];
  const kept = overlay.kids;
  let rebuilt = 0;
  const replace = overlay.replaceChildren;
  overlay.replaceChildren = (...cs) => { rebuilt++; replace(...cs); };
  ctx.render();
  ctx.render();
  check("an overlay that reads the same is not rebuilt",
        [rebuilt, overlay.kids === kept], [0, true]);
  ctx.setCurrent("ds4");
  ctx.render();
  check("and one that reads differently is",
        [rebuilt, overlay.kids[0].kids[0].textContent], [1, "249 tok/s"]);
  ctx.setCurrent("whole");
  ctx.render();
  overlay.replaceChildren = replace;
}

ctx.setCurrent("nc");
ctx.render();
check("a session with no record hides the overlay — nothing is drawn as zero",
      dom["term-tps-overlay"].classList.contains("hidden"), true);

ctx.setCurrent(null);
ctx.render();
check("and so does no session at all",
      dom["term-tps-overlay"].classList.contains("hidden"), true);

// Live (claunch-2fut4): the aggregate keeps its place and the state is drawn
// separately.
const LIVE = (live) => ({ ...FAST, live: { window_s: 30, bin_s: 0.5, inflight: 1, ...live } });
check("a call that is streaming reads its live estimate",
      ctx.text(LIVE({ state: "streaming", rate: 41.25 })), "≈41.3 tok/s");
check("a call with nothing back yet reads waiting in the state area",
      [ctx.state(null, LIVE({ state: "waiting", rate: 0, since_s: 3.21 })),
       ctx.state(null, LIVE({ state: "waiting", rate: 0, since_s: 42.6 }))],
      ["waiting 3.2s", "waiting 43s"]);
check("...and the aggregate rate stays beside it",
      ctx.text(LIVE({ state: "waiting", rate: 0, since_s: 3.21 })),
      "38.1 tok/s · ttft 715ms");
check("nothing in flight reads idle while the rate area keeps the number",
      [ctx.text(LIVE({ state: "idle", inflight: 0, rate: 0 })),
       ctx.state(null, LIVE({ state: "idle", inflight: 0, rate: 0 }))],
      ["38.1 tok/s · ttft 715ms", "idle"]);
check("the live states are classed apart",
      [ctx.rail({ name: "a", tps: LIVE({ state: "streaming", rate: 5 }) }).className,
       ctx.rail({ name: "b", tps: LIVE({ state: "idle", inflight: 0, rate: 0 }) }).className],
      ["rail-tps-line live", "rail-tps-line stale idle"]);
check("the tooltip says what is in flight before the last call",
      ctx.tooltip(LIVE({ state: "waiting", rate: 0, since_s: 1 })).split("\n")[0],
      "waiting for the first token (1 call in flight)");
check("a session whose first call is still in flight has only the state area",
      [ctx.text({ live: { state: "waiting", inflight: 1, since_s: 0.5 } }),
       ctx.state(null, { live: { state: "waiting", inflight: 1, since_s: 0.5 } })],
      ["", "waiting 0.5s"]);
const PAR = {
  sessions: 3, total: 120.4, mean: 40.13, calls: 8, counts: [1, 2, 5],
  by_session: [
    { session: "me", calls: 1, rate: 42, self: true },
    { session: "other-a", calls: 2, rate: 40, self: false },
    { session: "other-b", calls: 5, rate: 38.4, self: false },
  ],
  estimated: true, window_s: 30,
};
const OLD_PAR = { sessions: 3, total: 120.4, mean: 40.13, estimated: true, window_s: 30 };
check("a live reading ignores the shim's other sessions",
      ctx.text(LIVE({ state: "streaming", rate: 42, inflight: 1, parallel: PAR })),
      "≈42.0 tok/s");
check("...and an older payload reads the same way",
      ctx.text(LIVE({ state: "streaming", rate: 42, inflight: 1, parallel: OLD_PAR })),
      "≈42.0 tok/s");
check("a session alone on its shim shows only its own rate",
      ctx.text(LIVE({ state: "streaming", rate: 42 })), "≈42.0 tok/s");
check("the tooltip stops after this session's own call",
      ctx.tooltip(LIVE({ state: "streaming", rate: 42, parallel: PAR }))
        .includes("shared proxy"), false);
check("the rail line carries no other-session figures",
      ctx.rail({ name: "shared", tps: LIVE({ state: "streaming", rate: 42, parallel: PAR }) })
        .kids.map((k) => k.textContent),
      ["⚡", "≈42.0 tok/s", "streaming", "45s ago"]);

const draw = (n) => [n.className, n.kids.length ? n.kids.map(draw) : n.textContent];
const SHARED_LIVE = { ...CACHED_LIVE, live: { ...CACHED_LIVE.live, parallel: PAR } };
ctx.setSessions([{ name: "shared", harness: "claude", tps: SHARED_LIVE }]);
ctx.setCurrent("shared");
ctx.render();
check("the overlay draws only this session's own areas, with no peer panel",
      draw(dom["term-tps-overlay"]),
      ["term-tps-overlay live",
       [["term-tps-rate",
         [["term-tps-big", "≈41.3 tok/s"],
          ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
          ["term-tps-small term-tps-metrics", "ttft 715ms · cache 97%"]]],
        ["term-tps-state", [["term-tps-state-text", "streaming"]]],
        ["term-tps-glance",
         [["term-tps-glance-rate", "≈41.3 tok/s"],
          ["term-tps-glance-state", "streaming"]]]]]);

ctx.setSessions([{ name: "rate", harness: "claude", tps: RATE }]);
ctx.setCurrent("rate");
ctx.render();
check("the overlay and its glance name the failed status",
      [glanceRateOf(), dom["term-tps-overlay"].className, overlayAreas()],
      ["HTTP 429", "term-tps-overlay err",
       [["term-tps-rate",
         [["term-tps-big", "HTTP 429"],
          ["term-tps-small term-tps-when", "45s ago"]]],
        ["term-tps-glance",
         [["term-tps-glance-rate", "HTTP 429"]]]]]);

const RATE_LIVE = { ...RATE, live: { window_s: 30, bin_s: 0.5, inflight: 1,
                                     state: "waiting", rate: 0, since_s: 1.2 } };
ctx.setSessions([{ name: "ratelive", harness: "claude", tps: RATE_LIVE }]);
ctx.setCurrent("ratelive");
ctx.render();
check("a retry in flight keeps the failure and the wait in their own areas",
      [dom["term-tps-overlay"].className, overlayAreas()],
      ["term-tps-overlay live err",
       [["term-tps-rate",
         [["term-tps-big", "HTTP 429"],
          ["term-tps-small term-tps-when", "45s ago"]]],
        ["term-tps-state", [["term-tps-state-text", "waiting 1.2s"]]],
        ["term-tps-glance",
         [["term-tps-glance-rate", "HTTP 429"],
          ["term-tps-glance-state", "waiting 1.2s"]]]]]);

/* ---- a wait measured against this session's own first token (claunch-xzaza) ---- */
const BASE = { ...FAST, ttft_ms: 800, ttft_ms_median: 800, ttft_ms_n: 5 };
const waitLive = (since) => ({ window_s: 30, bin_s: 0.5, inflight: 1,
                               state: "waiting", rate: 0, since_s: since });

check("a wait at the session's own first token says nothing extra",
      ctx.live(waitLive(0.8), BASE), "waiting 0.8s");
check("...nor just under the line where a wait stops being ordinary",
      ctx.live(waitLive(1.1), BASE), "waiting 1.1s");
check("a wait twice the session's usual first token carries the multiple",
      ctx.live(waitLive(1.6), BASE), "waiting 1.6s · 2.0× usual 800ms");
check("...and it climbs with the wait",
      ctx.live(waitLive(4), BASE), "waiting 4.0s · 5.0× usual 800ms");
check("a long stall drops the decimal: 37x is an alarm, not a measurement",
      ctx.live(waitLive(29.6), BASE), "waiting 30s · 37× usual 800ms");
check("...and below 10x the tenth of a point is kept",
      ctx.live(waitLive(0.9), { ...BASE, ttft_ms_median: 400 }),
      "waiting 0.9s · 2.3× usual 400ms");

check("a session with one timed call has no median to be measured against",
      ctx.live(waitLive(12), { ...BASE, ttft_ms_n: 1 }), "waiting 12s");
check("a session with no timed calls at all keeps the plain wait",
      ctx.live(waitLive(12), { ...BASE, ttft_ms_median: null, ttft_ms_n: 0 }),
      "waiting 12s");
check("a block that is not a tps summary at all draws the wait alone",
      ctx.live(waitLive(12), null), "waiting 12s");

/* The rail and the card chip have 260px: the multiple without the words. */
check("the compact form keeps the multiple and drops the baseline",
      ctx.state(null, { ...BASE, live: waitLive(3.2) }, true), "waiting 3.2s · 4.0×");
check("the full form names what the multiple is a multiple of",
      ctx.state(null, { ...BASE, live: waitLive(3.2) }), "waiting 3.2s · 4.0× usual 800ms");

/* The tooltip says where the baseline came from, so it can be checked. */
check("the tooltip names the baseline and its sample count",
      ctx.tooltip({ ...BASE, live: waitLive(3.2) })
        .split("\n").slice(0, 2).join("\n"),
      "waiting for the first token (1 call in flight)\n" +
      "this session's usual first token 800ms (median of 5 calls); this wait is 4.0x that");
check("...and says nothing about a baseline it does not have",
      ctx.tooltip({ ...BASE, ttft_ms_n: 1, live: waitLive(3.2) })
        .split("\n")[1].startsWith("this session's usual"), false);

check("a waiting file with no start instant draws no baseline line",
      ctx.tooltip({ ...BASE, live: { window_s: 30, bin_s: 0.5, inflight: 1,
                                     state: "waiting", rate: 0 } })
        .split("\n").slice(0, 2).join("\n"),
      "waiting for the first token (1 call in flight)\n" +
      "last call 45s ago on deepseek-flash (HTTP 200)");
check("...and the state beside it says the same, in words rather than NaN",
      ctx.state(null, { ...BASE, live: { window_s: 30, bin_s: 0.5, inflight: 1,
                                         state: "waiting", rate: 0 } }),
      "waiting");
check("neither one ever produces NaN in the tooltip",
      ctx.tooltip({ ...BASE, live: { window_s: 30, bin_s: 0.5, inflight: 1,
                                     state: "waiting", rate: 0 } })
        .includes("NaN"), false);

/* ---- local work shown with how long it has run (claunch-xzaza) ---- */
const busyAgo = (secs) => ({ status: "busy",
  last_activity_at: new Date(Date.now() - secs * 1000).toISOString() });

check("a turn that started moments ago says working, not seconds",
      ctx.working(busyAgo(3)), "working");
check("...and the first counted second reads as a span",
      ctx.working(busyAgo(11)), "working 11s");
check("a parked turn carries how long it has been parked",
      ctx.working(busyAgo(134)), "working 2m14s");
check("...and a long park reads in hours",
      ctx.working(busyAgo(3900)), "working 1h05m");
check("a record with no activity stamp says working and nothing more",
      ctx.working({ status: "busy" }), "working");
check("...and neither does a stamp that will not parse",
      ctx.working({ status: "busy", last_activity_at: "not a date" }), "working");
check("the span format keeps the seconds that tell a build from a stall",
      [ctx.span(8), ctx.span(59), ctx.span(60), ctx.span(134), ctx.span(3900)],
      ["8s", "59s", "1m00s", "2m14s", "1h05m"]);

ctx.setSessions([{ name: "busyspan", harness: "claude", tps: LIVE_IDLE,
                   ...busyAgo(134) }]);
ctx.setCurrent("busyspan");
ctx.render();
check("the overlay's state block says how long the local work has run",
      overlayAreas(),
      [["term-tps-rate",
        [["term-tps-big", "38.1 tok/s"],
         ["term-tps-small term-tps-when", "deepseek flash · 45s ago"],
         ["term-tps-small term-tps-metrics", "ttft 715ms · cache 97%"]]],
       ["term-tps-state", [["term-tps-state-text", "working 2m14s"]]],
       ["term-tps-glance",
        [["term-tps-glance-rate", "38.1 tok/s · ttft 715ms · cache 97%"],
         ["term-tps-glance-state", "working 2m14s"]]]]);

ctx.setSessions([{ name: "busywaitbase", harness: "claude", ...busyAgo(134),
                   tps: { ...BASE, live: waitLive(3.2) } }]);
ctx.setCurrent("busywaitbase");
ctx.render();
check("a call out is drawn as the wait in the state area, beside the rate",
      [overlayAreas()[0][1][0], overlayAreas()[1][1][0]],
      [["term-tps-big", "38.1 tok/s"],
       ["term-tps-state-text", "waiting 3.2s · 4.0× usual 800ms"]]);

/* A session parked on a prompt that waits for a keystroke (claunch-xzaza.1). */
const AWAITING = {
  active: true, kind: "awaiting_input", label: "waiting for input",
  resolved_by: "input", message: "Enter to confirm · Esc to cancel",
  action: "answer the prompt on the session's terminal",
};
check("an active input fault reads as the awaiting state",
      ctx.awaiting({ fault: AWAITING }),
      { text: "waiting for input",
        title: "waiting for a keystroke — waiting for input\n" +
               "Enter to confirm · Esc to cancel\n" +
               "what to do: answer the prompt on the session's terminal" });
check("a fault that ended is not drawn",
      ctx.awaiting({ fault: { ...AWAITING, active: false } }), null);
check("an account or provider fault is the rail's reading, not the overlay's",
      [ctx.awaiting({ fault: { ...AWAITING, resolved_by: "account" } }),
       ctx.awaiting({ fault: { ...AWAITING, resolved_by: "provider" } }),
       ctx.awaiting({ fault: { ...AWAITING, resolved_by: "policy" } })],
      [null, null, null]);
check("a session with no fault, or with none at all, draws nothing",
      [ctx.awaiting({}), ctx.awaiting(null), ctx.awaiting(undefined)],
      [null, null, null]);
check("a record with no label still says what the state is",
      ctx.awaiting({ fault: { active: true, resolved_by: "input" } }).text,
      "waiting for input");

ctx.setSessions([{ name: "awaiting", harness: "claude", status: "idle",
                   tps: LIVE_IDLE, fault: AWAITING }]);
ctx.setCurrent("awaiting");
ctx.render();
const stateTextOf = () => dom["term-tps-overlay"].kids
  .find((k) => k.className === "term-tps-state");
check("the overlay's state block names the prompt while the rate stays in its own block",
      [stateTextOf().kids[0].textContent, overlayAreas()[0][1][0][1],
       dom["term-tps-overlay"].title.split("\n")[0]],
      ["waiting for input", "38.1 tok/s", "waiting for a keystroke — waiting for input"]);

ctx.setSessions([{ name: "awaitingbusy", harness: "claude", status: "busy",
                   ...busyAgo(134), tps: LIVE_IDLE, fault: AWAITING }]);
ctx.setCurrent("awaitingbusy");
ctx.render();
check("...and it outranks the local-work reading, which would call it working",
      stateTextOf().kids[0].textContent, "waiting for input");

ctx.setSessions([{ name: "awaitingflat", harness: "claude", status: "idle",
                   tps: CACHED, fault: AWAITING }]);
ctx.setCurrent("awaitingflat");
ctx.render();
check("...on a flat reading too, where the rate would otherwise take the line",
      [stateTextOf().kids[0].textContent, overlayAreas()[0][1][0][1],
       dom["term-tps-overlay"].title.split("\n")[0]],
      ["waiting for input", "38.1 tok/s", "waiting for a keystroke — waiting for input"]);

ctx.setSessions([{ name: "awaiting", harness: "claude", status: "busy",
                   tps: CACHED_LIVE, fault: AWAITING }]);
ctx.setCurrent("awaiting");
ctx.render();
const answered = stateTextOf().kids[0].textContent;
ctx.setSessions([{ name: "awaiting", harness: "claude", status: "busy",
                   tps: CACHED_LIVE }]);
ctx.render();
check("answering the prompt takes the hover with it, on the live branch",
      [answered, dom["term-tps-overlay"].title, stateTextOf().kids[0].textContent],
      ["waiting for input", "", "streaming"]);

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("tps_check: ok");
