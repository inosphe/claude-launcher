/* The rail's three card densities, its per-role colours, and the child stack.

   The rail is read as a list of many sessions at once — that is what the
   dashboard is for — so a row is drawn at one of three densities (app.js
   railCardMode, the row's `data-rail-mode`):

     min      one line: the dot, the name, the role. Reviewer and oneshot
              rows: a fleet holds many of them and their cards differ only
              in the name.
     compact  the name line, the briefing one-line, the status-check
              chips, and the reader's own note when the session has one.
              Every other row.
     expanded every line, plus the briefing card. The session the reader is
              on — the terminal on screen, the detail panel's subject, or a
              pinned one.

   What has to hold here:

   * the density a session gets follows from state the rail already has
     (currentName / sessName / the pin list / the role), and the role is read
     the way the row draws it — the record's field, else the first mesh
     membership's label;
   * an unknown role gets no colour class at all: a colour is a claim about
     what the session is, and an unrecognised role has nothing to claim;
   * the density is part of the height model's key, so a card that opens at
     `expanded` is measured under a key of its own instead of inheriting the
     `compact` height — that is what keeps the virtual scrollbar from
     drifting when the reader picks a card;
   * the stylesheet hides the dense lines per density with `display: none`,
     and draws a child row as a card with no guide line down its edge.

   The real functions from app.js build the rows, against a stub DOM. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const css = fs.readFileSync(path.join(STATIC, "style.css"), "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}
const rolesConst = src.match(/^const RAIL_ROLE_FAMILIES = new Map\(\);[\s\S]*?^}$/m);
if (!rolesConst) throw new Error("cannot locate RAIL_ROLE_FAMILIES in app.js");
const minConst = src.match(/^const RAIL_MIN_CARD_FAMILIES = .+$/m);
if (!minConst) throw new Error("cannot locate RAIL_MIN_CARD_FAMILIES in app.js");

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}
function ok(what, cond, detail) {
  if (!cond) { console.error(`FAIL ${what}${detail ? "\n  " + detail : ""}`); failures++; }
}

/* ---- the density decision ---------------------------------------------- */
const ctx = {};
new Function("exports",
  rolesConst[0] + "\n" + minConst[0] + "\n"
  + "let meshes = [];\n"
  + "function sessMeshes(name) { return meshes[name] || []; }\n"
  + "let currentName = null, sessName = null, pins = [];\n"
  + "function isSessionPinned(name) { return pins.includes(name); }\n"
  + slice("railRoleFamily") + slice("railSessionRole") + slice("railCardMode")
  + `
exports.family = railRoleFamily;
exports.role = railSessionRole;
exports.mode = railCardMode;
exports.set = (v) => {
  if ("current" in v) currentName = v.current;
  if ("detail" in v) sessName = v.detail;
  if ("pins" in v) pins = v.pins;
  if ("meshes" in v) meshes = v.meshes;
};
exports.mode = railCardMode;
`)(ctx);

/* ---- role families ------------------------------------------------------
   The packaged vocabulary (daemon/mesh_roles.py) and its aliases, both of
   which reach the rail: a membership carries the resolved label, and a
   record's own `role` field may still hold whatever the caller typed. */
for (const [role, family] of [
  ["leader", "leader"], ["mod", "leader"], ["pm", "leader"],
  ["operator", "operator"], ["op", "operator"],
  ["worker", "worker"], ["coder4", ""], ["dev", "worker"],
  ["reviewer", "reviewer"], ["qa", "reviewer"], ["critic", "reviewer"],
  ["oneshot", "oneshot"], ["analyst", "oneshot"],
  ["specialist", "specialist"], ["free-role", "free"], ["no-role", "free"],
  ["", ""], ["something-else", ""],
]) {
  check(`the ${role || "(blank)"} role reads as family ${family || "(none)"}`,
        ctx.family(role), family);
}

/* A case the alias table does not have must not be guessed at: `coder4` is a
   HANDLE-shaped label a mesh can carry, not one of worker's aliases, so it
   gets no family and keeps a neutral pill. */
check("an unrecognised role gets no colour", ctx.family("coder4"), "");

/* ---- the role the row draws --------------------------------------------
   The record's field first, then the first mesh's label — the same
   precedence the row's pill uses. */
ctx.set({ meshes: { s1: [{ mesh: "m", label: "reviewer" }] } });
check("a record with no role reads its first membership",
      ctx.role({ name: "s1" }), "reviewer");
check("a record's own role wins over the membership",
      ctx.role({ name: "s1", role: "worker" }), "worker");
check("a session in no mesh and with no role reads empty",
      ctx.role({ name: "nobody" }), "");

/* ---- which density ----------------------------------------------------- */
ctx.set({ current: null, detail: null, pins: [],
          meshes: { r2: [{ mesh: "m", label: "reviewer" }] } });
check("a plain worker is a compact card",
      ctx.mode({ name: "w1", role: "worker" }), "compact");
check("a reviewer is a one-line card",
      ctx.mode({ name: "r1", role: "reviewer" }), "min");
check("a oneshot child is a one-line card",
      ctx.mode({ name: "o1", role: "oneshot" }), "min");
check("a reviewer read off a membership is a one-line card too",
      ctx.mode({ name: "r2" }), "min");

ctx.set({ current: "r1" });
check("the session on screen is expanded whatever its role",
      ctx.mode({ name: "r1", role: "reviewer" }), "expanded");
ctx.set({ current: null, detail: "w1" });
check("the detail panel's subject is expanded",
      ctx.mode({ name: "w1", role: "worker" }), "expanded");
ctx.set({ current: null, detail: null, pins: ["w2"] });
check("a pinned session is expanded",
      ctx.mode({ name: "w2", role: "worker" }), "expanded");
check("and pinning one session does not expand its neighbour",
      ctx.mode({ name: "w3", role: "worker" }), "compact");
ctx.set({ pins: [] });

/* Selecting a child collapses its parent above it. Keep the child at its
   screen position and measure both new heights before the next rail pass. */
{
  const density = {};
  new Function("exports", `
    let currentName = "child", sessionsCache = [{name: "parent"}, {name: "child"}];
    const list = { scrollTop: 300, clientHeight: 500,
      getBoundingClientRect: () => ({top: 0}),
      querySelectorAll: () => cards };
    const cards = [
      {dataset: {name: "parent", railMode: "expanded"}},
      {dataset: {name: "child", railMode: "compact"}},
    ];
    const height = (card) => card.dataset.railMode === "expanded" ? 240 : 80;
    cards[0].getBoundingClientRect = () => ({top: 200 - list.scrollTop, height: height(cards[0])});
    cards[1].getBoundingClientRect = () => ({top: 200 + height(cards[0]) - list.scrollTop, height: height(cards[1])});
    function $(id) { return list; }
    function railCardMode(rec) { return rec.name === currentName ? "expanded" : "compact"; }
    let measured = [];
    function railMeasureRows() { measured = cards.map(height); }
    ${slice("railTakeAnchor")}
    ${slice("railAgreed")}
    ${slice("railRestoreAnchor")}
    ${slice("syncRailDensity")}
    exports.run = () => { const before = cards[1].getBoundingClientRect().top;
      syncRailDensity(); return {before, after: cards[1].getBoundingClientRect().top,
        top: list.scrollTop, measured}; };
  `.replace('function railTakeAnchor(', 'const RAIL_ANCHOR_CARDS = 8; function railTakeAnchor('))(density);
  const result = density.run();
  check("selecting a child preserves its screen position", result.after, result.before);
  check("the new density heights are measured", result.measured, [80, 240]);
}

/* The selected row can be below the eight general-purpose anchors. Rows
   above the old parent must not outvote the child the reader just clicked. */
{
  const density = {};
  new Function("exports", `
    let currentName = "child";
    const names = [...Array(8)].map((_, i) => "earlier" + i).concat(["parent", "child"]);
    const sessionsCache = names.map(name => ({name}));
    const cards = names.map(name => ({dataset: {name, railMode: name === "parent" ? "expanded" : "compact"}}));
    const height = card => card.dataset.railMode === "expanded" ? 200 : 40;
    const list = {scrollTop: 400, clientHeight: 800, getBoundingClientRect: () => ({top: 0}),
      querySelectorAll: () => cards};
    cards.forEach((card, index) => card.getBoundingClientRect = () => ({
      top: 400 + cards.slice(0, index).reduce((sum, row) => sum + height(row), 0) - list.scrollTop,
      height: height(card),
    }));
    function $(id) { return list; }
    function railCardMode(rec) { return rec.name === currentName ? "expanded" : "compact"; }
    ${slice("railTakeAnchor")}
    ${slice("railAgreed")}
    ${slice("railRestoreAnchor")}
    ${slice("syncRailDensity")}
    exports.run = () => { const before = cards[9].getBoundingClientRect().top;
      syncRailDensity(); return {before, after: cards[9].getBoundingClientRect().top}; };
  `.replace('function railTakeAnchor(', 'const RAIL_ANCHOR_CARDS = 8; function railTakeAnchor('))(density);
  const result = density.run();
  check("a visible selected child beyond eight anchors stays in place", result.after, result.before);
}

/* ---- the height model keys the density ---------------------------------
   Without this a card opened at `expanded` is planned with the `compact`
   height it was measured at, and every offset below it is wrong by the
   difference until something else remeasures it. */
const keyCtx = {};
new Function("exports",
  slice("railRowMode") + "\n" + slice("railRowKey")
  + "\nexports.key = railRowKey;")(keyCtx);
const key = keyCtx.key;
ok("a compact row's key and an expanded row's key differ",
   key({ type: "session", session: { name: "s1" }, mode: "compact" })
   !== key({ type: "session", session: { name: "s1" }, mode: "expanded" }),
   key({ type: "session", session: { name: "s1" }, mode: "compact" }));
check("a row with no mode keyed as a compact card, which is what it draws",
      key({ type: "session", session: { name: "s1" } }),
      key({ type: "session", session: { name: "s1" }, mode: "compact" }));
check("two sessions at one density keep separate keys",
      key({ type: "session", session: { name: "a" }, mode: "min" }),
      "s:a@min");

/* And the ESTIMATE a not-yet-measured row is planned with is sampled per
   density. One mean over every card would plan a rail of one-line reviewers
   as though each were a compact card — the scrollbar would be several times
   the fleet's height and every reveal would land in the wrong place. */
const estCtx = {};
new Function("exports", "document",
  "const RAIL_ROW_EST_PX = 64;"
  + "\nconst RAIL_ESTIMATE_SAMPLE = 32;"
  + "\nconst railRowPx = new Map();"
  + "\nconst railSeen = { rows: 0, px: 0, closed: false };"
  + "\nconst railSeenKeys = new Set();"
  + "\nconst railSeenByMode = new Map();"
  + slice("railSeenFor") + slice("railEstimatePx") + slice("railRowMode")
  + slice("railRowKey") + slice("railRowPxOf") + slice("railMeasureRows")
  + `
exports.api = { railEstimatePx, railRowPxOf, railMeasureRows, railSeen,
                railSeenFor, railRowKey };`)(estCtx, { createElement: () => ({}) });
const est = estCtx.api;

const measure = (rows) => est.railMeasureRows({
  querySelectorAll: (sel) => (sel === "li[data-name]" ? rows : []),
});
const drawn = (name, mode, px) => ({
  dataset: { name, railMode: mode },
  getBoundingClientRect: () => ({ height: px }),
});

check("with nothing measured, every density is planned at the stylesheet's figure",
      [est.railEstimatePx("compact"), est.railEstimatePx("min"),
       est.railEstimatePx("expanded")], [64, 64, 64]);

measure(Array.from({ length: 8 }, (_, i) => drawn(`c${i}`, "compact", 120)));
measure(Array.from({ length: 8 }, (_, i) => drawn(`m${i}`, "min", 30)));
measure(Array.from({ length: 8 }, (_, i) => drawn(`e${i}`, "expanded", 400)));

check("each density's estimate is its own rows' mean",
      [est.railEstimatePx("compact"), est.railEstimatePx("min"),
       est.railEstimatePx("expanded")], [120, 30, 400]);
check("an unmeasured one-line row is planned one line tall, not a card tall",
      est.railRowPxOf({ type: "session", session: { name: "new" }, mode: "min" }), 30);
check("an unmeasured compact row is planned at the compact mean",
      est.railRowPxOf({ type: "session", session: { name: "new" }, mode: "compact" }), 120);
check("an unmeasured expanded row is planned at the expanded mean",
      est.railRowPxOf({ type: "session", session: { name: "new" }, mode: "expanded" }), 400);
check("a row that says no density is planned as the compact card it draws",
      est.railRowPxOf({ type: "session", session: { name: "new" } }), 120);

/* ---- the stylesheet ---------------------------------------------------- */
const plain = css.replace(/\/\*[\s\S]*?\*\//g, "");
function rule(sel) {
  const m = plain.match(new RegExp(
    sel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\s*\\{([^}]*)\\}"));
  return m ? m[1] : "";
}

/* Every dense line is hidden on a one-line card, and the ones that remain
   are the name line and the role. Nothing is left unbuilt in the DOM — the
   same row becomes an expanded card when the reader picks it, and rebuilding
   the rail to reveal a line would lose focus, hover and the scroll position
   for a card already in hand. */
for (const line of [".rail-cwd", ".rail-ctx-line", ".rail-usage-cost",
                    ".rail-tps-line", ".rail-usage-line", ".rail-seen",
                    ".rail-life", ".rail-brief", ".rail-note", ".rail-beads",
                    ".rail-status-checks", ".rail-commits", ".rail-actions",
                    ".sess-brief", ".meta"]) {
  const body = plain.match(new RegExp(
    `#session-list li\\[data-rail-mode="min"\\][^{]*\\${line}[^{]*\\{([^}]*)\\}`));
  ok(`a one-line card does not draw ${line}`,
     body && /display:\s*none/.test(body[1]),
     body ? body[1].trim() : "no rule");
}

/* The compact card keeps the one-line summary AND the status-check chips, and
   drops the rest of the detail lines. The two halves of that sentence are one
   decision: the chips say what the agent reported about its own work, which
   the name and the dot cannot, so hiding them would make them a reason to
   expand a row; the actions offer the reader things to DO, and a row of
   buttons under every name is paid for by every row on the rail. */
for (const line of [".rail-cwd", ".rail-ctx-line", ".rail-seen", ".sess-brief"]) {
  const body = plain.match(new RegExp(
    `#session-list li\\[data-rail-mode="compact"\\][^{]*\\${line}[^{]*\\{([^}]*)\\}`));
  ok(`a compact card does not draw ${line}`,
     body && /display:\s*none/.test(body[1]),
     body ? body[1].trim() : "no rule");
}
ok("a compact card keeps the briefing one-line — it is the card's summary",
   !/#session-list li\[data-rail-mode="compact"\][^{]*\.rail-brief[^{]*\{/.test(plain),
   "a rule hides .rail-brief on a compact card");
/* The reader's own note survives the compact card (claunch-5b12o, operator
   request). It is the one line on the row the person wrote, and the compact
   density is what every row the reader is not on wears — hiding it there hid
   the reader's words from the rail the note exists to annotate. Written the
   same shape as the chips' defence below: the line is drawn because NO rule
   hides it, so a later `display: none` added for the compact density fails
   here rather than quietly taking the note back off the default card. The
   one-line (min) card keeps its own hidden list, note included. */
const compactNote = plain.match(
  /#session-list li\[data-rail-mode="compact"\][^{]*\.rail-note[^{]*\{([^}]*)\}/);
ok("a compact card keeps the reader's note — no rule hides it",
   !compactNote || !/display:\s*none/.test(compactNote[1]),
   compactNote ? compactNote[1].trim() : "no rule");
ok("...while the one-line card still draws none of it",
   !!plain.match(/#session-list li\[data-rail-mode="min"\][^{]*\.rail-note[^{]*\{([^}]*)\}/)
     && /display:\s*none/.test(plain.match(
       /#session-list li\[data-rail-mode="min"\][^{]*\.rail-note[^{]*\{([^}]*)\}/)[1]),
   "the min card's .rail-note rule is gone");

/* A compact card draws no buttons line at all (claunch-5b12o.1, operator
   request: "collapsed 상태에서는 📌 버튼및 '+' 버튼 미노출"). The spawn `+`
   and the 📌 pin were the named exceptions the collapsed card carried
   (claunch-g6ecv); the operator withdrew them, so the box is hidden whole
   and a control added to it later is invisible on the compact card without
   anyone having to decide about it. */
const compactBox = plain.match(
  /#session-list li\[data-rail-mode="compact"\]\s*\.rail-actions\s*\{([^}]*)\}/);
ok("a compact card hides the whole actions line",
   !!compactBox && /display:\s*none/.test(compactBox[1]),
   compactBox ? compactBox[1].trim() : "no compact .rail-actions rule");
ok("...and the spawn+pin exclusion it replaces is gone",
   !/#session-list li\[data-rail-mode="compact"\][^{]*\.rail-actions\s*>\s*:not\(/.test(plain),
   "the compact actions-box exclusion rule came back");
ok("...and the empty-box :has() guard went with it",
   !/#session-list li\[data-rail-mode="compact"\][^{]*\.rail-actions:not\(:has\(/.test(plain),
   "the :has() guard on the compact actions box came back");
ok("the one-line card still hides its actions line",
   /#session-list li\[data-rail-mode="min"\][^{]*\.rail-actions[^{]*\{[^}]*display:\s*none/.test(plain),
   "the min card stopped hiding .rail-actions");
/* Written the same shape as the `.rail-quiet` defence below: the chips are
   drawn because NO rule hides them, so a later `display: none` added for the
   compact density fails here rather than quietly taking them off the default
   card that most of the fleet wears. */
const compactChecks = plain.match(
  /#session-list li\[data-rail-mode="compact"\][^{]*\.rail-status-checks[^{]*\{([^}]*)\}/);
ok("a compact card keeps the status-check chips — no rule hides them",
   !compactChecks || !/display:\s*none/.test(compactChecks[1]),
   compactChecks ? compactChecks[1].trim() : "no rule");

/* The chips and the bead counts are labels on a card: a border and a tint
   set them apart from the briefing line. A card rule that strips either
   leaves bare coloured text that reads as part of that line (claunch-9txuo). */
const cardLabelRules = [...plain.matchAll(/([^{}]+)\{([^{}]*)\}/g)].filter(([, selectors]) =>
  /\.sess-card|data-rail-mode/.test(selectors)
  && /\.rail-status-check\b(?!s)|\.rail-beads-(left|n)\b/.test(selectors));
ok("a card keeps the label border and tint on status checks and bead counts",
   !cardLabelRules.some(([, , body]) =>
     /border:\s*0|border:\s*none|background:\s*transparent/.test(body)),
   cardLabelRules.map(([s, , b]) => `${s.trim()} { ${b.trim()} }`).join("\n") || "no card rule");
const beadLabel = plain.match(
  /#session-list :is\(\.rail-beads-left, \.rail-beads-n\)\s*\{([^}]*)\}/);
ok("each bead count is drawn as a label (border, tint)",
   !!beadLabel && /border:\s*1px solid/.test(beadLabel[1]) && /background:/.test(beadLabel[1]),
   beadLabel ? beadLabel[1].trim() : "no bead count label rule");

/* Each set is one grouped label (claunch-yhk8r): the segments touch (no
   column gap), share a border (each segment after the first pulls back 1px)
   and only the group's ends are rounded. A gap or a per-segment radius
   coming back splits the group into separate pills again. */
const ruleBody = (re) => {
  const m = plain.match(re);
  return m ? m[1] : null;
};
const groups = [
  ["status checks on a row", /#session-list \.rail-status-checks\s*\{([^}]*)\}/,
   /:is\(\.rail-status-checks, \.shadow-checks\) > \.rail-status-check/],
  ["status checks on a card", /#session-list li\.sess-card \.rail-status-checks\s*\{([^}]*)\}/, null],
  ["status checks on a remote card", /\.shadow-checks\s*\{([^}]*)\}/, null],
  ["bead counts", /#session-list \.rail-beads-count\s*\{([^}]*)\}/,
   /#session-list \.rail-beads-count > /],
];
for (const [name, boxRe, segPrefix] of groups) {
  const box = ruleBody(boxRe);
  ok(`${name}: the segments touch (no column gap)`,
     box !== null && /gap:\s*(0|\S+\s+0)\s*(;|$)/.test(box),
     box === null ? "no rule" : box.trim());
  if (!segPrefix) continue;
  const p = segPrefix.source;
  const seg = (tail) => ruleBody(new RegExp(p + tail + "\\s*\\{([^}]*)\\}"));
  const next = seg(String.raw`\*?\s*\+\s*(?:\.rail-status-check|\*)`);
  ok(`${name}: neighbours share a border (margin-left: -1px)`,
     next !== null && /margin-left:\s*-1px/.test(next), next === null ? "no rule" : next.trim());
  const first = seg(":first-child"), last = seg(":last-child");
  ok(`${name}: only the group's ends are rounded`,
     first !== null && /border-radius:\s*8px 0 0 8px/.test(first)
       && last !== null && /border-radius:\s*0 8px 8px 0/.test(last),
     `first: ${first && first.trim()} / last: ${last && last.trim()}`);
}
const segRadius = ruleBody(/:is\(\.rail-status-checks, \.shadow-checks\) > \.rail-status-check\s*\{([^}]*)\}/);
ok("a status check inside the group has square inner corners",
   segRadius !== null && /border-radius:\s*0\s*(;|$)/.test(segRadius),
   segRadius === null ? "no rule" : segRadius.trim());
ok("a bead count inside the group has square inner corners",
   !!beadLabel && /border-radius:\s*0\s*(;|$)/.test(beadLabel[1]),
   beadLabel ? beadLabel[1].trim() : "no rule");

/* A run that wants the reader's keyboard survives every density: hiding it
   on the short cards is how a gated session goes unnoticed. */
for (const mode of ["min", "compact"]) for (const badge of ["sess-cflow", "sess-cflow2"]) {
  const rules = [...plain.matchAll(/([^{}]+)\{([^{}]*)\}/g)];
  ok(`${mode} cards keep every ${badge} state visible`,
     !rules.some(([, selectors, body]) => selectors.includes(`data-rail-mode="${mode}"`)
       && selectors.includes(`.${badge}`) && /display:\s*none/.test(body)),
     "workflow state must not be hidden by card density");
}

/* The same defence, for the line that says why a session is silent. A short
   card may drop what a reader can infer from the name and the dot; it may
   not drop the fault `!`, a delivery hold or a message still waiting to be
   typed in. docs/session-faults.md promises the fault pill on the rail, and
   the compact density is the default for every row the reader is not on --
   so a rule that hides `.rail-quiet` outright takes those three off the
   rail for most of the fleet. Measured before this check existed: the fault
   pill went from 17px to 0px on a compact row.

   The exception is expressed with `:has()`, and only for the three alerting
   pills: keep-alive and reminder-off are decisions that want nothing from
   the reader and may be dropped. Checking the selector rather than a
   rendering keeps this a node check; railcards_browser.cjs measures the
   painted height. */
const ALERTING = ["quiet-fault", "quiet-hold", "quiet-waiting"];
for (const mode of ["min", "compact"]) {
  const hide = plain.match(new RegExp(
    `#session-list li\\[data-rail-mode="${mode}"\\][^{]*\\.rail-quiet([^{]*)\\{([^}]*)\\}`));
  ok(`a ${mode} card's rule for .rail-quiet is conditional`,
     hide && /:not\(:has\(/.test(hide[1]),
     hide ? `.rail-quiet${hide[1]}`.slice(0, 90) : "no rule for .rail-quiet");
  const guard = hide ? hide[1] : "";
  for (const pill of ALERTING) {
    ok(`...and it spares .${pill}`,
       guard.includes(`.${pill}`),
       `.rail-quiet${guard}`.slice(0, 90));
  }
  ok(`...while the decided flags may still be dropped on a ${mode} card`,
     !guard.includes("quiet-keepalive") && !guard.includes("quiet-remind"),
     `.rail-quiet${guard}`.slice(0, 90));
}

/* The rail has no row fold any more: the toggle's rule is gone with it. */
check("the briefing toggle has no rule on the rail",
      rule("#session-list .sess-brief-toggle"), "");

/* ---- the child hierarchy ----------------------------------------------
   The card's own margin supplies nesting; the depth shade marks that edge. */
const child = rule("#session-list li.child");
ok("a child shares the root card surface", !/background:|box-shadow:/.test(child));
ok("the tick that hangs it off its parent is still drawn",
   /content:\s*"└"/.test(rule("#session-list li.child::before")));
/* A child row that `⇱ card` just landed on still has to show the mark.

   The child card, its `:hover` tint and its `.active` tint all carry the
   same specificity as `.goto-flash` on the same element (0,2,1), so the
   winner among them is decided by DECLARATION ORDER alone — not by
   `li.child` sitting higher up the file. That was measured the hard way:
   a rule placed after `li.child` but before `:hover`/`.active` still lost
   to both, and since `revealSessionCard` is the thing that draws the flash
   (on `⇱ card`, on a boot landing, on a band click) and in all of those the
   row it marks becomes `.active`, the mark was missing on the ordinary path
   while a harness flashing an inactive child saw it fine.

   So this check pins the order that the cascade actually reads: the child's
   flash rule must come after `.active`, and it must name the
   `:hover`/`.active` combinations so no state can slip past it. Order is
   the whole mechanism here; a rule that exists but sits one tint too early
   is the defect this catches. railcards_browser.cjs measures the painted
   colour on a child that is also active. */
{
  const activeAt = plain.indexOf("#session-list li.child.active");
  const hoverAt = plain.indexOf("#session-list li.child:hover");
  const flashAt = plain.lastIndexOf("#session-list li.child.goto-flash");
  ok("the child's hover and active tints are declared",
     hoverAt >= 0 && activeAt >= 0, `hover ${hoverAt}, active ${activeAt}`);
  ok("...and the child's flash is declared after BOTH of them",
     flashAt > activeAt && flashAt > hoverAt,
     `flash ${flashAt}, hover ${hoverAt}, active ${activeAt}`);
  const childFlash = plain.match(
    /#session-list li\.child\.goto-flash[\s\S]{0,200}?\{([^}]*)\}/);
  ok("...naming the :hover and .active combinations so no tint outranks it",
     !!childFlash && /\.child\.goto-flash:hover/.test(plain)
       && /\.child\.goto-flash\.active/.test(plain),
     "the selector list does not cover the states the flash overlaps");
  ok("...that paints the same background as the root row's flash",
     childFlash && /background:\s*#1b2a44/.test(childFlash[1]),
     childFlash ? childFlash[1].trim().slice(0, 80) : "no rule");
  ok("...and the same ring",
     childFlash && /box-shadow:\s*inset 0 0 0 1px #1f6feb/.test(childFlash[1]),
     childFlash ? childFlash[1].trim().slice(0, 80) : "no rule");
}
/* The depth shade marks the child's leading edge on its own
   (claunch-zijwn.1): no guide line is drawn over it. */
ok("a child row draws no guide line down its edge",
   !/li\.child::after/.test(plain), rule("#session-list li.child::after").trim().slice(0, 80));

/* ---- the role pills ----------------------------------------------------
   One colour per family, and only the colours change: the pill's size, floor
   and ellipsis stay the shared rule, or a coloured pill would measure
   differently from a plain one and the rail's line budget would depend on
   which role happened to be in view. */
for (const family of ["leader", "operator", "worker", "reviewer", "oneshot",
                      "specialist", "free"]) {
  const body = rule(`#session-list .mesh-role.role-${family}`);
  ok(`the ${family} role has a colour of its own`, /color:/.test(body),
     body.trim() || "no rule");
  ok(`...that does not resize the pill (${family})`,
     !/padding:|font-size:|min-width:/.test(body), body.trim());
}
{
  const colours = ["leader", "operator", "worker", "reviewer", "oneshot",
                   "specialist", "free"]
    .map((f) => (rule(`#session-list .mesh-role.role-${f}`).match(/color:\s*([^;]+)/) || [])[1]);
  ok("no two families share a text colour",
     colours.every(Boolean) && new Set(colours).size === colours.length,
     colours.join(" | "));
}

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("railcardmode_check: ok");
