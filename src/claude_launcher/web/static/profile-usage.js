/* Subscription quota page. The daemon's profile_usage adapter owns the
   fifteen-minute refresh period and its clock reads every key on its own
   timer; this module owns the page and its rendering. A quota belongs to the
   profile's account at its provider, so the page shows one row per
   (profile, provider) pair from /api/usage/targets, whatever harnesses run
   on that profile. A profile that holds a key pool also lists every key of
   the pool and what each of them reports (/api/usage/keys, claunch-feb3f).
   Each card counts down to its key's next read and opens a history chart of
   the samples those reads left (claunch-f5w4x.3). */
(() => {
  const state = {
    open: false, loaded: false, targets: [], active: new Map(),
    values: new Map(), busy: new Set(), error: "",
    // row.key -> {data, error} of the profile's key pool (/api/usage/keys),
    // read only for a row the daemon marks `pooled` (claunch-feb3f).
    keyPools: new Map(),
    // Seconds between two reads of a key (the daemon's PERIOD_SECONDS).
    period: 900,
    // key -> epoch seconds of the key's next periodic read.
    nextAt: new Map(),
    // key -> the countdown element of its card, rewritten every second.
    countdowns: new Map(),
    // Key -> selected history range and its loaded samples.
    histories: new Map(),
    // What the whole history directory weighs ({bytes, files, dir}).
    disk: null, ticker: null, profileSeries: null, seriesError: "", seriesTimer: null,
  };
  const SVG = "http://www.w3.org/2000/svg";
  const node = (tag, cls, text) => {
    const value = document.createElement(tag);
    if (cls) value.className = cls;
    if (text !== undefined) value.textContent = String(text);
    return value;
  };
  // At most this many account reads at once: a codex read starts a
  // subprocess, and "Refresh all" would otherwise start one per profile.
  const MAX_PARALLEL = 3;
  // The source names `claunch usage` prints (cli._print_usage).
  const SOURCES = {
    "ratelimit-headers": "via rate-limit headers",
    "codex-app-server": "via Codex app-server",
    "kimi-managed-usage": "via Kimi Code usage API",
    "kimi-web-server": "via Kimi Code local server",
    "fireworks-billing": "via Fireworks billing API",
    "opencode-go": "via OpenCode Go usage API",
    "commandcode": "via Command Code billing API",
    "opengateway-local": "via this machine's request records",
  };
  // Statuses `claunch usage` leaves out: the ones that say nothing is wrong.
  const QUIET_STATUSES = new Set(["allowed", "ok"]);
  // The windows the history chart draws, by the name a reading gives them,
  // with the label and line colour of each. A source whose windows have
  // other names gets a row here; until then its chart says it has none.
  const CHART_WINDOWS = [
    ["five_hour", "5h", "#dc2626"],
    ["seven_day", "7d", "#7c3aed"],
    // Calendar-week and plan-month windows (Kimi, OpenCode Go).
    ["weekly", "week", "#0f766e"],
    ["monthly", "month", "#9a3412"],
  ];
  // A source that reports dollars and no percentage window (Fireworks,
  // claunch-f5w4x.5) is charted in dollars: per window the field drawn.
  const DOLLAR_WINDOWS = [
    ["credit", "credit left", "#334155", "remaining_dollars"],
    ["monthly_spend", "month spend", "#a16207", "used_dollars"],
  ];
  // How a card names a window whose reading name is not self-explanatory.
  const WINDOW_LABELS = { monthly_spend: "this month", credit: "credit" };
  // The ranges a history chart offers, in seconds (null: every sample).
  const RANGES = [["1d", 86400], ["7d", 7 * 86400], ["30d", 30 * 86400], ["All", null]];

  /* The cache facts of one read. The body carries them; the headers are a
     fallback, and a read that went through /api/batch has none
     (claunch-f5w4x.1). */
  function readFacts(response, data) {
    const header = (name) => (response.headers ? response.headers.get(name) : null);
    const cached = typeof data.cached === "boolean"
      ? data.cached : header("X-Usage-Cached") === "true";
    const updatedAt = Number(data.updated_at ?? header("X-Usage-Updated-At")) || Date.now() / 1000;
    return { cached, updatedAt };
  }

  async function readUsage(row, manual) {
    if (state.busy.has(row.key)) return;
    state.busy.add(row.key);
    render();
    try {
      const suffix = manual ? "&refresh=manual" : "&refresh=auto";
      // A multi-key profile asks once, for the pool: that answer carries the
      // profile's own reading (`usage`) for the key its token file holds, so
      // asking /api/usage beside it would read the same account twice
      // (claunch-feb3f). The daemon says in the targets row which profiles
      // hold a pool.
      if (row.pooled) await readKeyPool(row, suffix);
      else await readAccount(row, suffix);
    } finally {
      state.busy.delete(row.key);
      if (state.open) render();
    }
  }

  async function readAccount(row, suffix) {
    try {
      // Out of the batch: a codex read starts a subprocess, and a batch
      // answers when its slowest path does.
      const response = await globalThis.api(
        `/api/usage?profile=${encodeURIComponent(row.profile)}${suffix}`, { noBatch: true });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      const facts = readFacts(response, data);
      state.values.set(row.key, { data, ...facts, error: "" });
      state.nextAt.set(row.key, Number(data.next_at) || facts.updatedAt + state.period);
      if (!facts.cached && state.open && state.histories.has(row.key)) readHistory(row);
    } catch (error) {
      state.values.set(row.key, { data: null, error: error.message || String(error) });
      // A failed read keeps its error for one period, as the daemon does.
      state.nextAt.set(row.key, Date.now() / 1000 + state.period);
    }
  }

  /* Every key of the profile's pool (/api/usage/keys): each key's label, mask
     and the windows that key itself reports, plus — in the same answer — the
     profile's own reading (`usage`) and why it is missing (`usage_error`).
     A pool read that fails is a line on the card, never a blank card. */
  async function readKeyPool(row, suffix) {
    try {
      const response = await globalThis.api(
        `/api/usage/keys?profile=${encodeURIComponent(row.profile)}${suffix}`, { noBatch: true });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      state.keyPools.set(row.key, { data, error: "" });
      const account = data.usage || null;
      if (account) {
        const updatedAt = Number(account.updated_at) || Date.now() / 1000;
        state.values.set(row.key,
          { data: account, cached: !!account.cached, updatedAt, error: "" });
        state.nextAt.set(row.key, Number(account.next_at) || updatedAt + state.period);
        if (!account.cached && state.open && state.histories.has(row.key)) readHistory(row);
      } else {
        state.values.set(row.key,
          { data: null, error: data.usage_error || "The profile's usage could not be read." });
        state.nextAt.set(row.key, Date.now() / 1000 + state.period);
      }
    } catch (error) {
      const message = error.message || String(error);
      state.keyPools.set(row.key, { data: null, error: message });
      // The one request carried both answers, so the account reading fails
      // with it.
      state.values.set(row.key, { data: null, error: message });
      state.nextAt.set(row.key, Date.now() / 1000 + state.period);
    }
  }

  async function readAll(rows, manual) {
    const queue = rows.slice();
    const worker = async () => {
      while (queue.length) await readUsage(queue.shift(), manual);
    };
    await Promise.all(Array.from({ length: Math.min(MAX_PARALLEL, queue.length) }, worker));
  }

  async function readHistory(row, range) {
    const held = state.histories.get(row.key) || { range: "7d", data: null, error: "" };
    const next = { ...held, range: range || held.range, loading: true };
    state.histories.set(row.key, next);
    if (state.open) render();
    const seconds = (RANGES.find(([name]) => name === next.range) || [])[1];
    const since = seconds ? `&since=${Math.floor(Date.now() / 1000 - seconds)}` : "";
    try {
      const response = await globalThis.api(
        `/api/usage/history?key=${encodeURIComponent(row.key)}${since}`);
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (state.histories.get(row.key) !== next) return;
      state.histories.set(row.key, { range: next.range, data, error: "", loading: false });
    } catch (error) {
      if (state.histories.get(row.key) !== next) return;
      state.histories.set(row.key, {
        range: next.range, data: null, error: error.message || String(error), loading: false });
    }
    if (state.open) render();
  }


  /* "next read in 14:03": minutes and seconds to the key's next periodic
     read; "due" once it has passed (the daemon's clock looks every 30s). */
  function countdownText(nextAt, now) {
    if (!Number.isFinite(nextAt)) return "next read: due";
    const left = Math.round(nextAt - now / 1000);
    if (left <= 0) return "next read: due";
    const m = Math.floor(left / 60);
    return `next read in ${m}:${String(left % 60).padStart(2, "0")}`;
  }

  function sizeText(bytes) {
    const value = Number(bytes) || 0;
    if (value < 1024) return `${value} B`;
    if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KB`;
    if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MB`;
    return `${(value / 1024 ** 3).toFixed(2)} GB`;
  }

  /* The lines of a history chart: per CHART_WINDOWS entry the [at, pct]
     points of the samples that report it, split into runs wherever two
     samples are more than two periods apart (the daemon was down, or the
     account could not be read), so a gap is drawn as a gap. */
  function seriesOf(samples, period, name, value) {
    const runs = [];
    let run = [], last = null;
    for (const sample of samples) {
      const window = (sample.windows || []).find((w) => w.name === name);
      const y = window ? value(window) : NaN;
      if (!Number.isFinite(y)) continue;
      if (last !== null && sample.at - last > 2 * period && run.length) { runs.push(run); run = []; }
      run.push([sample.at, y]);
      last = sample.at;
    }
    if (run.length) runs.push(run);
    return runs;
  }

  function chartSeries(samples, period) {
    const series = [];
    for (const [name, label, color] of CHART_WINDOWS) {
      const runs = seriesOf(samples, period, name, (w) => {
        const pct = w.utilization === null || w.utilization === undefined ? NaN : Number(w.utilization);
        return Number.isFinite(pct) ? Math.max(0, Math.min(100, pct)) : NaN;
      });
      if (runs.length) series.push({ name, label, color, runs });
    }
    return series;
  }

  /* The dollar lines (DOLLAR_WINDOWS) of the same samples, unclamped. */
  function dollarSeries(samples, period) {
    const series = [];
    for (const [name, label, color, field] of DOLLAR_WINDOWS) {
      const runs = seriesOf(samples, period, name, (w) =>
        (w[field] === null || w[field] === undefined ? NaN : Number(w[field])));
      if (runs.length) series.push({ name, label, color, field, runs });
    }
    return series;
  }

  /* What a history chart draws: the percentage lines when the samples have
     any, else the dollar lines. One axis either way. */
  function chartPlan(samples, period) {
    const pct = chartSeries(samples, period);
    if (pct.length) return { unit: "pct", series: pct };
    return { unit: "usd", series: dollarSeries(samples, period) };
  }

  /* The top of a dollar axis: the next 1, 2 or 5 step above the largest
     value, so the grid reads in round amounts. */
  function niceMax(value) {
    if (!(value > 0)) return 1;
    const step = 10 ** Math.floor(Math.log10(value));
    for (const k of [1, 2, 5, 10]) if (value <= k * step) return k * step;
    return 10 * step;
  }

  function svg(tag, attrs) {
    const value = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs || {})) value.setAttribute(k, String(v));
    return value;
  }
  const svgElement = svg;

  /* The viewBox x under a client x. The svg keeps its aspect ratio
     (xMidYMid meet): once max-height caps it, the drawing is scaled to the
     height and centred, so the box is wider than the drawing and a plain
     width ratio puts the crosshair off the cursor (claunch-4mi9b). */
  function viewX(clientX, rect, W, H) {
    const scale = Math.min(rect.width / W, rect.height / H);
    return (clientX - rect.left - (rect.width - W * scale) / 2) / scale;
  }

  function stamp(at) {
    return new Date(at * 1000).toLocaleString([], {
      month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  /* The lines on one axis (0-100%, or 0 to a round dollar amount), a
     crosshair and a tooltip on hover. */
  function chart(samples, omitSpend = false) {
    const { unit, series: allSeries } = chartPlan(samples, state.period);
    const series = omitSpend ? allSeries.filter((s) => s.name !== "monthly_spend") : allSeries;
    const box = node("div", "profile-usage-chart");
    if (!series.length) {
      box.append(node("p", "wf-note", samples.length
        ? "This source reports no 5h, 7d, week, month or dollar window to chart."
        : "No samples in this range yet."));
      return box;
    }
    const W = 640, H = 180, L = 36, R = 34, T = 10, B = 22;
    const ats = series.flatMap((s) => s.runs.flat().map(([at]) => at));
    let x0 = Math.min(...ats), x1 = Math.max(...ats);
    if (x1 - x0 < 60) { x0 -= 1800; x1 += 1800; }
    const top = unit === "pct" ? 100
      : niceMax(Math.max(...series.flatMap((s) => s.runs.flat().map(([, v]) => v))));
    const bottom = unit === "pct" ? 0
      : Math.min(0, ...series.flatMap((s) => s.runs.flat().map(([, v]) => v)));
    const x = (at) => L + (at - x0) / (x1 - x0) * (W - L - R);
    const y = (v) => T + (top - v) / (top - bottom) * (H - T - B);
    const tick = (v) => (unit === "pct" ? `${v}%` : `$${Number(v.toFixed(2))}`);
    const plot = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "profile-usage-svg",
      role: "img", "aria-label": `usage history, ${samples.length} samples` });
    for (const v of [bottom, (bottom + top) / 2, top]) {
      plot.append(svg("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "pu-grid" }));
      const label = svg("text", { x: L - 6, y: y(v) + 4, class: "pu-axis", "text-anchor": "end" });
      label.textContent = tick(v);
      plot.append(label);
    }
    for (const [at, anchor] of [[x0, "start"], [x1, "end"]]) {
      const label = svg("text", { x: x(at), y: H - 6, class: "pu-axis", "text-anchor": anchor });
      label.textContent = stamp(at);
      plot.append(label);
    }
    for (const s of series) {
      for (const run of s.runs) {
        if (run.length === 1) {
          plot.append(svg("circle", { cx: x(run[0][0]), cy: y(run[0][1]), r: 2.5, fill: s.color }));
          continue;
        }
        const d = run.map(([at, pct], i) => `${i ? "L" : "M"}${x(at).toFixed(1)},${y(pct).toFixed(1)}`).join("");
        plot.append(svg("path", { d, class: "pu-line", stroke: s.color }));
      }
      // Direct label at the line's last point.
      const [at, pct] = s.runs[s.runs.length - 1].slice(-1)[0];
      const tag = svg("text", { x: x(at) + 4, y: y(pct) + 4, class: "pu-direct" });
      tag.textContent = s.label;
      plot.append(tag);
    }
    const cross = svg("line", { y1: T, y2: H - B, class: "pu-cross", visibility: "hidden" });
    plot.append(cross);
    const tip = node("div", "profile-usage-tip hidden");
    const hit = svg("rect", { x: L, y: T, width: W - L - R, height: H - T - B, fill: "transparent" });
    hit.addEventListener("mousemove", (event) => {
      const rect = plot.getBoundingClientRect();
      const at = x0 + (viewX(event.clientX, rect, W, H) - L) / (W - L - R) * (x1 - x0);
      let best = null;
      for (const sample of samples) {
        if (!best || Math.abs(sample.at - at) < Math.abs(best.at - at)) best = sample;
      }
      if (!best) return;
      cross.setAttribute("x1", x(best.at));
      cross.setAttribute("x2", x(best.at));
      cross.setAttribute("visibility", "visible");
      const parts = series.map((s) => {
        const w = (best.windows || []).find((item) => item.name === s.name);
        if (!w) return null;
        const v = Number(unit === "pct" ? w.utilization : w[s.field]);
        if (!Number.isFinite(v)) return null;
        return unit === "pct" ? `${s.label} ${v.toFixed(1)}%` : `${s.label} ${money(v)}`;
      }).filter(Boolean);
      tip.textContent = `${stamp(best.at)} · ${parts.join(" · ")}`;
      tip.classList.remove("hidden");
      tip.style.left = `${Math.min(event.clientX - rect.left + 12, rect.width - 180)}px`;
    });
    hit.addEventListener("mouseleave", () => {
      cross.setAttribute("visibility", "hidden");
      tip.classList.add("hidden");
    });
    plot.append(hit);
    const legend = node("div", "profile-usage-legend");
    for (const s of series) {
      const item = node("span", "profile-usage-legend-item");
      const swatch = node("span", "profile-usage-swatch");
      swatch.style.background = s.color;
      item.append(swatch, document.createTextNode(s.label));
      legend.append(item);
    }
    box.append(legend, plot, tip);
    return box;
  }

  function tick() {
    if (!state.open) return;
    const now = Date.now();
    for (const [key, el] of state.countdowns) el.textContent = countdownText(state.nextAt.get(key), now);
    // A key whose period ran out: read it again (automatic, so it answers
    // from what the daemon's clock just read, or reads it if the clock has
    // not yet).
    for (const row of state.targets) {
      if (!row.supported || state.busy.has(row.key)) continue;
      const nextAt = state.nextAt.get(row.key);
      if (Number.isFinite(nextAt) && nextAt <= now / 1000) readUsage(row, false);
    }
  }

  function toDate(value) {
    if (value === null || value === undefined || value === "") return null;
    const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    return Number.isNaN(date.valueOf()) ? null : date;
  }

  function span(ms) {
    const minutes = Math.round(Math.abs(ms) / 60000);
    if (minutes < 1) return "<1m";
    const days = Math.floor(minutes / 1440);
    const hours = Math.floor((minutes % 1440) / 60);
    const rest = minutes % 60;
    if (days) return hours ? `${days}d ${hours}h` : `${days}d`;
    if (hours) return rest ? `${hours}h ${rest}m` : `${hours}h`;
    return `${rest}m`;
  }

  /* A span of minutes under one unit rule, so a 5h countdown and a month
     countdown are read at the same scale: minutes below an hour, hours
     below a day, days above it (claunch-hz9ma). The create form's readout
     carries the same rule as `newUsageSpan` in app.js — the two surfaces
     show the same accounts, so the same number may not read two ways. */
  function spanMinutes(minutes) {
    if (minutes < 60) return `${minutes}m`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h${String(minutes % 60).padStart(2, "0")}m`;
    const days = Math.floor(hours / 24);
    const rest = hours % 24;
    return rest ? `${days}d ${rest}h` : `${days}d`;
  }

  /* The page's countdown. It used to mirror `claunch usage` (hours only,
     cli._fmt_reset) and so read "430h32m" beside a 5h window's "4h47m";
     the page and the create form now share the day/hour rule above, while
     the CLI keeps its own output. */
  function resetText(resets, now) {
    const minutes = Math.floor((resets.valueOf() - now) / 60000);
    if (minutes <= 0) return "resetting";
    return `resets in ${spanMinutes(minutes)}`;
  }

  /* The windows `claunch usage` prints: the ones with use or a reset time,
     or all of them when none has either. */
  function shownWindows(windows) {
    const active = windows.filter((window) => Number(window.utilization) > 0 || window.resets_at
      || Number.isFinite(dollars(window.used_dollars)) || window.detail);
    return active.length ? active : windows;
  }

  function level(pct) {
    if (!Number.isFinite(pct)) return "";
    if (pct >= 90) return "high";
    if (pct >= 70) return "mid";
    return "low";
  }

  // A dollar field as a number; null and missing are not $0.
  function dollars(value) {
    return value === null || value === undefined || value === "" ? NaN : Number(value);
  }

  function money(value) {
    const number = dollars(value);
    return Number.isFinite(number) ? `$${number.toFixed(2)}` : "";
  }

  function windowLine(window) {
    const line = node("div", "profile-usage-window");
    // A reading with no percentage to show: the reader's own line
    // (opengateway-local) rather than a bar at zero.
    const detail = typeof window.detail === "string" && window.detail ? window.detail : "";
    // Spend with no limit has no percentage: the line shows the amount.
    const amountOnly = Number.isFinite(dollars(window.used_dollars))
      && !Number.isFinite(dollars(window.limit_dollars));
    const pct = amountOnly || detail ? NaN : Number(window.utilization);
    line.append(
      node("strong", "", WINDOW_LABELS[window.name] || String(window.name)),
      node("span", `profile-usage-pct ${level(pct)}`, detail || (amountOnly ? money(window.used_dollars)
        : Number.isFinite(pct) ? `${pct.toFixed(1)}%` : "—")),
    );
    const bar = node("div", `profile-usage-bar ${level(pct)}`);
    const fill = node("span");
    fill.style.width = `${Number.isFinite(pct) ? Math.max(0, Math.min(100, pct)) : 0}%`;
    bar.append(fill);
    if (amountOnly || detail) bar.classList.add("hidden");
    line.append(bar);
    const notes = [];
    const used = money(window.used_dollars);
    const limit = money(window.limit_dollars);
    const left = money(window.remaining_dollars);
    if (limit) notes.push(`${used || "$0.00"} of ${limit}`);
    else if (used && !amountOnly) notes.push(used);
    if (left) notes.push(`${left} left`);
    const resets = toDate(window.resets_at);
    if (resets) notes.push(resetText(resets, Date.now()));
    if (window.status && !QUIET_STATUSES.has(String(window.status))) notes.push(`[${window.status}]`);
    if (notes.length) {
      const small = node("small", "", notes.join(" · "));
      if (resets) small.title = `resets ${resets.toLocaleString()}`;
      line.append(small);
    }
    return line;
  }

  /* One API key's share of the account's spend. A Fireworks account several
     keys share reports one total whichever key is asked, so without this
     line two profiles holding different keys of it print the same number
     (claunch-uqnek). The label is the local profile that holds the key when
     the daemon can tell, the console's own name next, the key id last. */
  function keyLine(item, total) {
    const line = node("div", "profile-usage-window profile-usage-key");
    const amount = dollars(item.used_dollars);
    line.append(
      node("strong", "", item.label || item.key_id),
      node("span", "profile-usage-pct", money(item.used_dollars)),
    );
    const share = Number.isFinite(total) && total > 0 && Number.isFinite(amount)
      ? Math.max(0, Math.min(100, amount / total * 100)) : NaN;
    if (Number.isFinite(share)) {
      line.append(node("small", "", `${share.toFixed(0)}% of the account's month`));
    }
    const bar = node("div", "profile-usage-bar low");
    const fill = node("span");
    fill.style.width = `${Number.isFinite(share) ? share : 0}%`;
    bar.append(fill);
    line.append(bar);
    return line;
  }

  /* The account's month split by API key, under the total it splits.
     An empty breakdown has three reasons and the daemon words them
     (nothing spent yet, the keys could not be read, the account does not
     rate keys) in api_keys_note; the sentence below is only the fallback
     for a daemon that predates that field (claunch-uqnek.1). */
  function keyRows(reading) {
    const items = Array.isArray(reading.data.api_keys) ? reading.data.api_keys : [];
    const box = node("div", "profile-usage-keys");
    if (!items.length) {
      box.append(node("p", "wf-note", reading.data.api_keys_note
        || "This account did not break its spend down by API key; only the account total is shown."));
      return box;
    }
    const month = (reading.data.windows || []).find((w) => w.name === "monthly_spend");
    const total = month ? dollars(month.used_dollars) : NaN;
    box.append(node("p", "wf-note profile-usage-keys-head", "This month by API key"));
    for (const item of items) box.append(keyLine(item, total));
    return box;
  }

  /* The short window names a key row lists (the chart's own labels). */
  const KEY_WINDOW_LABELS = {
    five_hour: "5h", seven_day: "7d", weekly: "week", monthly: "month",
    monthly_spend: "month spend", credit: "credit",
  };

  /* One window of a key's reading as "5h 41.2%", or the money/detail the
     window carries instead of a percentage. */
  function keyWindowText(window) {
    const label = KEY_WINDOW_LABELS[window.name] || String(window.name || "");
    if (typeof window.detail === "string" && window.detail) return `${label} ${window.detail}`;
    const amount = dollars(window.used_dollars);
    const limit = dollars(window.limit_dollars);
    const left = dollars(window.remaining_dollars);
    if (Number.isFinite(amount) && !Number.isFinite(limit)) return `${label} ${money(amount)}`;
    const pct = Number(window.utilization);
    const parts = [Number.isFinite(pct) ? `${pct.toFixed(1)}%` : "—"];
    if (Number.isFinite(limit)) parts.push(`of ${money(limit)}`);
    if (Number.isFinite(left)) parts.push(`${money(left)} left`);
    return `${label} ${parts.join(" ")}`;
  }

  /* One key of a multi-key profile's pool (claunch-feb3f): which key it is
     (its label, else its mask), its own windows, and the fact it is the key
     the token file holds now. A key whose read failed is that row's error —
     the other keys keep their numbers. */
  function keyUsageLine(item, unmeasurable) {
    const line = node("div", "profile-usage-window profile-usage-key");
    line.append(node("strong", "", item.label || item.masked || item.id || ""));
    const reading = item.usage || null;
    let text;
    let peak = NaN;
    if (!reading) {
      text = unmeasurable ? `cannot be read: ${unmeasurable}` : "not reported for this key";
    } else if (reading.error) {
      text = `usage: ${reading.error}`;
    } else {
      const windows = shownWindows(reading.windows || []);
      text = windows.length ? windows.map(keyWindowText).join(" · ") : "no windows reported";
      const values = windows.map((w) => Number(w.utilization)).filter(Number.isFinite);
      if (values.length) peak = Math.max(...values);
    }
    line.append(node("span", `profile-usage-pct ${level(peak)}`, text));
    if (item.masked || item.current) {
      const notes = [];
      if (item.masked) notes.push(item.masked);
      if (item.current) notes.push("current — the key this profile's token file holds");
      line.append(node("small", "", notes.join(" · ")));
    }
    if (Number.isFinite(peak)) {
      const bar = node("div", `profile-usage-bar ${level(peak)}`);
      const fill = node("span");
      fill.style.width = `${Math.max(0, Math.min(100, peak))}%`;
      bar.append(fill);
      line.append(bar);
    }
    return line;
  }

  /* Every key of the pool the profile's next launch reads, under the card's
     own reading — which answers for one key and hides the rest. The daemon
     words why a pool cannot be read (an unmeasurable harness, a broken pool
     file); when it has nothing to say, waiting and empty each get their own
     sentence instead of a blank block. */
  function keyPoolRows(pool, busy) {
    const box = node("div", "profile-usage-keys");
    if (!pool) {
      box.append(node("p", "wf-note", busy
        ? "Reading every key in this profile's pool…"
        : "This profile's key pool has not been read yet; Refresh reads it."));
      return box;
    }
    if (pool.error) {
      box.append(node("p", "wf-note", `This profile's keys could not be read: ${pool.error}`));
      return box;
    }
    const data = pool.data || {};
    const keys = Array.isArray(data.keys) ? data.keys : [];
    if (!keys.length) {
      box.append(node("p", "wf-note", data.unmeasurable
        ? `This profile's keys cannot be read: ${data.unmeasurable}`
        : "This profile has no keys in its pool."));
      return box;
    }
    box.append(node("p", "wf-note profile-usage-keys-head",
      `All ${keys.length} key${keys.length === 1 ? "" : "s"} in this profile's pool`));
    for (const item of keys) box.append(keyUsageLine(item, data.unmeasurable));
    return box;
  }

  function cumulativeChart(row) {
    const box = node("div", "profile-usage-history");
    box.append(node("h4", "", "Usage history"));
    const history = state.histories.get(row.key) || { range: "7d" };
    const ranges = node("div", "profile-usage-ranges");
    for (const [name] of RANGES) {
      const button = node("button", `wf-btn clear${history.range === name ? " active" : ""}`, name);
      button.type = "button";
      button.addEventListener("click", () => {
        if (row.supported === false) { state.histories.set(row.key, { range: name }); render(); }
        else readHistory(row, name);
      });
      ranges.append(button);
    }
    box.append(ranges);
    if (state.seriesError) {
      box.append(node("p", "wf-warning", state.seriesError));
    }
    const payload = state.profileSeries || { profiles: {}, currency: "$" };
    if (!state.profileSeries && !state.seriesError) {
      box.append(node("p", "wf-note", "Loading recorded usage…"));
    }
    const data = (payload.profiles || {})[row.profile] || { points: [] };
    const seconds = (RANGES.find(([name]) => name === history.range) || [])[1];
    const since = seconds ? Date.now() / 1000 - seconds : -Infinity;
    const samples = (history.data?.samples || []).filter((sample) => sample.at >= since);
    const percentSeries = chartSeries(samples, state.period);
    const moneySeries = dollarSeries(samples, state.period);
    const spendPoints = moneySeries.flatMap((s) => s.runs.flat());
    const percentPoints = percentSeries.flatMap((s) => s.runs.flat());
    const cutoff = Math.floor(since / 86400);
    const filteredPoints = (data.points || []).filter((p) => Date.parse(`${p.day}T00:00:00Z`) / 86400000 >= cutoff);
    if (!filteredPoints.length && !spendPoints.length && !percentPoints.length) {
      if (history.error) box.append(node("p", "wf-warning", `Usage history: ${history.error}`));
      if (history.loading) box.append(node("p", "wf-note", "Loading usage history…"));
      else if (state.profileSeries) box.append(node("p", "wf-note", "No usage data in this range."));
      return box;
    }
    const keys = [["input", "read", "#388bfd"], ["cache_read", "cached read", "#1f9e89"],
      ["cache_write", "cache write", "#db6d28"], ["output", "write", "#a371f7"]];
    const sums = [0, 0, 0, 0];
    let cost = 0, priced = 0, unpriced = 0;
    const points = filteredPoints.map((p) => {
      keys.forEach(([key], i) => { sums[i] += Number(p[key]) || 0; });
      cost += Number(p.cost) || 0;
      priced += Number(p.priced_tokens) || 0;
      unpriced += Number(p.unpriced_tokens) || 0;
      return { day: p.day, sums: sums.slice(), cost };
    });
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 640 240");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "Usage history: tokens, estimated cost and provider usage");
    svg.style.width = "100%";
    svg.style.maxHeight = "280px";
    const max = Math.max(1, ...points.map((p) => p.sums.reduce((a, b) => a + b, 0)));
    const left = 70, right = 515, top = 25, bottom = 195, height = bottom - top;
    const costMax = Math.max(cost, ...spendPoints.map(([, value]) => value), 0.000001);
    const label = (x, y, text, anchor = "start") => {
      const el = document.createElementNS(SVG, "text");
      el.setAttribute("x", String(x)); el.setAttribute("y", String(y));
      el.setAttribute("text-anchor", anchor); el.setAttribute("fill", "currentColor");
      el.setAttribute("font-size", "10"); el.textContent = text; svg.append(el);
    };
    const compact = (n) => {
      for (const [scale, suffix] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]]) {
        if (n >= scale) return `${Number((n / scale).toFixed(1))}${suffix}`;
      }
      return String(Math.round(n));
    };
    label(left, 12, "Tokens", "middle");
    if (priced || spendPoints.length) label(right, 12, `Cost (${payload.currency || "$"})`, "middle");
    if (percentPoints.length) label(right + 60, 12, "Usage (%)", "middle");
    for (const fraction of [0, 0.5, 1]) {
      const y = bottom - fraction * height;
      const grid = document.createElementNS(SVG, "line");
      grid.setAttribute("x1", String(left)); grid.setAttribute("x2", String(right));
      grid.setAttribute("y1", String(y)); grid.setAttribute("y2", String(y));
      grid.setAttribute("stroke", "currentColor"); grid.setAttribute("opacity", "0.2");
      svg.append(grid);
      label(left - 8, y + 3, compact(max * fraction), "end");
      if (priced || spendPoints.length) label(right + 8, y + 3, `${payload.currency || "$"}${(costMax * fraction).toFixed(2)}`);
      if (percentPoints.length) label(right + 70, y + 3, `${fraction * 100}%`);
    }
    const days = points.map((p) => Date.parse(`${p.day}T00:00:00Z`) / 86400000);
    const allDays = days.concat(spendPoints.concat(percentPoints).map(([at]) => at / 86400));
    const firstDay = Math.min(...allDays), lastDay = Math.max(...allDays);
    const spanDays = Math.max(1, lastDay - firstDay + 1);
    const plotWidth = right - left;
    points.forEach((p, i) => {
      let stackBottom = bottom;
      const x = left + (days[i] - firstDay) / spanDays * plotWidth;
      const width = ((days[i + 1] ?? (lastDay + 1)) - days[i]) / spanDays * plotWidth;
      p.sums.forEach((value, part) => {
        const partHeight = value / max * height;
        const rect = document.createElementNS(SVG, "rect");
        rect.setAttribute("x", String(x));
        rect.setAttribute("y", String(stackBottom - partHeight));
        rect.setAttribute("width", String(Math.max(0.2, width - 1)));
        rect.setAttribute("height", String(partHeight));
        rect.setAttribute("fill", keys[part][2]);
        const title = document.createElementNS(SVG, "title");
        title.textContent = `${p.day} · ${keys[part][1]} ${value.toLocaleString()} · estimated ${payload.currency || "$"}${p.cost.toFixed(2)}`;
        rect.append(title); svg.append(rect); stackBottom -= partHeight;
      });
    });
    if (priced) {
      const line = document.createElementNS(SVG, "polyline");
      line.setAttribute("points", points.map((p, i) =>
        `${left + (days[i] - firstDay) / spanDays * plotWidth},${bottom - p.cost / costMax * height}`).join(" "));
      line.setAttribute("fill", "none");
      line.setAttribute("stroke", "#e34c62");
      line.setAttribute("stroke-width", "2");
      svg.append(line);
      if (points.length === 1) {
        const dot = document.createElementNS(SVG, "circle");
        dot.setAttribute("cx", String(left + (days[0] - firstDay) / spanDays * plotWidth)); dot.setAttribute("cy", String(bottom - cost / costMax * height));
        dot.setAttribute("r", "3"); dot.setAttribute("fill", "#e34c62");
        svg.append(dot);
      }
    }
    const historySeries = moneySeries.concat(percentSeries);
    for (const series of historySeries) for (const run of series.runs) {
      const coords = run.map(([at, value]) => [left + (at / 86400 - firstDay) / spanDays * plotWidth,
        bottom - value / (series.field ? costMax : 100) * height]);
      if (coords.length === 1) {
        svg.append(svgElement("circle", { cx: coords[0][0], cy: coords[0][1], r: 3, fill: series.color }));
      } else {
        svg.append(svgElement("polyline", { points: coords.map((p) => p.join(",")).join(" "),
          fill: "none", stroke: series.color, "stroke-width": 2 }));
      }
    }
    label(left, 212, new Date(firstDay * 86400000).toISOString().slice(0, 10));
    if (lastDay > firstDay) label(right, 212, new Date(lastDay * 86400000).toISOString().slice(0, 10), "end");
    box.append(svg);
    const legend = node("p", "wf-note");
    keys.forEach(([_, label, color], i) => {
      const part = node("span", "", `■ ${label}: ${sums[i].toLocaleString()}  `);
      part.style.color = color;
      legend.append(part);
    });
    if (priced) {
      const part = node("span", "", `━ estimated cost (${payload.currency || "$"})`);
      part.style.color = "#e34c62"; legend.append(part);
    }
    for (const series of historySeries) {
      const unit = series.field ? (payload.currency || "$") : "%";
      const part = node("span", "", `━ ${series.field ? "provider " : ""}${series.label} (${unit})  `);
      part.style.color = series.color; legend.append(part);
    }
    box.append(legend);
    if (history.error) box.append(node("p", "wf-warning", `Usage history: ${history.error}`));
    if (history.loading) box.append(node("p", "wf-note", "Loading usage history…"));
    const st = history.data?.stats;
    if (st) {
      const notes = [`${sizeText(st.bytes)} on disk`, `${st.samples || 0} samples`];
      if (Number.isFinite(st.per_day_bytes)) notes.push(`${sizeText(Math.round(st.per_day_bytes))}/day ${st.basis === "observed" ? "on average" : "projected"}`);
      if (st.first_at) notes.push(`since ${stamp(st.first_at)}`);
      box.append(node("p", "wf-note profile-usage-disk", notes.join(" · ")));
    }
    box.append(node("p", "wf-note", `estimated cost: ${priced ? (payload.currency || "$") + cost.toFixed(2) : "unavailable"} · unpriced tokens: ${unpriced.toLocaleString()}`));
    box.append(node("p", "wf-note", `Token totals and estimated cost accumulate within the selected range; daily records include whole UTC days. Ledger history is limited to 31 days. A session with ledger records uses the ledger only; transcript cost uses the latest observed model. Profile changes are resolved on five-minute intervals. ${payload.partial ? "Some transcript data is still unavailable or loading." : ""}`));
    return box;
  }

  function card(row) {
    const busy = state.busy.has(row.key);
    const section = node("section", "window-section stats-section profile-usage-card");
    // Matched by its key on the next draw (morph.js), so a card that moved
    // up the list (a profile that started a session) is kept, not rebuilt.
    section.setAttribute("data-key", "card:" + row.key);
    // Its parts are reconciled one by one: a read in flight changes the
    // head's button, and the history chart below it stays.
    section.setAttribute("data-morph", "children");
    const title = node("div", "profile-usage-head");
    const name = node("h3", "", row.profile);
    title.append(name);
    title.append(node("span", "profile-usage-chip", `provider ${row.provider}`));
    title.append(node("span", "profile-usage-chip muted", `via ${row.harness}`));
    const sessions = state.active.get(row.profile) || 0;
    if (sessions) title.append(node("span", "profile-usage-chip live", `${sessions} running`));
    if (row.supported === false) {
      title.append(node("span", "profile-usage-chip muted", "No usage API"));
      section.append(title);
      if (row.reason) section.append(node("p", "wf-note", row.reason));
      section.append(cumulativeChart(row));
      return section;
    }
    // Built empty: its text moves every second, and a built text that moved
    // would make Morph replace the whole card on every draw. render() finds
    // the countdowns on the page after the commit and writes them, the way
    // tick() does every second.
    const countdown = node("span", "profile-usage-chip muted profile-usage-next");
    countdown.setAttribute("data-key", row.key);
    countdown.title = `The daemon reads every account once per ${Math.round(state.period / 60)} minutes; Refresh reads now and restarts this timer.`;
    title.append(countdown);
    const refresh = node("button", "wf-btn clear", busy ? "Updating…" : "Refresh");
    refresh.type = "button";
    refresh.disabled = busy;
    refresh.addEventListener("click", () => readUsage(row, true));
    title.append(refresh);
    section.append(title);
    const reading = state.values.get(row.key);
    if (!reading) {
      section.append(node("p", "wf-note", busy ? "Loading usage…" : "Not read yet. Refresh to read this account."));
    } else if (reading.error) {
      section.append(node("p", "wf-warning", reading.error));
    } else {
      const windows = reading.data.windows || [];
      if (!windows.length) section.append(node("p", "wf-note", "No usage windows reported."));
      for (const window of shownWindows(windows)) section.append(windowLine(window));
      // A source that reports the account's spend (Fireworks) is split by API
      // key when the account's API rates keys apart.
      if (reading.data.source === "fireworks-billing") section.append(keyRows(reading));
      // The Fireworks API reports no prepaid balance (claunch-f5w4x.5).
      if (reading.data.source === "fireworks-billing" && !windows.some((w) => w.name === "credit")) {
        section.append(node("p", "wf-note", "To show credit left, copy the balance from the Fireworks console into ~/.claude-launcher/.claunch.yaml as credit: {balance_usd: <amount>, as_of: <YYYY-MM-DD>} on this provider or profile."));
      }
      const updated = toDate(reading.updatedAt);
      if (updated) {
        const ago = Date.now() - updated.valueOf();
        section.append(node("p", "wf-note profile-usage-updated",
          `${reading.cached ? "Cached" : "Updated"} ${span(ago)} ago · ${SOURCES[reading.data.source] || reading.data.source || ""}`));
      }
    }
    // A multi-key profile lists every key of its pool under the reading
    // above, whatever that reading answered (claunch-feb3f).
    if (row.pooled) section.append(keyPoolRows(state.keyPools.get(row.key), busy));
    section.append(cumulativeChart(row));
    return section;
  }

  /* What the page draws from, for Morph.same: every field of `state` but
     the timers, the countdown nodes and the next-read times (only the
     countdowns print those, and they are written apart from the build). The
     Maps and the Set are written in place, so they are passed as fresh
     arrays; their values are replaced on every write, never edited. The
     cards print "Updated 5m ago" and "resets in 4h47m" off the clock, so the
     minute is a part too. */
  function renderParts() {
    return [
      state.loaded, state.error, state.targets, [...state.active], [...state.values],
      [...state.busy].sort(), [...state.keyPools], state.period, [...state.histories],
      state.disk, state.profileSeries, state.seriesError, Math.floor(Date.now() / 60000),
    ];
  }

  /* The same state draws nothing; a state that moved is reconciled card by
     card (morph.js). The page removed 11-17 k elements in 32 s of a replayed
     answer (claunch-t3v77.1). The countdowns the commit left on the page --
     kept or new -- are looked up again after it, because a kept card's
     countdown is not the node this build made. */
  function render() {
    const view = document.getElementById("profile-usage-view");
    if (!view) return;
    const M = globalThis.Morph;
    if (M && M.same(view, renderParts())) return;
    const staged = M ? M.stage(view) : view;
    if (!M) view.replaceChildren();
    try {
      renderInto(staged);
    } finally {
      if (M) M.commit(view, staged);
    }
    state.countdowns = new Map();
    const now = Date.now();
    for (const el of view.querySelectorAll(".profile-usage-next")) {
      const key = el.getAttribute("data-key");
      state.countdowns.set(key, el);
      el.textContent = countdownText(state.nextAt.get(key), now);
    }
  }

  function renderInto(view) {
    const header = node("div", "stats-controls");
    header.append(node("h2", "", "Profile usage"));
    const supported = state.targets.filter((row) => row.supported);
    const all = node("button", "wf-btn clear", "Refresh all");
    all.type = "button";
    all.disabled = !supported.length || supported.every((row) => state.busy.has(row.key));
    all.addEventListener("click", () => readAll(supported, true));
    header.append(all);
    view.append(header);
    const minutes = Math.round(state.period / 60);
    view.append(node("p", "wf-note", `Subscription limits and account spend by profile and provider. The daemon reads every account once every ${minutes} minutes, each on its own timer, and keeps every reading as history; Refresh reads immediately and restarts that account's timer.`));
    if (state.disk) {
      view.append(node("p", "wf-note profile-usage-disk",
        `History on disk: ${sizeText(state.disk.bytes)} in ${state.disk.files} file(s) · ${state.disk.dir}`));
    }
    if (state.error) view.append(node("p", "wf-warning", state.error));
    if (!state.loaded) {
      if (!state.error) view.append(node("p", "wf-note", "Loading profiles…"));
      return;
    }
    if (!supported.length) view.append(node("p", "wf-note", "No profile has a provider whose usage can be read."));
    for (const row of supported) view.append(card(row));
    for (const row of state.targets.filter((item) => !item.supported)) view.append(card(row));
  }

  async function readProfileSeries() {
    try {
      const response = await globalThis.api("/api/usage/profile-series");
      if (!response.ok) throw new Error("Could not load recorded usage.");
      state.profileSeries = await response.json();
      state.seriesError = "";
      if (state.open && state.profileSeries.partial) {
        state.seriesTimer = setTimeout(readProfileSeries, 5000);
      }
    } catch (error) { state.seriesError = error.message; }
    if (state.open) render();
  }

  async function open() {
    state.open = true;
    state.error = "";
    render();
    try {
      const [targetsResponse, sessionsResponse] = await Promise.all([
        globalThis.api("/api/usage/targets"),
        globalThis.api("/api/sessions?view=rail&state=active"),
      ]);
      if (!targetsResponse.ok) throw new Error("Could not load profiles.");
      const listing = await targetsResponse.json();
      const targets = listing.targets || [];
      if (Number(listing.period_s) > 0) state.period = Number(listing.period_s);
      state.disk = listing.history || null;
      for (const row of targets) {
        const nextAt = Number(row.schedule && row.schedule.next_at);
        if (Number.isFinite(nextAt) && nextAt > 0) state.nextAt.set(row.key, nextAt);
      }
      const sessions = sessionsResponse.ok ? (await sessionsResponse.json()).sessions || [] : [];
      state.active = new Map();
      for (const session of sessions) {
        if (session.status === "exited" || !session.profile) continue;
        const profile = String(session.profile).split(":")[0];
        state.active.set(profile, (state.active.get(profile) || 0) + 1);
      }
      // Profiles with running sessions first; the rest keep name order.
      const running = (row) => (state.active.get(row.profile) ? 0 : 1);
      state.targets = targets.filter((row) => row.profile)
        .sort((a, b) => running(a) - running(b) || a.profile.localeCompare(b.profile));
      state.loaded = true;
      render();
      // Every account, automatic: the daemon's clock keeps them all in its
      // cache, so this costs a provider call only for one it has not read.
      readAll(state.targets.filter((row) => row.supported), false);
      for (const row of state.targets.filter((row) => row.supported)) readHistory(row);
      readProfileSeries();
      if (!state.ticker) state.ticker = setInterval(tick, 1000);
    } catch (error) {
      state.error = error.message || String(error);
      render();
    }
  }

  function stop() {
    state.open = false;
    if (state.ticker) { clearInterval(state.ticker); state.ticker = null; }
    if (state.seriesTimer) { clearTimeout(state.seriesTimer); state.seriesTimer = null; }
  }
  globalThis.ProfileUsagePage = {
    open, stop,
    _test: {
      readUsage, readFacts, readKeyPool, resetText, shownWindows, countdownText, sizeText, chartSeries,
      dollarSeries, chartPlan, niceMax, viewX, chart, windowLine, keyLine, keyRows, tick,
      keyWindowText, keyUsageLine, keyPoolRows, card, render,
      state,
    },
  };
})();
