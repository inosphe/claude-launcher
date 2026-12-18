/* The tool-call pulse line (claunch-01zv7), driven against term-fx.js.

   What has to hold:
   - the readings: calls per second over the trailing window, the chain of
     back-to-back calls, the heat and palette, and the one-line stats text;
   - a feed with the daemon's times spawns a pulse once per new call, never
     replays the window on the first feed as a burst, and ignores a read that
     rolled back;
   - the frame loop paints onto the canvas, advances the pulses, and stops
     when setRunning(false) is called;
   - no transcript (available false) reads "—" and does not pretend to be 0;
   - the page wires the toggle, the poll and the strip line. */
"use strict";
const fs = require("fs");
const path = require("path");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(STATIC, "term-fx.js"), "utf8");
const app = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");

new Function(src)();
const TermFx = globalThis.TermFx;

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

/* ---- the pure readings -------------------------------------------------- */
check("rateOf is calls per second over the window",
      Math.abs(TermFx.rateOf([970, 990, 995, 999, 999.9], 1000, 30) - 5 / 30) < 1e-9,
      TermFx.rateOf([970, 990, 995, 999, 999.9], 1000, 30));
check("rateOf drops calls before the window and after now",
      TermFx.rateOf([900, 969.9, 990, 1001], 1000, 30) === 1 / 30);
check("rateOf of nothing is 0", TermFx.rateOf([], 1000) === 0
      && TermFx.rateOf(null, 1000) === 0);

check("chainOf counts the trailing run of close calls",
      TermFx.chainOf([990, 991, 992, 994], 995, 3, 6) === 4,
      TermFx.chainOf([990, 991, 992, 994], 995, 3, 6));
check("chainOf stops at a gap wider than the chain gap",
      TermFx.chainOf([980, 991, 992, 994], 995, 3, 6) === 3);
check("chainOf ends when the last call went idle",
      TermFx.chainOf([985, 986, 987], 995, 3, 6) === 0);
check("chainOf with no calls is 0", TermFx.chainOf([], 1000) === 0);

check("heatOf grows with rate and chain and stays in 0..1",
      TermFx.heatOf(0, 0) === 0
      && TermFx.heatOf(1, 1) > 0 && TermFx.heatOf(1, 1) < 1
      && TermFx.heatOf(4, 1) === 1
      && TermFx.heatOf(0.1, 10) >= 0.9
      && TermFx.heatOf(99, 99) === 1);

const blue = TermFx.colorAt(0);
const hot = TermFx.colorAt(1);
check("colour runs from calm blue to white-hot",
      blue === "rgba(88, 166, 255, 1.000)" && hot === "rgba(255, 255, 255, 1.000)",
      [blue, hot]);
check("colour alpha is carried", TermFx.colorAt(0, 0.5) === "rgba(88, 166, 255, 0.500)");

check("statsText shows the rate, and the chain once it is 2 or more",
      TermFx.statsText(2.5, 4) === "⚡ 2.5/s · chain ×4"
      && TermFx.statsText(2.5, 1) === "⚡ 2.5/s"
      && TermFx.statsText(12.3, 0) === "⚡ 12/s",
      [TermFx.statsText(2.5, 4), TermFx.statsText(2.5, 1), TermFx.statsText(12.3, 0)]);
check("statsText is a dash with no transcript, not a zero rate",
      TermFx.statsText(0, 0, false) === "—");

/* ---- run time (claunch-01zv7.1) ----------------------------------------- */
check("durationFactor maps run time to 0..1 on a log scale",
      TermFx.durationFactor(250) === 0
      && TermFx.durationFactor(30000) === 1
      && TermFx.durationFactor(60000) === 1
      && TermFx.durationFactor(50) === 0
      && TermFx.durationFactor(1000) > 0.25 && TermFx.durationFactor(1000) < 0.5
      && TermFx.durationFactor(10000) > TermFx.durationFactor(1000),
      [TermFx.durationFactor(50), TermFx.durationFactor(1000), TermFx.durationFactor(10000)]);
check("durationFactor keeps the middle of the scale when the run time is unknown",
      TermFx.durationFactor(null) === 0.35
      && TermFx.durationFactor(undefined) === 0.35
      && TermFx.durationFactor(NaN) === 0.35
      && TermFx.durationFactor(-5) === 0.35);

check("avgDuration averages finished calls in the window only",
      TermFx.avgDuration([
        { at: 990, ms: 100 }, { at: 995, ms: 300 },
        { at: 999, ms: null }, { at: 960, ms: 5000 }, { at: 1001, ms: 900 },
      ], 1000, 30) === 200);
check("avgDuration is null when no call carries a run time",
      TermFx.avgDuration([], 1000) === null
      && TermFx.avgDuration([{ at: 999, ms: null }], 1000) === null
      && TermFx.avgDuration(null, 1000) === null);

check("statsText carries the average run time when known",
      TermFx.statsText(2.5, 1, true, 1200) === "⚡ 2.5/s · ⏱ avg 1.2s"
      && TermFx.statsText(2.5, 4, true, 12000) === "⚡ 2.5/s · chain ×4 · ⏱ avg 12s"
      && TermFx.statsText(2.5, 1, true, null) === "⚡ 2.5/s",
      [TermFx.statsText(2.5, 1, true, 1200), TermFx.statsText(2.5, 4, true, 12000)]);

/* ---- the controller ----------------------------------------------------- */
function fakeCtx() {
  const calls = [];
  const grad = { addColorStop() {} };
  return new Proxy({ calls }, {
    get(t, k) {
      if (k in t) return t[k];
      if (k === "createLinearGradient" || k === "createRadialGradient") {
        return (...args) => { calls.push([String(k), ...args]); return grad; };
      }
      return (...args) => { calls.push([String(k), ...args]); };
    },
    set(t, k, v) { t[k] = v; return true; },
  });
}

function build() {
  const canvas = {
    clientWidth: 400, clientHeight: 20, width: 0, height: 0,
    getContext: () => ctx,
  };
  const ctx = fakeCtx();
  const stats = { textContent: "" };
  let clock = 1000 * 1000;          // local ms
  let pending = null;
  let seed = 42;
  const random = () => {
    seed = (seed * 1103515245 + 12345) & 0x7fffffff;
    return seed / 0x7fffffff;
  };
  const ctl = TermFx.create({
    canvas, stats, now: () => clock,
    raf: (fn) => { pending = fn; return 1; },
    caf: () => { pending = null; },
    random,
  });
  return { canvas, ctx, stats, ctl, tick: () => { const fn = pending; pending = null; if (fn) fn(clock); }, setClock: (ms) => { clock = ms; } };
}

{
  const w = build();
  const { ctl, stats, canvas, ctx } = w;

  // First feed: calls inside the seed window light pulses; older ones do not.
  const fresh1 = ctl.feed([996, 999], 1000);
  check("the first feed seeds the clock and launches only the freshest calls",
        fresh1 === 1 && ctl.state().pulses === 1, ctl.state());
  check("the first feed sets the rate and the stats text",
        Math.abs(ctl.state().rate - 2 / 30) < 1e-9
        && stats.textContent.startsWith("⚡ 0.1/s"), [ctl.state(), stats.textContent]);

  // The same answer polled again spawns nothing.
  check("a repeated answer launches no new pulse", ctl.feed([996, 999], 1000) === 0);

  // A new call lands: one pulse, and the chain and heat rise with it.
  const fresh2 = ctl.feed([996, 999, 1000.5], 1001);
  check("a new call launches exactly one pulse",
        fresh2 === 1 && ctl.state().pulses === 2 && ctl.state().chain === 3,
        ctl.state());
  check("the chain shows in the reading", stats.textContent.includes("chain ×3"),
        stats.textContent);
  check("heat follows the chain", ctl.state().targetHeat > 0.15, ctl.state().targetHeat);

  // Run the loop: one frame paints and advances the pulses.
  ctl.setRunning(true);
  check("setRunning(true) schedules a frame", ctl.state().running === true);
  w.setClock(1000 * 1000 + 16);
  const before = ctl.state().pulses;
  w.tick();
  check("a frame sizes the canvas to the element and its pixel ratio",
        canvas.width === 400 && canvas.height === 20, [canvas.width, canvas.height]);
  check("a frame paints (fills, waves, a pulse gradient)",
        ctx.calls.some(([k]) => k === "fillRect")
        && ctx.calls.some(([k]) => k === "stroke")
        && ctx.calls.some(([k]) => k === "createLinearGradient")
        && ctl.state().pulses === before, ctx.calls.length);
  w.setClock(1000 * 1000 + 200);
  w.tick();
  check("frames keep running after a frame", ctl.state().running === true);
  ctl.setRunning(false);
  check("setRunning(false) stops the loop", ctl.state().running === false);

  // A rolled-back reading re-anchors instead of replaying as a burst.
  const pulsesBefore = ctl.state().pulses;
  const rolled = ctl.feed([995], 1002);
  check("a rolled-back reading launches no pulse", rolled === 0
        && ctl.state().pulses === pulsesBefore, ctl.state());

  // No transcript: the reading says so and the numbers go still.
  ctl.markUnavailable();
  check("markUnavailable shows a dash and zeroes the readings",
        ctl.state().available === false && stats.textContent === "—"
        && ctl.state().rate === 0 && ctl.state().chain === 0, ctl.state());

  ctl.reset();
  check("reset clears the particles", ctl.state().pulses === 0
        && ctl.state().sparks === 0 && ctl.state().available === true);
}

/* A burst of calls: many pulses, chain milestone rings, and the cap. */
{
  const w = build();
  const times = [];
  for (let i = 0; i < 12; i++) times.push(1989 + i);   // 12 calls, 1s apart
  w.ctl.feed(times, 2000.5);
  let st = w.ctl.state();
  check("a fast run sets the heat from the rate and the chain",
        st.rate > 0.3 && st.chain >= 10 && st.targetHeat >= 0.9, st);
  // Sixty more calls land together: every one a fresh pulse, the pile capped.
  for (let i = 0; i < 60; i++) times.push(2000.6 + i * 0.001);
  w.ctl.feed(times, 2000.7);
  st = w.ctl.state();
  check("a burst launches its pulses up to the cap",
        st.pulses === 48 && st.rings >= 1, st);
}

/* Run time shapes the pulse: a fast call is short, thin and quick; a slow
   one is long, thick and slower; a call still running is marked as such and
   left out of the average. */
{
  const fast = build();
  fast.ctl.feed([999], 1000, [{ at: 999, ms: 120 }]);
  const fp = fast.ctl.state().lastPulse;
  const slow = build();
  slow.ctl.feed([999], 1000, [{ at: 999, ms: 15000 }]);
  const sp = slow.ctl.state().lastPulse;
  check("a slower call draws a longer, thicker, slower pulse",
        fp && sp && sp.tailLen > fp.tailLen * 1.5 && sp.size > fp.size
        && sp.speed < fp.speed && sp.durationMs === 15000 && fp.durationMs === 120,
        [fp, sp]);
  check("the pulse flags remember whether it is a run-time pulse",
        fp && sp && fp.running === false && sp.running === false
        && sp.factor > fp.factor, [fp, sp]);

  const live = build();
  live.ctl.feed([999, 999.5], 1000, [{ at: 999, ms: 400 }, { at: 999.5, ms: null }]);
  const lp = live.ctl.state().lastPulse;
  check("a call still running is flagged and kept out of the average",
        lp && lp.running === true && lp.durationMs === null
        && live.ctl.state().avgMs === 400 && live.stats.textContent.includes("⏱ avg 0.4s"),
        [lp, live.ctl.state().avgMs, live.stats.textContent]);
  live.ctl.reset();
  check("reset clears the average and the last pulse",
        live.ctl.state().avgMs === null && live.ctl.state().lastPulse === null);

  const legacy = build();
  legacy.ctl.feed([999], 1000);
  const lg = legacy.ctl.state();
  check("a reading without calls keeps the undated pulse and no average",
        lg.lastPulse && lg.lastPulse.durationMs === null && lg.lastPulse.running === false
        && lg.lastPulse.factor === 0.35 && lg.avgMs === null
        && !legacy.stats.textContent.includes("⏱"), [lg.lastPulse, legacy.stats.textContent]);

  // The calls list alone is enough; times are not required.
  const callsOnly = build();
  const n = callsOnly.ctl.feed(null, 1000, [{ at: 999, ms: 800 }]);
  check("feed reads calls when times are absent",
        n === 1 && callsOnly.ctl.state().avgMs === 800 && callsOnly.ctl.state().pulses === 1,
        callsOnly.ctl.state());

  // A call seen running on one poll and finished on the next takes its real
  // run time when the result arrives (the 400ms poll can miss the middle).
  const resolved = build();
  resolved.ctl.feed([999], 1000, [{ at: 999, ms: null }]);
  const liveShape = resolved.ctl.state().lastPulse;
  check("a call first seen running starts at the middle of the scale",
        liveShape && liveShape.running === true && liveShape.factor === 0.45,
        liveShape);
  resolved.ctl.feed([999], 1001, [{ at: 999, ms: 1500 }]);
  const doneShape = resolved.ctl.state().lastPulse;
  check("a call that finishes between polls takes its real run time",
        resolved.ctl.state().pulses === 1 && doneShape.running === false
        && doneShape.durationMs === 1500
        && doneShape.factor === TermFx.durationFactor(1500)
        && resolved.ctl.state().avgMs === 1500,
        [doneShape, resolved.ctl.state()]);
  resolved.ctl.feed([999], 1002, [{ at: 999, ms: 1500 }]);
  check("a finished call is not resolved twice",
        resolved.ctl.state().pulses === 1 && resolved.ctl.state().callsSeen === 1);

  // When the live pulse already left the strip, finishing launches its own.
  const late = build();
  late.ctl.feed([999], 1000, [{ at: 999, ms: null }]);
  late.ctl.setRunning(true);
  for (let i = 0; i < 160; i++) {
    late.setClock(1000 * 1000 + 20 * (i + 1));
    late.tick();
  }
  check("the live pulse leaves the strip while the call is still running",
        late.ctl.state().pulses === 0, late.ctl.state());
  late.ctl.feed([999], 1030, [{ at: 999, ms: 20000 }]);
  const lateShape = late.ctl.state().lastPulse;
  check("a slow call finishing after its live pulse left shows its duration",
        late.ctl.state().pulses === 1 && lateShape.running === false
        && lateShape.durationMs === 20000
        && lateShape.factor === TermFx.durationFactor(20000)
        && lateShape.tailLen > 36 + TermFx.durationFactor(20000) * 270,
        [lateShape, late.ctl.state()]);
  late.ctl.setRunning(false);
}

/* ---- the page wiring ---------------------------------------------------- */
const tpl = html.slice(html.indexOf('<template id="term-header-template">'),
  html.indexOf("</template>", html.indexOf('<template id="term-header-template">')));
check("the header template carries the fx toggle, pressed state in the markup",
      /<button id="term-fx"[^>]*aria-pressed="false"/.test(tpl));
check("index.html loads term-fx.js before app.js",
      html.indexOf('src="static/term-fx.js"') > 0
      && html.indexOf('src="static/term-fx.js"') < html.indexOf('src="static/app.js"'));
check("HEADER_VERBS maps term-fx to the toggle", /"term-fx":\s*\(\)\s*=>\s*toggleTermFx\(\)/.test(app));
check("the session screen binds the fx button through runHeaderVerb",
      /\$\("term-fx"\)\??\.addEventListener\("click", \(\)\s*=>\s*runHeaderVerb\("term-fx", currentName/.test(app));
check("the toggle remembers its state in localStorage", /localStorage\.setItem\(TERM_FX_KEY/.test(app)
      && /localStorage\.getItem\(TERM_FX_KEY\)/.test(app));
check("the page polls the tool-pulse route", app.includes("/tool-pulse?window=")
      && /const TERM_FX_POLL_MS = 400;/.test(app));
check("renderTermWindow keeps #term-window up on the fx line alone",
      /const show = \(rows\.length > 0 \|\| !!kwRow \|\| fxOn\)/.test(app));
check("renderTermWindow places the persistent fx line",
      /if \(fxOn && typeof termFxLine === "function"\) box\.appendChild\(termFxLine\(\)\);/.test(app));
check("turning fx off or leaving the strip pauses the loop and the poll",
      /function termFxPause\(\)[\s\S]*?clearInterval\(termFxPollTimer\)[\s\S]*?setRunning\(false\)/.test(app));
check("the page hands the daemon's call durations to the controller",
      /ctl\.feed\([\s\S]{0,220}?doc && Array\.isArray\(doc\.calls\) \? doc\.calls : null/.test(app));
check("the term-fx.js module loads without a browser", typeof TermFx.create === "function"
      && typeof TermFx.rateOf === "function" && typeof TermFx.statsText === "function"
      && typeof TermFx.durationFactor === "function"
      && typeof TermFx.avgDuration === "function");

if (failures) {
  console.log(`${failures} term-fx check(s) failed`);
  process.exit(1);
}
console.log("all term-fx checks passed");
