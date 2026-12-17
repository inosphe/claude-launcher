/* Keep-warm in the page (claunch-uz50d), run against the real functions from
   app.js.

   What has to hold:

   - the cache-expiry risk is the time since the last model activity over the
     TTL (5 minutes when the row names none); the rail colours it green at 0,
     through yellow, to red at the TTL, and grey past it, and a row whose last
     activity the daemon does not know gets no colour at all;
   - the risk bands the rail's tooltip names split at 50 %, 80 % and the TTL;
   - the term-window strip shows a keep-warm row only while the session is in
     a window episode (holding or waiting) or a keep timer runs, and the row
     says what the clock does: state, TTL and its source, the next ping, the
     2 h window guarantee left, the timer left;
   - the timer bar is full when the page first sees a timer's end and drains
     toward its end; a new end (an extension) is a new 100 %;
   - "+30m" POSTs an extension, "stop timer" POSTs minutes 0, the window
     button POSTs the opposite of the current setting, and the answer is
     folded into the cached row;
   - a refused write leaves the cached row alone and puts the daemon's error
     on the strip. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const staticDir = path.join(__dirname, "..", "..", "src", "claude_launcher",
                            "web", "static");
const src = fs.readFileSync(path.join(staticDir, "app.js"), "utf8");

function slice(name) {
  const start = src.search(new RegExp(`(async )?function ${name}\\(`));
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function sliceLine(prefix) {
  const start = src.indexOf(prefix);
  if (start < 0) throw new Error(`cannot locate ${prefix} in app.js`);
  return src.slice(start, src.indexOf("\n", start));
}

/* ---- stub DOM ---- */
function makeEl(tag) {
  const node = {
    tag, className: "", title: "", textContent: "", type: "", dataset: {},
    children: [], listeners: {}, attrs: {}, props: {},
    style: {
      width: "",
      setProperty(k, v) { node.props[k] = v; },
      removeProperty(k) { delete node.props[k]; },
    },
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(t, fn) { this.listeners[t] = fn; },
    setAttribute(k, v) { this.attrs[k] = v; },
  };
  return node;
}
function el(tag, cls, text) {
  const node = makeEl(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
function find(node, cls) {
  if (node.className.split(" ").includes(cls)) return node;
  for (const c of node.children) {
    const hit = find(c, cls);
    if (hit) return hit;
  }
  return null;
}

const ctx = {
  el, console, Map, Math, Number, String, JSON, Promise, encodeURIComponent,
  calls: [], answer: null, renders: 0, refreshes: 0, quiets: 0,
};
ctx.api = async (url, opts) => {
  ctx.calls.push({ url, body: JSON.parse(opts.body) });
  const { status, doc } = ctx.answer;
  return { ok: status < 400, status, json: async () => doc };
};
vm.createContext(ctx);
vm.runInContext(`
  var sessionsCache = [];
  var currentName = "s1";
  var termWindowError = "";
  var termWindowView = null;
  function renderTermWindow() { renders++; }
  function refreshTermWindow() { refreshes++; }
  function applyRailQuiet() { quiets++; }
  ${slice("fmtAge")}
  ${slice("fmtSpan")}
  ${sliceLine("const KEEPWARM_EXTEND_MIN")}
  ${sliceLine("const keepwarmSpans")}
  ${["keepwarmRisk", "keepwarmRiskColor", "keepwarmRiskBand", "termKeepwarmRow",
     "keepwarmTimerFill", "keepwarmLine", "keepwarmApply", "keepwarmPost",
     "keepwarmSetTimer", "keepwarmSetWindow", "applyRailCacheRisk", "keepwarmRiskKey",
     "keepwarmCacheLeft", "keepwarmLeftShort", "sessionTabKeepwarm", "keepwarmQuietFlag",
     "railKeepwarmSignature"].map(slice).join("\n")}
  globalThis.fns = { keepwarmRisk, keepwarmRiskColor, keepwarmRiskBand, termKeepwarmRow,
                     keepwarmTimerFill, keepwarmLine, applyRailCacheRisk, keepwarmCacheLeft,
                     keepwarmLeftShort, sessionTabKeepwarm, keepwarmQuietFlag,
                     railKeepwarmSignature };
  globalThis.state = () => ({ sessionsCache, termWindowError });
  globalThis.setCache = (rows) => { sessionsCache = rows; };
`, ctx);
const f = ctx.fns;

let failures = 0;
function check(name, got, want) {
  const g = JSON.stringify(got);
  const w = JSON.stringify(want);
  if (g !== w) {
    failures++;
    console.error(`FAIL ${name}\n  got:  ${g}\n  want: ${w}`);
  }
}

const NOW = 1800000000;

/* ---- risk and its colour ---- */
check("risk is the activity age over the TTL",
      f.keepwarmRisk({ last_activity: NOW - 150, ttl_seconds: 300 }, NOW), 0.5);
check("...over the 1h TTL when the row names it",
      f.keepwarmRisk({ last_activity: NOW - 1800, ttl_seconds: 3600 }, NOW), 0.5);
check("...over 5 minutes when the row names no TTL",
      f.keepwarmRisk({ last_activity: NOW - 240 }, NOW), 0.8);
check("an unknown last activity is no risk figure",
      [f.keepwarmRisk({ last_activity: null }, NOW), f.keepwarmRisk(null, NOW)], [null, null]);
check("the colour runs green, yellow, red, then grey past the TTL",
      [0, 0.5, 1, 1.01].map(f.keepwarmRiskColor),
      ["hsl(120, 70%, 48%)", "hsl(60, 70%, 48%)", "hsl(0, 70%, 48%)", "#6e7681"]);
check("no figure, no colour", f.keepwarmRiskColor(null), "");
check("the bands split at 50%, 80% and the TTL",
      [0.49, 0.5, 0.8, 1, 1.2, null].map(f.keepwarmRiskBand),
      ["0–50% of TTL", "50–80% of TTL", "80–100% of TTL", "80–100% of TTL",
       "past the TTL", "unknown"]);

/* ---- the rail card ---- */
function card() { return el("li", "session"); }
const li = card();
f.applyRailCacheRisk(li, { status: "idle", keepwarm: { last_activity: NOW - 270, ttl_seconds: 300 } }, NOW);
check("a card past 80% of its TTL is marked high, in its colour",
      [li.dataset.cacheRisk, li.props["--cache-risk-color"]], ["high", "hsl(12, 70%, 48%)"]);
f.applyRailCacheRisk(li, { status: "idle", keepwarm: { last_activity: NOW - 400, ttl_seconds: 300 } }, NOW);
check("...and expired, in grey, past it",
      [li.dataset.cacheRisk, li.props["--cache-risk-color"]], ["expired", "#6e7681"]);
f.applyRailCacheRisk(li, { status: "idle", keepwarm: { last_activity: NOW - 60, ttl_seconds: 300 } }, NOW);
check("...and low near a fresh activity", li.dataset.cacheRisk, "low");
f.applyRailCacheRisk(li, { status: "exited", keepwarm: { last_activity: NOW - 60, ttl_seconds: 300 } }, NOW);
check("an exited card loses the marking",
      [li.dataset.cacheRisk, li.props["--cache-risk-color"]], [undefined, undefined]);

/* ---- the cache time left (claunch-uz50d.4) ---- */
check("the time left is the TTL less the time since the last activity",
      [f.keepwarmCacheLeft({ last_activity: NOW - 100, ttl_seconds: 300 }, NOW),
       f.keepwarmCacheLeft({ last_activity: NOW - 400, ttl_seconds: 300 }, NOW),
       f.keepwarmCacheLeft({ last_activity: NOW - 60 }, NOW),
       f.keepwarmCacheLeft({ last_activity: null }, NOW), f.keepwarmCacheLeft(null, NOW)],
      [200, 0, 240, null, null]);
check("the chips' short form: whole minutes, under a minute, hours, past the TTL",
      [200, 59, 3900, 0, null].map(f.keepwarmLeftShort), ["3m", "<1m", "1h05m", "만료", ""]);

/* ---- the rail card's ♨ line ---- */
const kwCard = (kw) => f.keepwarmQuietFlag({ status: "idle", keepwarm: kw }, NOW);
check("♨ leads with the cache time left, then the timer",
      kwCard({ state: "on", last_activity: NOW - 100, ttl_seconds: 300, timer_until: NOW + 1500 }).text,
      "3m · 25m00s");
check("...or the window",
      kwCard({ state: "on", last_activity: NOW - 100, ttl_seconds: 300, modes: ["window"] }).text,
      "3m · window");
check("...and alone without either",
      kwCard({ state: "on", last_activity: NOW - 100, ttl_seconds: 300 }).text, "3m");
check("without a known last activity the line is what it was",
      kwCard({ state: "on", modes: ["window"] }).text, "window");
check("a stopped clock keeps its words",
      kwCard({ state: "stopped", last_activity: NOW - 400, ttl_seconds: 300 }).text, "만료 추정 — 정지");
check("the tooltip names the time left",
      kwCard({ state: "on", last_activity: NOW - 100, ttl_seconds: 300 }).title.includes(
        "Prompt cache: expires in about 3m20s."), true);

/* ---- the top bar's tab ---- */
const tabOn = f.sessionTabKeepwarm({ status: "idle", keepwarm: {
  state: "on", ttl: "5m", ttl_source: "transcript", last_activity: NOW - 270, ttl_seconds: 300 } }, NOW);
check("a keep-warm tab gets the ♨ chip with the time left and the risk colour",
      [tabOn.chip, tabOn.key, tabOn.color],
      [{ cls: "session-tab-kw", text: "♨ <1m" }, "high", "hsl(12, 70%, 48%)"]);
check("...and its tooltip lines",
      tabOn.title, "keep-warm: on (TTL 5m, transcript)\nPrompt cache: expires in about 30s (80–100% of TTL)");
const tabOff = f.sessionTabKeepwarm({ status: "idle", keepwarm: {
  state: "off", last_activity: NOW - 60, ttl_seconds: 300 } }, NOW);
check("keep-warm off: no chip, but the risk colour and the time left",
      [tabOff.chip, tabOff.key, tabOff.title], [null, "low", "Prompt cache: expires in about 4m00s (0–50% of TTL)"]);
const tabStop = f.sessionTabKeepwarm({ status: "idle", keepwarm: {
  state: "stopped", last_activity: NOW - 400, ttl_seconds: 300 } }, NOW);
check("a stopped clock: the grey chip, expired",
      [tabStop.chip, tabStop.key], [{ cls: "session-tab-kw stopped", text: "♨ 정지" }, "expired"]);
check("nothing known, keep-warm off, or exited: nothing to show",
      [f.sessionTabKeepwarm({ status: "idle", keepwarm: { state: "off" } }, NOW),
       f.sessionTabKeepwarm({ status: "idle" }, NOW),
       f.sessionTabKeepwarm({ status: "exited", keepwarm: { state: "on", last_activity: NOW } }, NOW)],
      [null, null, null]);
check("the repaint signature moves with the minute, not the second",
      [f.sessionTabKeepwarm({ status: "idle", keepwarm: { state: "on", last_activity: NOW - 100, ttl_seconds: 300 } }, NOW).sig,
       f.sessionTabKeepwarm({ status: "idle", keepwarm: { state: "on", last_activity: NOW - 110, ttl_seconds: 300 } }, NOW).sig,
       f.sessionTabKeepwarm({ status: "idle", keepwarm: { state: "on", last_activity: NOW - 130, ttl_seconds: 300 } }, NOW).sig],
      ["low|3m|on", "low|3m|on", "low|2m|on"]);
ctx.setCache([{ name: "a", status: "idle", keepwarm: { state: "on", last_activity: NOW - 100, ttl_seconds: 300 } },
              { name: "b", status: "idle" }]);
check("the rail's signature joins the sessions that show something",
      f.railKeepwarmSignature(NOW), "a:low|3m|on,");
ctx.setCache([]);

/* ---- the strip row ---- */
const kwOn = { state: "on", ttl: "5m", ttl_source: "transcript", next_ping_at: NOW + 90,
               window_on: true, window_until: NOW + 3600, timer_until: null };
check("no window episode and no timer: no row",
      f.termKeepwarmRow({ holding: [], waiting: [], keepwarm: kwOn }, NOW), null);
check("no keep-warm block: no row",
      f.termKeepwarmRow({ holding: [{}] }, NOW), null);
const inWin = f.termKeepwarmRow({ holding: [{}], waiting: [], keepwarm: kwOn }, NOW);
check("in a window the row names state, TTL, next ping and the guarantee left",
      inWin.parts, ["on", "TTL 5m (transcript)", "next ping in 1m30s",
                    "window: 1h00m of the 2h guarantee left"]);
check("...and has no timer", inWin.timerLeft, 0);
const past = f.termKeepwarmRow({ holding: [], waiting: [{}],
  keepwarm: { ...kwOn, window_until: NOW - 1 } }, NOW);
check("a waiter past its 2 h says so",
      past.parts[past.parts.length - 1], "window: past the 2h guarantee");
const stopped = f.termKeepwarmRow({ holding: [{}], waiting: [],
  keepwarm: { state: "stopped", ttl: "1h", window_on: false, window_source: "template:t1" } }, NOW);
check("a stopped clock says the cache is estimated expired, and a window that is off names its source",
      stopped.parts, ["만료 추정 — 정지", "TTL 1h", "window: off (template:t1)"]);
const timerOnly = f.termKeepwarmRow({ holding: [], waiting: [],
  keepwarm: { ...kwOn, timer_until: NOW + 1800 } }, NOW);
check("a running timer alone shows the row, with the time left",
      [timerOnly.inWindow, timerOnly.timerLeft, timerOnly.parts[timerOnly.parts.length - 1]],
      [false, 1800, "timer 30m00s left"]);

/* ---- the timer bar ---- */
check("the bar is full when a timer's end is first seen",
      f.keepwarmTimerFill("s1", NOW + 1800, NOW), 1);
check("...and drains toward that end",
      f.keepwarmTimerFill("s1", NOW + 1800, NOW + 900), 0.5);
check("an extension is a new 100%",
      f.keepwarmTimerFill("s1", NOW + 2700, NOW + 900), 1);
check("no timer, no fill", f.keepwarmTimerFill("s1", null, NOW), 0);

const line = f.keepwarmLine(timerOnly, "s1", NOW);
check("the row has its facts and a bar at full width",
      [find(line, "tw-facts").textContent.startsWith("on · TTL 5m"),
       find(line, "tw-kw-fill").style.width], [true, "100%"]);
check("outside a window there is no window toggle",
      find(line, "tw-kw-toggle"), null);
const winLine = f.keepwarmLine(inWin, "s1", NOW);
check("in a window without a timer: a toggle that says on, no bar, no stop",
      [find(winLine, "tw-kw-toggle").textContent, find(winLine, "tw-kw-toggle").attrs["aria-pressed"],
       find(winLine, "tw-kw-bar"), find(winLine, "tw-kw-stop")],
      ["window keep-warm: on", "true", null, null]);

/* ---- the buttons' writes ---- */
async function main() {
  ctx.setCache([{ name: "s1", keepwarm: { state: "on", ttl: "5m" }, keepwarm_until: null }]);
  ctx.answer = { status: 200, doc: { name: "s1", keepwarm_until: NOW + 3600,
                                     keepwarm: { timer_until: NOW + 3600 } } };
  await find(line, "tw-kw-extend").listeners.click();
  check("+30m posts an extension of 30 minutes",
        ctx.calls.pop(), { url: "/api/sessions/s1/keepwarm-timer",
                           body: { minutes: 30, extend: true } });
  const row = ctx.state().sessionsCache[0];
  check("...and folds the answer into the cached row, keeping what the answer leaves out",
        [row.keepwarm_until, row.keepwarm.timer_until, row.keepwarm.ttl],
        [NOW + 3600, NOW + 3600, "5m"]);
  check("...then redraws the rail and the strip", [ctx.quiets, ctx.refreshes], [1, 1]);

  ctx.answer = { status: 200, doc: { name: "s1", keepwarm_until: null, keepwarm: {} } };
  await find(line, "tw-kw-stop").listeners.click();
  check("stop posts minutes 0", ctx.calls.pop().body, { minutes: 0, extend: false });

  ctx.answer = { status: 200, doc: { name: "s1", window_keepwarm: false, keepwarm: { window_on: false } } };
  await find(winLine, "tw-kw-toggle").listeners.click();
  check("the window toggle posts the opposite of the current setting",
        ctx.calls.pop(), { url: "/api/sessions/s1/window-keepwarm", body: { on: false } });

  const before = JSON.stringify(ctx.state().sessionsCache);
  const renders = ctx.renders;
  ctx.answer = { status: 400, doc: { error: "'minutes' must be a number" } };
  await find(line, "tw-kw-extend").listeners.click();
  check("a refused write leaves the cached row alone",
        JSON.stringify(ctx.state().sessionsCache), before);
  check("...and puts the daemon's error on the strip",
        [ctx.state().termWindowError, ctx.renders], ["keep-warm: 'minutes' must be a number", renders + 1]);

  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("keepwarm_check: ok");
}
main().catch((e) => { console.error(e); process.exit(1); });
