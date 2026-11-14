/* The create form's usage readout (claunch-yx2bd), run against the real
   functions from app.js.

   The Runs-as section decides whose token a session spends; this block says
   what that token has left. What has to hold:

   - nothing is asked for while no profile is selected, and the block stays
     hidden until an answer lands (a daemon that cannot serve the route draws
     nothing rather than an error);
   - the profile's own windows are drawn from the answer, in the same
     vocabulary the usage page uses (5h/7d/…, percent, reset countdown);
   - a pool is listed one row per key, each row carrying the masked token and
     when that key was last spent ("never used" when it never was; the stamp
     arrives as an ISO string and the reader also takes epochs, because the
     usage cache's own stamp is one), and the row the NEXT LAUNCH takes is
     marked from the server's `next` — not guessed here;
   - the strategy select is offered only for a pool and enabled only when
     there are two or more keys to choose between, because that is the only
     case the choice changes anything;
   - a usage strategy (usage-min/usage-max) is not previewed by the server, so
     the row its rule would take on the numbers shown is marked as "lowest
     now"/"highest now" — arithmetic on the last read, not a promise;
   - an answer for a profile the operator has already left never paints over
     the one they picked next;
   - a refused read (409, unreadable pool) is shown as the sentence the daemon
     sent. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");

let failures = 0;
function check(label, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) return;
  failures++;
  console.error(`FAIL ${label}\n  got  ${g}\n  want ${w}`);
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf(") {", start) + 2; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* The const block (the TTL, the two label tables and the state object) is not
   a function, so it needs its own cut: everything between the first const and
   the first helper below it. */
function constBlock() {
  const start = src.indexOf("const NEW_USAGE_TTL_MS");
  const end = src.indexOf("function newUsageAge(");
  if (start < 0 || end < start) throw new Error("cannot locate the usage consts");
  return src.slice(start, end);
}

/* ---- stub DOM ---- */
function makeNode(tag) {
  const classes = new Set();
  const style = {};
  style.setProperty = (name, value) => { style[name] = value; };
  const node = {
    tag, style, children: [], listeners: {}, dataset: {},
    title: "", textContent: "", disabled: false, value: "",
  };
  Object.defineProperty(node, "className", {
    get: () => [...classes].join(" "),
    set: (value) => {
      classes.clear();
      String(value || "").split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
    },
  });
  Object.defineProperty(node, "options", {
    get: () => node.children.filter((child) => child.tag === "option"),
  });
  Object.defineProperty(node, "innerHTML", {
    get: () => "",
    set: (value) => { if (!value) node.children.length = 0; },
  });
  node.classList = {
    add: (c) => classes.add(c),
    remove: (c) => classes.delete(c),
    contains: (c) => classes.has(c),
    toggle: (c, on) => {
      const want = on === undefined ? !classes.has(c) : !!on;
      if (want) classes.add(c); else classes.delete(c);
      return want;
    },
  };
  node.appendChild = (child) => { node.children.push(child); return child; };
  node.append = (...items) => { node.children.push(...items); };
  node.addEventListener = (type, fn) => {
    (node.listeners[type] ||= []).push(fn);
  };
  node.click = () => (node.listeners.click || []).forEach((fn) => fn({}));
  return node;
}

const IDS = [
  "new-usage", "new-usage-who", "new-usage-when", "new-usage-refresh",
  "new-usage-windows", "new-usage-keys", "new-strategy-row",
  "new-key-strategy", "new-key-roll", "new-usage-note",
  "new-auto-key-row", "new-auto-key-switch",
];
const nodes = {};
for (const id of IDS) nodes[id] = makeNode("div");
const document = { createElement: makeNode };
const form = { profile: {} };
const $ = (id) => (id === "new-session" ? form : nodes[id] || null);

/* ---- stub daemon ---- */
const fetches = [];
const calls = [];
const pending = [];
function api(url, opts) {
  fetches.push(url);
  calls.push({ url, opts: opts || null });
  return new Promise((resolve) => pending.push({ url, resolve }));
}
function settle(index, spec) {
  pending[index].resolve({
    ok: spec.ok !== false,
    status: spec.status || 200,
    json: async () => spec.body,
  });
}
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

let selectorNow = "";
// The form is the only host of this block; the page's own predicate is
// stubbed here so the "off screen costs nothing" rule can be driven.
let formOnScreen = true;
// The session the form would spawn from, when it names one. The borrow rule
// is the real borrowInPlay's (sliced below), so this is its other input.
let parentNow = null;
const env = {
  $, document, api,
  newProfileSelector: () => selectorNow,
  spawnParent: () => parentNow,
  baseProfileName: (s) => String(s || "").split(":")[0],
  sessionFormHeld: () => formOnScreen,
  Date, Math, Number, String, JSON, encodeURIComponent, Promise,
};
const build = new Function(
  ...Object.keys(env),
  constBlock() +
  slice("newUsageAge") + slice("newUsageWindowLabel") + slice("newUsageOrderedWindows") +
  slice("newUsagePeak") +
  slice("newUsageLevel") + slice("newUsageMoney") + slice("newUsageSpan") +
  slice("newUsageReset") +
  slice("newUsageWindowText") + slice("newUsageWindowParts") + slice("newUsageBar") +
  slice("newUsageBarSlot") +
  slice("newUsageWindowLine") + slice("newUsageKeyCell") +
  slice("newUsageKeySummary") + slice("newUsageFillStrategies") +
  slice("borrowInPlay") +
  slice("newUsageLender") + slice("newUsageSelector") +
  slice("renderNewUsage") + slice("startNewUsageRead") +
  slice("setNewKeyStrategy") + slice("newUsageProfileName") +
  slice("newFormCreatesTopLevel") + slice("setNewKeyChoice") +
  slice("rollNewKey") + slice("applyNewKeyStrategy") +
  "; return { renderNewUsage, startNewUsageRead, setNewKeyStrategy,"
  + " setNewKeyChoice, rollNewKey, applyNewKeyStrategy, newUsageAge,"
  + " newUsageReset, newUsageSpan, newUsageOrderedWindows,"
  + " state: newUsageState, pin: () => newSessionKeyId };",
);
const usage = build(...Object.values(env));

const box = nodes["new-usage"];
const windowsBox = nodes["new-usage-windows"];
const keysBox = nodes["new-usage-keys"];
const select = nodes["new-key-strategy"];
const roll = nodes["new-key-roll"];
const strategyRow = nodes["new-strategy-row"];
const note = nodes["new-usage-note"];
const who = nodes["new-usage-who"];
/* The automatic key switch (claunch-d2t79): the session's answer, asked where
   the pool it applies to is drawn. */
const autoRow = nodes["new-auto-key-row"];
const autoBox = nodes["new-auto-key-switch"];

function windowLine(name, utilization) {
  return { name, utilization, resets_at: null, status: "ok" };
}

/* A key row's window cell: [label, value] under one head, then the bar and
   the countdown (claunch-hz9ma). */
const cellsOf = (row) => row.children[3].children;
const cellLabel = (cell) => cell.children[0].children[0].textContent;
const cellValue = (cell) => cell.children[0].children[1].textContent;
const cellReset = (cell) => {
  const reset = cell.children.find((child) => /new-usage-cell-reset/.test(child.className));
  return reset ? reset.textContent : "";
};
/* A resets_at far enough inside its minute that a slow harness cannot push
   the floored countdown onto the previous minute. */
const resetsIn = (minutes) =>
  new Date(Date.now() + minutes * 60000 + 30000).toISOString();

function doc(over = {}) {
  return {
    profile: "work", owner: null, pooled: false, strategy: null,
    strategies: ["rotation", "usage-min", "usage-max", "random", "manual"],
    next: null, next_unknown: null, unmeasurable: null, keys: [],
    usage: {
      source: "oauth-usage", cached: true, updated_at: Date.now() / 1000,
      windows: [windowLine("five_hour", 12)],
    },
    usage_error: null,
    ...over,
  };
}

async function main() {
  /* ---- the age reader takes both clocks the answer can carry ---- */
  // profile_keys writes last_used_at as an ISO string; the usage cache keeps
  // an epoch in seconds. Reading the ISO one as seconds ended a row at
  // "used " (claunch-yx2bd review), so both shapes are checked directly.
  check("an ISO stamp is read as a time",
    usage.newUsageAge(new Date(Date.now() - 120000).toISOString()), "2m ago");
  check("an epoch in seconds is still read",
    usage.newUsageAge(Date.now() / 1000 - 120), "2m ago");
  check("an absent stamp reads as nothing", usage.newUsageAge(null), "");

  /* ---- no profile: silent, and nothing asked ---- */
  selectorNow = "";
  usage.renderNewUsage();
  check("no profile hides the block", box.classList.contains("hidden"), true);
  check("no profile asks nothing", fetches.length, 0);

  /* ---- off screen: silent, and nothing asked ---- */
  selectorNow = "work:claude";
  formOnScreen = false;
  usage.renderNewUsage();
  check("a form off screen asks nothing", fetches.length, 0);
  check("...and keeps the block hidden", box.classList.contains("hidden"), true);
  formOnScreen = true;

  /* ---- a single token: its own windows, no key list, the pool hint ---- */
  usage.renderNewUsage();
  check("a read starts for the selected profile", fetches[0],
    "/api/usage/keys?profile=work%3Aclaude&refresh=auto");
  check("nothing is drawn before the answer", box.classList.contains("hidden"), true);
  settle(0, { body: doc() });
  await flush();
  check("the block opens when the answer lands", box.classList.contains("hidden"), false);
  check("it names the profile", who.textContent, "Usage · work");
  check("the windows are drawn", windowsBox.children.length, 1);
  check("a window names its span in its own column",
    windowsBox.children[0].children[0].textContent, "5h");
  check("...and its value in the next",
    windowsBox.children[0].children[1].textContent, "12%");
  check("a single token has no key list", keysBox.classList.contains("hidden"), true);
  check("the strategy row is still on the form for a single token",
    strategyRow.classList.contains("hidden"), false);
  check("...and it cannot pick a strategy", select.disabled, true);
  check("the note names how to get a pool", /one token/.test(note.textContent), true);
  check("the note stays visible", note.classList.contains("hidden"), false);
  check("no window error is shown", note.textContent.includes("usage unavailable"), false);
  check("a single token cannot switch keys on a limit",
    autoRow.classList.contains("hidden"), true);

  /* ---- a window with no percentage keeps the countdown in its column
     (claunch-hz9ma.1) ----
     A detail sentence, or an amount with no limit, leaves nothing for the
     bar to fill. The row must still draw the bar's place: the countdown is
     auto-placed into the next free column, so dropping the bar moved it into
     the bar's own column and the two rows' countdowns stopped lining up. */
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, {
    body: doc({
      usage: {
        source: "oauth-usage", cached: true, updated_at: Date.now() / 1000,
        windows: [
          { name: "five_hour", detail: "12 calls this machine",
            resets_at: resetsIn(287) },
          { name: "weekly", utilization: 40, resets_at: resetsIn(6997) },
        ],
      },
    }),
  });
  await flush();
  const detailRow = windowsBox.children[0];
  const pctRow = windowsBox.children[1];
  // `at` stays safe when the row loses a column: the failure is then reported
  // as a check, instead of a TypeError that would hide every check after it.
  const at = (row, index) =>
    ((row && row.children[index] && row.children[index].className) || "");
  check("a detail window's row has four columns",
    detailRow.children.length, 4);
  check("...with the bar's place kept, unpainted",
    at(detailRow, 2), "new-usage-bar-slot");
  check("...so its countdown is in the fourth column",
    at(detailRow, 3), "new-usage-window-reset");
  check("a percentage window counts down in that same column",
    [at(pctRow, 2).startsWith("new-usage-bar "), at(pctRow, 3)],
    [true, "new-usage-window-reset"]);

  /* ---- a pool: every key, and the next launch's key marked ---- */
  selectorNow = "work:claude";
  usage.state.at = 0;  // the TTL has run out; a fresh read
  usage.renderNewUsage();
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "rotation",
      next: { key_id: "k-2", strategy: "rotation", fallback: null },
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: true,
          next: false, last_used_at: new Date(Date.now() - 120000).toISOString(),
          usage: { windows: [windowLine("five_hour", 12)], error: null } },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false,
          next: true, last_used_at: null,
          usage: { windows: [windowLine("five_hour", 80)], error: null } },
      ],
    }),
  });
  await flush();
  check("every key is listed", keysBox.children.length, 2);
  check("the key list is shown for a pool", keysBox.classList.contains("hidden"), false);
  check("the key in the token file says so",
    keysBox.children[0].children[0].textContent, "in use");
  check("the next launch's key is marked",
    keysBox.children[1].children[0].textContent, "next");
  check("a next row is lit", keysBox.children[1].className.includes("next"), true);
  check("a key row carries its own numbers",
    cellValue(cellsOf(keysBox.children[1])[0]), "80%");
  check("the masked token is drawn on the row",
    keysBox.children[1].children[2].textContent, "sk-B…2222");
  check("a key never spent says so",
    keysBox.children[1].children[4].textContent, "never used");
  check("a key that was spent says when",
    keysBox.children[0].children[4].textContent, "used 2m ago");
  check("the note names the next key and its strategy",
    note.textContent.includes("next launch takes spare (rotation)"), true);
  check("the strategy row is offered for a pool",
    strategyRow.classList.contains("hidden"), false);
  check("the strategy select holds every strategy",
    select.children.map((o) => o.value),
    ["rotation", "usage-min", "usage-max", "random", "manual"]);
  check("the strategy select shows the pool's answer", select.value, "rotation");
  check("a pool with two keys may set the strategy", select.disabled, false);
  check("...and may ask to switch keys on a limit",
    autoRow.classList.contains("hidden"), false);

  /* ---- one scale, one order, one set of columns (claunch-hz9ma) ---- */
  // The profile and two keys report the same three spans, out of order, and
  // one key does not report a month at all. The display's job is that a
  // reader compares them by column: 5h, week, month, in that order, with the
  // countdown in one unit rule.
  check("a span under an hour is minutes", usage.newUsageSpan(47), "47m");
  check("a span under a day is hours and minutes", usage.newUsageSpan(287), "4h47m");
  check("an exact hour pads the minutes", usage.newUsageSpan(180), "3h00m");
  check("a span of a day or more is days and hours", usage.newUsageSpan(6997), "4d 20h");
  check("...with the minutes dropped", usage.newUsageSpan(25832), "17d 22h");
  check("...and the hours dropped when they are zero", usage.newUsageSpan(2880), "2d");
  check("the countdown uses the same units",
    usage.newUsageReset(resetsIn(287)), "resets in 4h47m");
  check("windows are ordered shortest first",
    usage.newUsageOrderedWindows([{ name: "monthly" }, { name: "five_hour" },
                                  { name: "weekly" }]).map((w) => w.name),
    ["five_hour", "weekly", "monthly"]);
  check("a window name the order table does not know keeps its place last",
    usage.newUsageOrderedWindows([{ name: "custom" }, { name: "seven_day" },
                                  { name: "other" }]).map((w) => w.name),
    ["seven_day", "custom", "other"]);

  selectorNow = "work:claude";
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "rotation",
      next: { key_id: "k-1", strategy: "rotation", fallback: null },
      usage: {
        source: "oauth-usage", cached: true, updated_at: Date.now() / 1000,
        windows: [
          { name: "monthly", utilization: 89, resets_at: resetsIn(25832), status: "ok" },
          { name: "five_hour", utilization: 0, resets_at: resetsIn(287), status: "ok" },
          { name: "weekly", utilization: 8, resets_at: resetsIn(6997), status: "ok" },
        ],
      },
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: true, next: true,
          usage: { windows: [
            { name: "weekly", utilization: 8, resets_at: resetsIn(6997) },
            { name: "five_hour", utilization: 0, resets_at: resetsIn(287) },
          ], error: null } },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false, next: false,
          usage: { windows: [
            { name: "monthly", utilization: 100, resets_at: resetsIn(36530) },
            { name: "five_hour", utilization: 5, resets_at: resetsIn(287) },
            { name: "weekly", utilization: 100, resets_at: resetsIn(11637) },
          ], error: null } },
      ],
    }),
  });
  await flush();
  check("the profile's windows are listed shortest first",
    windowsBox.children.map((row) => row.children[0].textContent),
    ["5h", "week", "month"]);
  check("a month countdown reads in days and hours",
    windowsBox.children[2].children[3].textContent, "resets in 17d 22h");
  check("a week countdown reads in days and hours",
    windowsBox.children[1].children[3].textContent, "resets in 4d 20h");
  check("a 5h countdown stays in hours and minutes",
    windowsBox.children[0].children[3].textContent, "resets in 4h47m");
  const row1 = cellsOf(keysBox.children[0]);
  const row2 = cellsOf(keysBox.children[1]);
  check("every key row draws every column, even one it does not report",
    [row1.length, row2.length], [3, 3]);
  check("...in the same order as the profile's reading",
    row1.map(cellLabel), ["5h", "week", "month"]);
  check("a window a key did not report is a dash in its own column",
    [cellLabel(row1[2]), cellValue(row1[2])], ["month", "—"]);
  check("the columns carry each key's own values",
    [cellValue(row1[0]), cellValue(row1[1]), cellValue(row2[2])], ["0%", "8%", "100%"]);
  check("a key's countdown uses the same units",
    [cellReset(row1[1]), cellReset(row2[2])], ["resets in 4d 20h", "resets in 25d 8h"]);
  check("the key rows and the profile's rows draw the same columns",
    row1.length === row2.length && row1.length === windowsBox.children.length, true);

  /* ---- a key window with no percentage keeps the bar's place too ---- */
  // A key cell stacks its parts vertically (head, bar, countdown) instead of
  // the profile row's four-column grid, so the bar is child 1 and the
  // countdown child 2. A window that reports a detail line has no usable
  // percentage, and that is exactly where the bar used to vanish and the
  // countdown ride up — the same regression the profile-row assertions above
  // pin, on the other renderer (claunch-hz9ma.1.1). `atCell` reads a missing
  // child as "" so the failure is a check, not a TypeError that would hide
  // every check after it.
  selectorNow = "work:claude";
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "rotation",
      next: { key_id: "k-1", strategy: "rotation", fallback: null },
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: true, next: true,
          usage: { windows: [
            { name: "five_hour", detail: "12 calls this machine",
              resets_at: resetsIn(287) },
            { name: "weekly", utilization: 40, resets_at: resetsIn(6997) },
          ], error: null } },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false, next: false,
          usage: { windows: [
            { name: "five_hour", utilization: 5, resets_at: resetsIn(287) },
            { name: "weekly", utilization: 100, resets_at: resetsIn(6997) },
          ], error: null } },
      ],
    }),
  });
  await flush();
  const atCell = (cell, index) =>
    ((cell && cell.children[index] && cell.children[index].className) || "");
  const detailCell = cellsOf(keysBox.children[0])[0];
  const pctCell = cellsOf(keysBox.children[1])[0];
  check("a key window that reports a detail line says so",
    cellValue(detailCell), "12 calls this machine");
  check("a key window with a detail line still has three parts",
    detailCell.children.length, 3);
  check("...with the bar's place kept, unpainted",
    atCell(detailCell, 1), "new-usage-bar-slot");
  check("...so its countdown sits under it in the same unit",
    [atCell(detailCell, 2), cellReset(detailCell)],
    ["new-usage-cell-reset", "resets in 4h47m"]);
  check("a percentage key window paints that same place",
    [atCell(pctCell, 1).startsWith("new-usage-bar "),
     atCell(pctCell, 2), cellReset(pctCell)],
    [true, "new-usage-cell-reset", "resets in 4h47m"]);

  /* A pool that shrinks under the tick leaves a hidden box ticked. A hidden
     answer must not ride the submit as if it were chosen, so the render
     clears it. */
  autoBox.checked = true;
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, { body: doc() });
  await flush();
  check("a pool that shrinks hides the answer and clears the tick",
    [autoRow.classList.contains("hidden"), autoBox.checked], [true, false]);

  /* ---- a usage strategy names its pick, marked as this read's answer ---- */
  selectorNow = "work:claude";
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "usage-min",
      next: { key_id: "k-2", strategy: "usage-min", fallback: null, exact: false },
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: false,
          next: false, usage: { windows: [windowLine("five_hour", 12)], error: null } },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false,
          next: true, usage: { windows: [windowLine("five_hour", 80)], error: null } },
      ],
    }),
  });
  await flush();
  check("a usage strategy marks the row the server named",
    [keysBox.children[0].children[0].textContent,
     keysBox.children[1].children[0].textContent], ["", "next"]);
  check("the note names that key and its strategy",
    note.textContent.includes("next launch takes spare (usage-min)"), true);
  check("...and says the launch reads the accounts again",
    note.textContent.includes("the launch reads the accounts again"), true);
  check("no row is marked by arithmetic any more",
    keysBox.children[0].children.length, 6);

  /* ---- the per-row manual choice writes manual + that key ---- */
  // Pressing "use" is the manual strategy and, at creation, the pin: one
  // click decides the profile's next key AND the session this form makes.
  selectorNow = "work:claude";
  calls.length = 0;
  keysBox.children[1].children[5].click();
  check("the row's use button is a strategy write with the key",
    calls[0] && calls[0].url, "/api/profiles/work/keys/strategy");
  check("...for manual, naming that key",
    calls[0] && JSON.parse(calls[0].opts.body),
    { strategy: "manual", key_id: "k-2" });
  check("...and the session this form creates is pinned to it",
    usage.pin(), "k-2");
  settle(pending.length - 1, {
    body: { profile: "work", owner: "work", strategy: "manual",
            pick: "k-2", keys: 2 },
  });
  await flush();
  check("the write is acknowledged", usage.state.flash, "strategy saved: manual");

  /* ---- roll: random's re-draw, as many times as pressed ---- */
  selectorNow = "work:claude";
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "random",
      next: { key_id: "k-1", strategy: "random", fallback: null, exact: true },
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: false,
          next: true, usage: { windows: [windowLine("five_hour", 12)], error: null } },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false,
          next: false, usage: { windows: [windowLine("five_hour", 80)], error: null } },
      ],
    }),
  });
  await flush();
  check("roll is offered for a pool", roll.classList.contains("hidden"), false);
  check("the draw is named as the next launch's key",
    note.textContent.includes("next launch takes main (random)"), true);
  check("...and a stored draw is not hedged",
    note.textContent.includes("reads the accounts again"), false);

  calls.length = 0;
  roll.onclick();
  check("roll asks the daemon to draw", calls[0] && calls[0].url,
    "/api/profiles/work/keys/roll");
  check("...with a POST", calls[0] && calls[0].opts.method, "POST");
  settle(pending.length - 1, {
    body: { profile: "work", owner: "work", strategy: "random", pick: "k-2",
            key: { id: "k-2", label: "spare", masked: "sk-B…2222" } },
  });
  await flush();
  check("the draw is acknowledged", usage.state.flash, "drew spare");
  check("a roll re-reads the block", fetches[fetches.length - 1],
    "/api/usage/keys?profile=work%3Aclaude&refresh=auto");
  settle(pending.length - 1, { body: doc({}) });
  await flush();

  /* ---- one key in the pool: the row is offered, the choice is not ---- */
  selectorNow = "work:claude";
  usage.startNewUsageRead("work:claude", false);  // owns the block from here
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "rotation",
      next: { key_id: "k-1", strategy: "rotation", fallback: null },
      keys: [{ id: "k-1", label: "only", masked: "sk-A…1111", current: true,
        next: true, usage: { windows: [windowLine("five_hour", 12)], error: null } }],
    }),
  });
  await flush();
  check("one key is not a list", keysBox.classList.contains("hidden"), true);
  check("one key may not pick a strategy", select.disabled, true);
  check("the note says why", note.textContent.includes("two or more"), true);

  /* ---- a refused read is shown as the daemon's sentence ---- */
  selectorNow = "other:claude";
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, { ok: false, status: 409, body: { error: "cannot read key pool" } });
  await flush();
  check("a refusal keeps the block visible", box.classList.contains("hidden"), false);
  check("the refusal is shown as sent", note.textContent, "cannot read key pool");

  /* ---- a late answer for a profile the operator left is dropped ---- */
  selectorNow = "late:claude";
  usage.state.at = 0;
  usage.renderNewUsage();
  const lateRead = pending.length - 1;
  selectorNow = "next:claude";
  usage.renderNewUsage();
  const currentRead = pending.length - 1;
  settle(currentRead, { body: doc({ profile: "next" }) });
  await flush();
  check("the answer for the selected profile is drawn", who.textContent, "Usage · next");
  settle(lateRead, { body: doc({ profile: "late" }) });
  await flush();
  check("a late answer does not paint over it", who.textContent, "Usage · next");

  /* ---- the strategy write goes to the pool's own profile ---- */
  // The row is on screen for this profile, so the form's selector is the one
  // the write is about (an acknowledgment for another profile is dropped by
  // renderNewUsage, which the last section already holds).
  selectorNow = "work:claude";
  calls.length = 0;
  usage.setNewKeyStrategy("work", "work:claude", "usage-min");
  check("the strategy is saved with a POST", calls[0] && calls[0].url,
    "/api/profiles/work/keys/strategy");
  check("...carrying the strategy that was picked",
    calls[0] && JSON.parse(calls[0].opts.body).strategy, "usage-min");
  settle(pending.length - 1, {
    body: { profile: "work", owner: "work", strategy: "usage-min", keys: 2 },
  });
  await flush();
  check("an accepted write is acknowledged", usage.state.flash,
    "strategy saved: usage-min");

  calls.length = 0;
  usage.setNewKeyStrategy("work", "work:claude", "weighted");
  settle(pending.length - 1, {
    ok: false, status: 400, body: { error: "unknown strategy 'weighted'" },
  });
  await flush();
  check("a refused write says what the daemon said", usage.state.flash,
    "unknown strategy 'weighted'");

  /* ---- after a write, the block repaints from the answer ---- */
  // The select and the NEXT marker are the group the report was about: a
  // saved usage-max has to come back as usage-max, name the key the server
  // picked, and say the launch reads the accounts again (claunch-gxmh1).
  selectorNow = "work:claude";
  usage.state.at = 0;
  usage.renderNewUsage();
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "rotation",
      next: { key_id: "k-1", strategy: "rotation", fallback: null },
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: true, next: true,
          usage: { windows: [windowLine("five_hour", 12)], error: null } },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false, next: false,
          usage: { windows: [windowLine("five_hour", 80)], error: null } },
      ],
    }),
  });
  await flush();
  check("the block starts on the stored strategy", select.value, "rotation");
  const saved = usage.setNewKeyStrategy("work", "work:claude", "usage-max");
  settle(pending.length - 1, {
    body: { profile: "work", owner: "work", strategy: "usage-max", keys: 2 },
  });
  await saved;
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "usage-max",
      next: { key_id: "k-2", strategy: "usage-max", fallback: null, exact: false },
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: true, next: false,
          usage: { windows: [windowLine("five_hour", 12)], error: null } },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false, next: true,
          usage: { windows: [windowLine("five_hour", 80)], error: null } },
      ],
    }),
  });
  await flush();
  check("the select shows the strategy that was saved", select.value, "usage-max");
  check("the NEXT marker follows the server's pick",
    [keysBox.children[0].children[0].textContent,
     keysBox.children[1].children[0].textContent], ["in use", "next"]);
  check("...and the note names that key and strategy",
    note.textContent.includes("next launch takes spare (usage-max)"), true);
  check("a usage pick is hedged, not promised",
    note.textContent.includes("the launch reads the accounts again"), true);

  /* ---- a borrow reads the lender's pool (claunch-e48es) ---- */
  // The launch runs on the lender's token, so the keys a pin can name are
  // the lender's; the block asks for them under the lender's bare name.
  selectorNow = "work:claude";
  usage.startNewUsageRead("work:claude", false);  // owns the block from here
  settle(pending.length - 1, {
    body: doc({
      pooled: true, owner: "work", strategy: "rotation",
      keys: [
        { id: "k-1", label: "main", masked: "sk-A…1111", current: true, next: true },
        { id: "k-2", label: "spare", masked: "sk-B…2222", current: false, next: false },
      ],
    }),
  });
  await flush();
  keysBox.children[1].children[5].click();
  check("a pin taken on the own profile", usage.pin(), "k-2");
  form.borrow = { value: "lend", disabled: false };
  fetches.length = 0;
  usage.renderNewUsage();
  check("a borrow asks for the lender's pool", fetches[0],
    "/api/usage/keys?profile=lend&refresh=auto");
  check("...and drops the own profile's pin before the answer lands",
    usage.pin(), "");
  settle(pending.length - 1, {
    body: doc({
      profile: "lend", pooled: true, owner: "lend", strategy: "rotation",
      keys: [
        { id: "k-9", label: "lender-a", masked: "sk-L…9999", current: true, next: true },
        { id: "k-8", label: "lender-b", masked: "sk-L…8888", current: false, next: false },
      ],
    }),
  });
  await flush();
  check("the block says the pool is borrowed", who.textContent, "Usage · lend · borrowed");
  check("the lender's keys are listed", keysBox.children.length, 2);
  calls.length = 0;
  keysBox.children[1].children[5].click();
  check("a lender key is chosen on the lender's pool",
    calls[0] && calls[0].url, "/api/profiles/lend/keys/strategy");
  check("...and the session this form creates is pinned to it", usage.pin(), "k-8");
  settle(pending.length - 1, {
    body: { profile: "lend", owner: "lend", strategy: "manual", pick: "k-8", keys: 2 },
  });
  await flush();
  form.borrow = undefined;

  /* ---- the strategy select writes the pool the block is showing ---- */
  // Under a borrow the row draws the lender's keys, so the write has to land
  // on the lender's pool too. Addressing the form's own profile saved a
  // strategy the borrowed launch never reads, and the re-read then repainted
  // the pool the row was not showing — the select and the NEXT marker stayed
  // on the old answer (claunch-gxmh1).
  selectorNow = "work:claude";
  form.borrow = { value: "lend", disabled: false };
  usage.startNewUsageRead("lend", false);
  settle(pending.length - 1, {
    body: doc({
      profile: "lend", pooled: true, owner: "lend", strategy: "rotation",
      keys: [
        { id: "k-9", label: "lender-a", masked: "sk-L…9999", current: true, next: true },
        { id: "k-8", label: "lender-b", masked: "sk-L…8888", current: false, next: false },
      ],
    }),
  });
  await flush();
  calls.length = 0;
  fetches.length = 0;
  // Not awaited before the answer: the write is the pending request below.
  const writing = usage.applyNewKeyStrategy(form, "usage-min");
  check("a borrow's strategy write lands on the lender's pool",
    calls[0] && calls[0].url, "/api/profiles/lend/keys/strategy");
  check("...carrying the strategy that was picked",
    calls[0] && JSON.parse(calls[0].opts.body).strategy, "usage-min");
  settle(pending.length - 1, {
    body: { profile: "lend", owner: "lend", strategy: "usage-min", keys: 2 },
  });
  await writing;
  await flush();
  check("...and the block re-reads the lender's pool", fetches[fetches.length - 1],
    "/api/usage/keys?profile=lend&refresh=auto");
  form.borrow = undefined;

  /* ---- a parent's borrow is read only where the child inherits it ---- */
  // borrowInPlay's empty row means "as the parent authenticates" while the
  // row could say anything else. A harness that cannot borrow leaves the
  // selected profile's own auth there (spawn.check also drops the inherited
  // borrow as soon as the profile override changes the harness), so reading
  // the parent's lender spent the block on a pool this child never draws
  // from — the usage block of a codex child said "· borrowed" and listed
  // its parent's pool (claunch-w1cqt).
  selectorNow = "codex";
  parentNow = { name: "borrower", harness: "claude", borrow: "lend" };
  form.borrow = { value: "", disabled: true, _ownAuthOnly: true };
  fetches.length = 0;
  usage.renderNewUsage();
  check("a child that cannot inherit the borrow reads its own profile",
    fetches[fetches.length - 1],
    "/api/usage/keys?profile=codex&refresh=auto");
  settle(pending.length - 1, { body: doc({ profile: "codex" }) });
  await flush();
  check("...and does not call that reading borrowed", who.textContent,
    "Usage · codex");
  // The other fact that empties the row: the spawn policy keeps borrow shut,
  // so the child DOES authenticate as its parent does and the lender's pool
  // is the one the launch spends.
  form.borrow = { value: "", disabled: true };
  fetches.length = 0;
  usage.renderNewUsage();
  check("a borrow the child does inherit still reads the lender",
    fetches[fetches.length - 1], "/api/usage/keys?profile=lend&refresh=auto");
  settle(pending.length - 1, { body: doc({ profile: "lend" }) });
  await flush();
  check("...and still says so", who.textContent, "Usage · lend · borrowed");
  form.borrow = undefined;
  parentNow = null;
  selectorNow = "work:claude";

  /* ---- refresh forces the account reads ---- */
  // Not awaited: the request is issued before the first await inside, which
  // is the whole of what this checks. Awaiting would wait on a promise this
  // stub never settles, and node exits quietly on one of those.
  usage.startNewUsageRead("work", true);
  check("refresh asks the daemon for a manual read",
    fetches[fetches.length - 1], "/api/usage/keys?profile=work&refresh=manual");

  console.log("formusage_check: " + (failures ? `${failures} failing` : "ok"));
  process.exitCode = failures ? 1 : 0;
}

main().catch((e) => { console.error(e); process.exitCode = 1; });
