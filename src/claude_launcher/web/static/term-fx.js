/* The terminal's tool-call pulse line (claunch-01zv7).

   The session header's "fx" toggle turns on one extra line inside the
   measurement window strip (#term-window, page code `tw-fx-line`): a canvas
   that draws the attached session's tool calls as light. Each call the
   daemon reports in GET /api/sessions/<name>/tool-pulse launches a comet
   from the left edge, the recent call rate raises the streak speed, the
   background waves and the heat of the palette (calm blue -> amber ->
   orange -> white-hot), and consecutive calls build a chain. With no calls
   the line settles to a slow dim wave, so it is never a blank row.

   Everything about the drawing lives here so it runs under node without a
   browser: the pure readings (`rateOf`, `chainOf`, `heatOf`, `colorAt`,
   `statsText`) and `create`, which owns the particles and paints one frame at
   a time. The page owns the toggle, the polling and the canvas element
   itself; it calls `feed(times, now)` with the daemon's reading, `setRunning`
   with whether the line is on screen, and `destroy` when the session goes.

   Times are epoch seconds from the daemon, with the server's own `now` from
   the same answer, so a clock difference between the browser and the daemon
   never shifts the pulses: the controller anchors them to its own clock. */
globalThis.TermFx = (() => {
  "use strict";

  const WINDOW_S = 30;        // the rate is calls over this trailing window
  const CHAIN_GAP_S = 3.0;    // a call this soon after the previous extends the chain
  const CHAIN_IDLE_S = 6.0;   // silence this long ends the chain
  const SEED_FRESH_S = 1.5;   // calls this recent launch pulses on the first feed
  const DURATION_FLOOR_MS = 250;   // faster calls sit at the short/thin end
  const DURATION_CEIL_MS = 30000;  // this slow or slower sits at the long/thick end
  const MAX_PULSES = 48;
  const MAX_SPARKS = 240;
  const MAX_RINGS = 12;
  const BG = [12, 26, 43];    // #term-window's own background

  /* heat 0 -> 1: calm blue, amber, orange, white-hot. */
  const PALETTE = [
    [0.00, [88, 166, 255]],
    [0.45, [227, 179, 65]],
    [0.75, [251, 143, 68]],
    [1.00, [255, 255, 255]],
  ];

  function clamp(x, lo, hi) {
    return Math.max(lo, Math.min(hi, x));
  }

  function finiteTimes(times) {
    if (!Array.isArray(times)) return [];
    const out = [];
    for (const t of times) {
      const n = Number(t);
      if (Number.isFinite(n)) out.push(n);
    }
    out.sort((a, b) => a - b);
    return out;
  }

  /* The daemon's call objects ({at, ms}) when present, else legacy times as
     calls with an unknown duration (ms undefined). */
  function finiteCalls(times, calls) {
    if (Array.isArray(calls)) {
      const out = [];
      for (const c of calls) {
        if (!c || typeof c !== "object") continue;
        const at = Number(c.at);
        if (!Number.isFinite(at)) continue;
        let ms;
        if (c.ms === null) ms = null;
        else if (c.ms !== undefined) {
          const v = Number(c.ms);
          ms = Number.isFinite(v) && v >= 0 ? v : undefined;
        } else ms = undefined;
        out.push({ at, ms });
      }
      out.sort((a, b) => a.at - b.at);
      return out;
    }
    return finiteTimes(times).map((t) => ({ at: t, ms: undefined }));
  }

  /* Calls per second over `windowS` seconds up to `nowS`. */
  function rateOf(times, nowS, windowS = WINDOW_S) {
    const list = finiteTimes(times);
    if (!list.length) return 0;
    const floor = nowS - windowS;
    let n = 0;
    for (const t of list) if (t >= floor && t <= nowS) n++;
    return n / Math.max(1e-9, windowS);
  }

  /* Length of the trailing run of calls whose gaps stay within `gapS`, or 0
     when the last call is older than `idleS`. Two calls in the same entry
     share a timestamp and count as one step in the run. */
  function chainOf(times, nowS, gapS = CHAIN_GAP_S, idleS = CHAIN_IDLE_S) {
    const list = finiteTimes(times);
    if (!list.length) return 0;
    const unique = [];
    for (const t of list) {
      if (!unique.length || t - unique[unique.length - 1] > 1e-6) unique.push(t);
    }
    if (nowS - unique[unique.length - 1] > idleS) return 0;
    let chain = 1;
    for (let i = unique.length - 1; i > 0; i--) {
      if (unique[i] - unique[i - 1] <= gapS) chain++;
      else break;
    }
    return chain;
  }

  /* How hot the line should be, 0..1: the call rate carries it, and a long
     chain pushes it further. Four calls a second or ten in a row reach the
     top of the scale. */
  function heatOf(rate, chain) {
    const byRate = clamp(rate / 4, 0, 1);
    const byChain = clamp((Math.max(0, chain) - 1) / 9, 0, 1);
    return clamp(Math.max(byRate, byChain * 0.9 + byRate * 0.1), 0, 1);
  }

  /* {r, g, b} at `heat` on the palette. */
  function rgbAt(heat) {
    const h = clamp(Number(heat) || 0, 0, 1);
    for (let i = 1; i < PALETTE.length; i++) {
      const [at, hi] = PALETTE[i];
      if (h <= at) {
        const [loAt, lo] = PALETTE[i - 1];
        const f = at === loAt ? 0 : (h - loAt) / (at - loAt);
        return {
          r: Math.round(lo[0] + (hi[0] - lo[0]) * f),
          g: Math.round(lo[1] + (hi[1] - lo[1]) * f),
          b: Math.round(lo[2] + (hi[2] - lo[2]) * f),
        };
      }
    }
    const last = PALETTE[PALETTE.length - 1][1];
    return { r: last[0], g: last[1], b: last[2] };
  }

  function rgba(c, alpha) {
    return `rgba(${c.r}, ${c.g}, ${c.b}, ${clamp(alpha, 0, 1).toFixed(3)})`;
  }

  function colorAt(heat, alpha = 1) {
    return rgba(rgbAt(heat), alpha);
  }

  /* How long a call took, 0..1 on a log scale: a call under a quarter second
     is nearly 0 (short, thin, quick), thirty seconds or more is 1 (long, thick,
     slow). Calls without a duration keep the middle of the scale. */
  function durationFactor(ms) {
    const v = Number(ms);
    if (ms === null || ms === undefined || !Number.isFinite(v) || v < 0) return 0.35;
    if (v <= DURATION_FLOOR_MS) return 0;
    const f = Math.log(v / DURATION_FLOOR_MS)
      / Math.log(DURATION_CEIL_MS / DURATION_FLOOR_MS);
    return clamp(f, 0, 1);
  }

  /* Average run time, in milliseconds, of the finished calls inside the
     trailing window; null when none carries a duration. Calls still running
     (ms null) are left out so a long call in flight does not skew the mean. */
  function avgDuration(calls, nowS, windowS = WINDOW_S) {
    if (!Array.isArray(calls)) return null;
    const floor = nowS - windowS;
    let sum = 0, n = 0;
    for (const c of calls) {
      if (!c || typeof c !== "object") continue;
      const at = Number(c.at);
      if (!Number.isFinite(at) || at < floor || at > nowS) continue;
      if (c.ms === null || c.ms === undefined) continue;
      const ms = Number(c.ms);
      if (!Number.isFinite(ms) || ms < 0) continue;
      sum += ms;
      n++;
    }
    return n ? sum / n : null;
  }

  function formatDuration(ms) {
    const s = Math.max(0, Number(ms) || 0) / 1000;
    return s >= 10 ? `${s.toFixed(0)}s` : `${s.toFixed(1)}s`;
  }

  /* The one-line reading beside the canvas. */
  function statsText(rate, chain, available = true, avgMs = null) {
    if (available === false) return "—";
    const r = Math.max(0, Number(rate) || 0);
    const shown = r >= 10 ? r.toFixed(0) : r.toFixed(1);
    let text = `⚡ ${shown}/s`;
    if (chain >= 2) text += ` · chain ×${chain}`;
    if (avgMs !== null && avgMs !== undefined && Number.isFinite(Number(avgMs))) {
      text += ` · ⏱ avg ${formatDuration(avgMs)}`;
    }
    return text;
  }

  /* One controller over a canvas (and the optional reading element). `now`,
     `raf` and `caf` are injectable for the node checks. */
  function create(opts) {
    const o = opts || {};
    const canvas = o.canvas || null;
    const statsEl = o.stats || null;
    const nowMs = typeof o.now === "function" ? o.now : () => Date.now();
    const raf = typeof o.raf === "function"
      ? o.raf : (typeof requestAnimationFrame === "function"
        ? (fn) => requestAnimationFrame(fn) : (fn) => setTimeout(() => fn(nowMs()), 16));
    const caf = typeof o.caf === "function"
      ? o.caf : (typeof cancelAnimationFrame === "function"
        ? (id) => cancelAnimationFrame(id) : (id) => clearTimeout(id));
    const random = typeof o.random === "function" ? o.random : Math.random;

    let ctx = null;
    let ctxTried = false;
    let w = 0, h = 0, dpr = 1;
    let running = false;
    let rafId = 0;
    let lastFrame = 0;
    let clockOffsetMs = 0;        // local ms - server ms
    let lastSeenS = null;
    let rate = 0, chain = 0, heat = 0, targetHeat = 0;
    let flash = 0;
    let phase = 0;
    let available = true;
    let pulses = [];
    let sparks = [];
    let rings = [];
    let statsShown = "";
    let callsSeen = 0;
    let avgMs = null;
    let lastPulse = null;
    // Last observed run time of each call in the window, keyed by
    // "<at>#<ordinal>" (calls started in the same message share `at` but
    // always enter and leave the window together). A null that turns into a
    // number means the call finished since the last poll.
    let seenMs = new Map();

    function ensureCtx() {
      if (ctxTried) return ctx;
      ctxTried = true;
      try {
        ctx = canvas && typeof canvas.getContext === "function"
          ? canvas.getContext("2d") : null;
      } catch {
        ctx = null;
      }
      return ctx;
    }

    function resizeCanvas() {
      if (!canvas) return false;
      const cw = Number(canvas.clientWidth) || 0;
      const ch = Number(canvas.clientHeight) || 0;
      const ratio = clamp(Number(globalThis.devicePixelRatio) || 1, 1, 2);
      if (cw <= 0 || ch <= 0) {
        w = cw; h = ch;
        return false;
      }
      const pw = Math.max(1, Math.round(cw * ratio));
      const ph = Math.max(1, Math.round(ch * ratio));
      if (canvas.width !== pw) canvas.width = pw;
      if (canvas.height !== ph) canvas.height = ph;
      w = cw; h = ch; dpr = ratio;
      return true;
    }

    function emitSpark(x, y, hot, boost = 1) {
      if (sparks.length >= MAX_SPARKS) return;
      const spread = 40 + hot * 170;
      sparks.push({
        x, y,
        vx: -spread * (0.3 + random() * 1.1),
        vy: (random() - 0.5) * spread * boost,
        age: 0,
        life: 0.25 + random() * 0.5,
        size: 0.8 + random() * 1.4 + hot * 0.8,
        heat: clamp(hot + (random() - 0.5) * 0.25, 0, 1),
      });
    }

    function spawnPulse(strength, call, key) {
      const hasMs = !!(call && call.ms !== null && call.ms !== undefined
        && Number.isFinite(Number(call.ms)));
      const live = !!(call && call.ms === null);
      const ms = hasMs ? Math.max(0, Number(call.ms)) : null;
      // Colour and the waves belong to the call rate and chain (hot); the run
      // time is its own axis on the pulse's shape: fast calls are short, thin
      // and quick, slow calls are long, thick and linger. A call still running
      // has no known run time yet, so it sits at the middle of the scale and
      // breathes until the result arrives.
      const factor = live ? 0.45 : durationFactor(hasMs ? ms : undefined);
      const hot = clamp(heatOf(targetHeat, chain) * 0.7 + (strength || 0) * 0.3, 0, 1);
      const pace = live ? 0.8 : (hasMs ? 1.25 - factor * 0.65 : 1.0);
      const baseSpeed = 240 + hot * 880 + random() * 180;
      const speed = baseSpeed * pace;
      const baseY = h > 0 ? h : 18;
      const tailLen = (36 + factor * 270) * (live ? 1.15 : 1) + hot * 30;
      const size = 1.4 + factor * 4.8 + hot * 1.2 + (live ? 0.6 : 0);
      const p = {
        x: -14 - random() * 10,
        y: baseY * (0.28 + random() * 0.44),
        speed,
        baseSpeed,
        tailLen,
        size,
        heat: hot,
        age: 0,
        life: Math.max(0.6, ((w || 640) + 100) / speed),
        durationMs: ms,
        running: live,
        factor,
        key: key || null,
      };
      pulses.push(p);
      if (pulses.length > MAX_PULSES) pulses.splice(0, pulses.length - MAX_PULSES);
      const burst = 2 + Math.floor(factor * 6 + hot * 3 + (live ? 2 : 0));
      for (let i = 0; i < burst; i++) emitSpark(p.x, p.y, hot, 1);
      flash = Math.max(flash, 0.3 + hot * 0.5);
      callsSeen += 1;
      lastPulse = {
        tailLen: p.tailLen, size: p.size, speed: p.speed,
        durationMs: p.durationMs, running: p.running, factor: p.factor,
      };
      // A long chain sends a ripple across the strip as a visible milestone.
      if (chain >= 4 && chain % 3 === 0 && rings.length < MAX_RINGS) {
        rings.push({
          x: (w || 640) * (0.2 + random() * 0.6),
          y: baseY * 0.5,
          r: 4,
          speed: 150 + hot * 220,
          age: 0,
          life: 0.65,
          heat: hot,
        });
      }
      return p;
    }

    function updateStats() {
      const text = statsText(rate, chain, available, avgMs);
      if (statsEl && text !== statsShown) {
        statsEl.textContent = text;
        statsShown = text;
      }
    }

    /* A call first seen while running finished since the last poll: give its
       pulse the real run time. If the live pulse is still on screen it takes
       the finished shape in place; once it has left the strip the finished
       call launches its own pulse so a slow call always shows its length. */
    function finishPulse(ms) {
      const factor = durationFactor(ms);
      return {
        factor,
        pace: 1.25 - factor * 0.65,
        tailLen: 36 + factor * 270,
        size: 1.4 + factor * 4.8,
      };
    }

    function resolvePulse(p, ms) {
      const shape = finishPulse(ms);
      p.running = false;
      p.durationMs = ms;
      p.factor = shape.factor;
      p.speed = p.baseSpeed * shape.pace;
      p.tailLen = shape.tailLen + p.heat * 30;
      p.size = shape.size + p.heat * 1.2;
      p.life = Math.max(0.6, ((w || 640) + 100) / p.speed);
      flash = Math.max(flash, 0.3 + p.heat * 0.5);
      lastPulse = {
        tailLen: p.tailLen, size: p.size, speed: p.speed,
        durationMs: ms, running: false, factor: p.factor,
      };
    }

    /* Take one answer from the daemon: `times` are epoch seconds within the
       daemon's trailing window, `nowS` the daemon's own clock at the read.
       `calls`, when the daemon sends them, is the same list of calls with
       each call's run time ({at, ms}); without it the calls are read from
       `times` and carry no duration. */
    function feed(times, nowS, calls) {
      const records = finiteCalls(times, calls);
      const ord = new Map();
      const nextSeen = new Map();
      for (const r of records) {
        const n = ord.get(r.at) || 0;
        ord.set(r.at, n + 1);
        r.key = `${r.at}#${n}`;
        if (r.ms !== undefined) nextSeen.set(r.key, r.ms);
      }
      const previous = seenMs;
      seenMs = nextSeen;
      const list = records.map((r) => r.at);
      const serverNowS = Number.isFinite(Number(nowS)) ? Number(nowS) : nowMs() / 1000;
      clockOffsetMs = nowMs() - serverNowS * 1000;
      available = true;
      const wasSeeded = lastSeenS !== null;
      let rolled = false;
      let fresh = [];
      if (lastSeenS === null) {
        // The first read seeds the clock: do not replay the whole window as
        // a burst; calls in the last moment still light the line at once.
        fresh = records.filter((r) => serverNowS - r.at <= SEED_FRESH_S);
        if (records.length) lastSeenS = records[records.length - 1].at;
      } else if (records.length && records[records.length - 1].at < lastSeenS - 5) {
        // The reading rolled back (another session's transcript, a rewound
        // file): re-anchor instead of replaying.
        rolled = true;
        lastSeenS = records[records.length - 1].at;
      } else {
        fresh = records.filter((r) => r.at > lastSeenS);
        if (fresh.length) lastSeenS = fresh[fresh.length - 1].at;
      }
      rate = rateOf(list, serverNowS, WINDOW_S);
      chain = chainOf(list, serverNowS, CHAIN_GAP_S, CHAIN_IDLE_S);
      targetHeat = heatOf(rate, chain);
      avgMs = avgDuration(records, serverNowS, WINDOW_S);
      if (!list.length) {
        chain = 0;
        targetHeat = 0;
        if (lastSeenS !== null && serverNowS - lastSeenS > CHAIN_IDLE_S) {
          lastSeenS = null;
        }
      }
      // Calls that were still running on the previous poll and now carry a
      // run time finished between the two reads.
      const finished = [];
      if (wasSeeded && !rolled) {
        for (const r of records) {
          if (typeof r.ms === "number" && previous.get(r.key) === null) {
            finished.push(r);
          }
        }
      }
      for (const call of fresh) {
        const ageS = Math.max(0, serverNowS - call.at);
        const strength = Math.max(0.15, 1 - ageS * 0.5);
        spawnPulse(strength, call, call.key);
      }
      for (const call of finished) {
        const ms = Math.max(0, Number(call.ms));
        const live = pulses.find((p) => p.key === call.key && p.running);
        if (live) resolvePulse(live, ms);
        else spawnPulse(1, call, call.key);
      }
      if ((fresh.length || finished.length) && !running) {
        heat = Math.max(heat, targetHeat * 0.5);
      }
      updateStats();
      return fresh.length;
    }

    function markUnavailable() {
      available = false;
      timesEmpty();
      updateStats();
    }

    function timesEmpty() {
      rate = 0; chain = 0; targetHeat = 0; lastSeenS = null;
      seenMs = new Map();
    }

    function reset() {
      pulses = []; sparks = []; rings = [];
      timesEmpty();
      heat = 0; flash = 0; phase = 0; callsSeen = 0;
      avgMs = null; lastPulse = null;
      available = true;
      updateStats();
    }

    function frame(ts) {
      if (!running) return;
      rafId = raf(frame);
      const t = Number.isFinite(ts) ? ts : nowMs();
      const dt = lastFrame ? clamp((t - lastFrame) / 1000, 0.001, 0.05) : 0.016;
      lastFrame = t;
      heat += (targetHeat - heat) * Math.min(1, dt * 4.2);
      if (heat < 0.002 && targetHeat === 0) heat = 0;
      flash = Math.max(0, flash - dt * 2.4);
      phase += dt * (1.1 + heat * 10);
      for (const p of pulses) {
        p.age += dt;
        p.x += p.speed * dt * (0.85 + heat * 0.55);
        if (p.x > 0 && p.x < w && random() < 0.5) emitSpark(p.x, p.y, p.heat, 0.5);
      }
      pulses = pulses.filter((p) => p.x < w + 80 && p.age < p.life + 0.6);
      for (const s of sparks) {
        s.age += dt;
        s.x += s.vx * dt;
        s.y += s.vy * dt;
        s.vy += 150 * dt;
      }
      sparks = sparks.filter((s) => s.age < s.life);
      for (const r of rings) {
        r.age += dt;
        r.r += r.speed * dt;
      }
      rings = rings.filter((r) => r.age < r.life);
      paint(dt);
    }

    function paint(dt) {
      if (!ensureCtx()) return;
      if (!resizeCanvas() || !w || !h) return;
      const c = rgbAt(heat);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.globalCompositeOperation = "source-over";
      // Translucent fill: each frame fades the last one a little, so tails
      // and spark trails stay on the canvas without storing their history.
      ctx.fillStyle = `rgba(${BG[0]}, ${BG[1]}, ${BG[2]}, 0.36)`;
      ctx.fillRect(0, 0, w, h);

      ctx.globalCompositeOperation = "lighter";

      // The calm background: two slow waves whose amplitude and speed follow
      // the heat, so an idle strip still breathes.
      for (let layer = 0; layer < 2; layer++) {
        const amp = 1.1 + heat * (layer ? 4.6 : 2.4);
        const y0 = h * (layer ? 0.62 : 0.48);
        const k = (layer ? 0.020 : 0.013) + heat * 0.008;
        const speedMul = layer ? 1.35 : 1;
        ctx.beginPath();
        for (let x = 0; x <= w; x += 6) {
          const y = y0
            + Math.sin(x * k - phase * speedMul) * amp
            + Math.sin(x * k * 2.3 + phase * 0.7) * amp * 0.35;
          if (x === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.strokeStyle = rgba(c, layer ? 0.10 + heat * 0.26 : 0.16 + heat * 0.34);
        ctx.lineWidth = layer ? 1 : 1.4;
        ctx.stroke();
      }

      // A soft wash when a call lands.
      if (flash > 0.01) {
        const g = ctx.createLinearGradient(0, 0, w, 0);
        g.addColorStop(0, rgba(c, 0));
        g.addColorStop(0.5, rgba(c, 0.08 + flash * 0.22));
        g.addColorStop(1, rgba(c, 0));
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, w, h);
      }

      for (const r of rings) {
        const a = (1 - r.age / r.life) * 0.55;
        ctx.strokeStyle = rgba(rgbAt(r.heat), a);
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.ellipse(r.x, r.y, r.r, r.r * 0.55, 0, 0, Math.PI * 2);
        ctx.stroke();
      }

      for (const p of pulses) {
        const col = rgbAt(clamp(p.heat + (p.age / p.life) * 0.15, 0, 1));
        // A call still running breathes in place so it reads differently
        // from a finished one on the strip.
        const breathe = p.running ? 0.75 + 0.35 * Math.sin(p.age * 12) : 1;
        const tail = p.tailLen * (0.7 + 0.5 * (p.age / p.life)) * breathe;
        const grad = ctx.createLinearGradient(p.x - tail, p.y, p.x, p.y);
        grad.addColorStop(0, rgba(col, 0));
        grad.addColorStop(0.7, rgba(col, 0.55));
        grad.addColorStop(1, "rgba(255, 255, 255, 0.95)");
        ctx.strokeStyle = grad;
        ctx.lineCap = "round";
        ctx.lineWidth = p.size * 0.75 * breathe;
        ctx.beginPath();
        ctx.moveTo(p.x - tail, p.y);
        ctx.lineTo(p.x, p.y);
        ctx.stroke();
        const rad = p.size * (2.2 + heat * 1.7) * (p.running ? 1.25 : 1);
        const rg = ctx.createRadialGradient(p.x, p.y, 0, p.x, p.y, rad);
        rg.addColorStop(0, "rgba(255, 255, 255, 0.96)");
        rg.addColorStop(0.35, rgba(col, 0.85));
        rg.addColorStop(1, rgba(col, 0));
        ctx.fillStyle = rg;
        ctx.beginPath();
        ctx.arc(p.x, p.y, rad, 0, Math.PI * 2);
        ctx.fill();
      }

      for (const s of sparks) {
        const a = 1 - s.age / s.life;
        ctx.strokeStyle = rgba(rgbAt(s.heat), a * 0.9);
        ctx.lineWidth = s.size;
        ctx.beginPath();
        ctx.moveTo(s.x, s.y);
        ctx.lineTo(s.x - s.vx * 0.02, s.y - s.vy * 0.02);
        ctx.stroke();
      }
    }

    function setRunning(on) {
      const want = !!on && !!canvas;
      if (want === running) return;
      running = want;
      if (running) {
        lastFrame = 0;
        rafId = raf(frame);
      } else if (rafId) {
        caf(rafId);
        rafId = 0;
      }
    }

    function destroy() {
      setRunning(false);
      pulses = []; sparks = []; rings = [];
      ctx = null; ctxTried = false;
    }

    function state() {
      return {
        running, available, rate, chain, heat, targetHeat,
        pulses: pulses.length, sparks: sparks.length, rings: rings.length,
        callsSeen, lastSeenS, width: w, height: h,
        stats: statsShown, avgMs, lastPulse,
      };
    }

    return {
      feed, markUnavailable, reset, setRunning, destroy, state,
      /* One frame by hand, for a caller or a check that drives the clock. */
      step(dt) {
        const t = lastFrame + (Number(dt) || 0.016) * 1000;
        frame(t);
        return state();
      },
    };
  }

  return {
    create, rateOf, chainOf, heatOf, colorAt, rgbAt, statsText,
    durationFactor, avgDuration,
    WINDOW_S, CHAIN_GAP_S, CHAIN_IDLE_S,
  };
})();
