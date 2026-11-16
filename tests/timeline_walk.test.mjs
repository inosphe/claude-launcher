/* The arrow walk stays inside 「표시 기간」 (user, th-e526d4 2026-11-15).

   app.js is a classic script that touches the DOM at load, so it cannot be
   imported here: the functions that decide where the walk stops are lifted out
   of its source and run against a fake page state, so the body that runs in
   the browser is the one measured. `selectStop` and the canvas click's own
   write path (`pickOnCanvas`) are lifted with it -- both move `st.selected`,
   and that is what a walk's next move is measured against, so a fake of either
   one measures a page the browser does not run.

   Why this test exists: the browser harness that measures the same rules
   (tests/web/timelinecursor_browser.cjs) sits behind test_browser_harness,
   which skips unless NODE_PATH reaches a Playwright install. This runs in the
   targeted gate. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const SRC = new URL(
  "../src/claude_launcher/web/static/timeline/app.js", import.meta.url);
const source = readFileSync(SRC, "utf8");

function liftFunction(name) {
  const start = source.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `${name} is not in app.js`);
  let depth = 0;
  for (let i = source.indexOf("{", start); i < source.length; i += 1) {
    if (source[i] === "{") depth += 1;
    else if (source[i] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error(`${name} does not close`);
}

/* The walk's rules are `const` objects (th-352803), not functions, so they are
   lifted separately: a value the walk reads must be the one app.js ships. */
function liftConst(name) {
  const head = `const ${name} = `;
  const start = source.indexOf(head);
  assert.notEqual(start, -1, `${name} is not a const in app.js`);
  let depth = 0;
  let quote = null;
  let line = false;
  for (let i = start + head.length; i < source.length; i += 1) {
    const c = source[i];
    const n = source[i + 1];
    if (line) { if (c === "\n") line = false; continue; }
    if (quote) { if (c === "\\") i += 1; else if (c === quote) quote = null; continue; }
    if (c === "/" && n === "/") { line = true; i += 1; continue; }
    if (c === '"' || c === "'" || c === "`") { quote = c; continue; }
    if (c === "{" || c === "[") depth += 1;
    else if (c === "}" || c === "]") depth -= 1;
    else if (c === ";" && depth === 0) return source.slice(start, i + 1);
  }
  throw new Error(`${name} does not close`);
}

// `st` is the page's state object: the lifted functions read st.view.from and
// st.layout.decisions, so the fake only has to carry those. A fake without
// `view.bands` is the page before claunch-rtkda: the walk falls back to time.
//
// `selectStop` is lifted, not faked (2026-11-16, reviewer): the real one moves
// `st.selected`, and that is exactly what made the anchor drift. A fake that
// only recorded the pick measured a page the browser never runs.
const walk = new Function(`
  let st = null;
  let picked = null;
  ${liftConst("WALK")}
  ${liftConst("WALK_FAR")}
  ${liftFunction("inRange")}
  ${liftFunction("walkList")}
  ${liftFunction("walkLanes")}
  ${liftFunction("walkAnchor")}
  ${liftFunction("catGap")}
  ${liftFunction("walkDistances")}
  ${liftFunction("walkKey")}
  ${liftFunction("cmpWalk")}
  ${liftFunction("walkStops")}
  ${liftFunction("moveCursor")}
  ${liftFunction("selectStop")}
  ${liftFunction("pickOnCanvas")}
  function renderPanel() {   // the real one paints; this one records the pick
    const d = st.layout.decisions.find((x) => x.key === st.selected);
    picked = st.selBacklog ? { k: "backlog" } : (d ? { k: "dec", d } : null);
  }
  function render() {}
  function saveCursor() {}
  function revealSelected() {}
  return {
    set: (v) => { st = v; picked = null; },
    state: () => st,
    picked: () => picked,
    walkStops: (openOnly) => walkStops(openOnly),
    moveCursor: (delta, openOnly) => moveCursor(delta, openOnly),
    select: (s) => selectStop(s),   // a pick made through selectStop
    click: (g) => pickOnCanvas(g),  // the canvas click's own write path
    rules: () => WALK,
    distances: () => walkDistances(),
    anchor: () => walkAnchor(),
  };
`)();

const NOW = "2026-11-15T12:00:00Z";
const FROM = "2026-11-14T12:00:00Z";           // 24 hours back
const at = (hoursAgo) => new Date(Date.parse(NOW) - hoursAgo * 3600e3).toISOString();
const dec = (key, hoursAgo, over = {}) => ({
  key, t: at(hoursAgo), state: "open", lane: `session:${key}`, tier: 1, ignored: false, ...over,
});
// two days back: before the range
const OLD = dec("old:48h", 48);
const OLD2 = dec("old2:50h", 50);

function page(decisions, view = {}) {
  walk.set({
    view: { from: FROM, now: NOW, ...view },
    layout: { decisions, open: decisions.filter((d) => d.state === "open") },
    selected: null, selectedLane: null, selBacklog: false, hidden: false, cursorIdx: 0,
  });
  return walk;
}

test("the walk's stops are the range's decisions plus one block before it", () => {
  const p = page([OLD, OLD2, dec("mid:90m", 1.5), dec("new:10m", 1 / 6)]);
  const stops = p.walkStops(false);
  assert.equal(stops[0].k, "backlog", "one stop stands for everything before the range");
  assert.deepEqual(stops.slice(1).map((s) => s.d.key), ["mid:90m", "new:10m"]);
  const wait = p.walkStops(true);
  assert.deepEqual(wait.map((s) => s.k), ["backlog", "dec", "dec"]);
});

test("a decision before the range is never a stop of its own", () => {
  const p = page([OLD, dec("mid:90m", 1.5)]);
  const stops = p.walkStops(false);
  assert.equal(stops.filter((s) => s.k === "dec").length, 1);
  assert.equal(p.state().layout.decisions.length, 2, "both are still on the canvas");
});

test("← from the oldest decision in the range lands on the block, and stays", () => {
  const p = page([OLD, dec("mid:90m", 1.5), dec("new:10m", 1 / 6)]);
  p.state().selected = "mid:90m";
  p.moveCursor(-1, false);
  assert.equal(p.picked().k, "backlog");
  // the block is the first stop: another ← holds still instead of wrapping
  p.state().selBacklog = true;
  p.state().selected = null;
  walk.set(p.state());
  p.moveCursor(-1, false);
  assert.equal(p.picked(), null, "the walk ends here instead of wrapping around");
});

test("→ from the newest decision in the range holds still (no wrap)", () => {
  const p = page([OLD, dec("mid:90m", 1.5), dec("new:10m", 1 / 6)]);
  p.state().selected = "new:10m";
  p.moveCursor(1, false);
  assert.equal(p.picked(), null, "the last stop does not lead back to the first");
});

test("→ from the block goes to the first decision inside the range", () => {
  const p = page([OLD, OLD2, dec("mid:90m", 1.5), dec("new:10m", 1 / 6)]);
  p.state().selBacklog = true;
  p.moveCursor(1, false);
  assert.equal(p.picked().k, "dec");
  assert.equal(p.picked().d.key, "mid:90m");
});

test("a decision picked before the range walks as the block's position", () => {
  // gotoDecision can put the selection on an old decision; → must leave the
  // range-going block for the first decision inside the range, not step from
  // one out-of-range decision to the next
  const p = page([OLD, OLD2, dec("mid:90m", 1.5), dec("new:10m", 1 / 6)]);
  p.state().selected = "old2:50h";
  p.moveCursor(1, false);
  assert.equal(p.picked().k, "dec");
  assert.equal(p.picked().d.key, "mid:90m");
});

test("the waiting walk leaves ignored decisions out; the full walk keeps them", () => {
  const decisions = [OLD, dec("mid:90m", 1.5, { ignored: true }), dec("new:10m", 1 / 6)];
  const p = page(decisions);
  assert.deepEqual(p.walkStops(true).slice(1).map((s) => s.d.key), ["new:10m"]);
  assert.deepEqual(p.walkStops(false).slice(1).map((s) => s.d.key), ["mid:90m", "new:10m"]);
  p.state().selected = "mid:90m";
  p.moveCursor(1, true);
  assert.equal(p.picked().d.key, "new:10m", "Shift+→ steps over the ignored one");
});

test("an ignored decision before the range is not a reason for the block", () => {
  const p = page([dec("old:48h", 48, { ignored: true }), dec("new:10m", 1 / 6)]);
  assert.equal(p.walkStops(true)[0].k, "dec", "nothing waits before the range but an ignored one");
  assert.equal(p.walkStops(false)[0].k, "backlog", "the full walk still shows it there");
});

test("the entry edge and the far edge are the same rule for both walks", () => {
  const p = page([dec("mid:90m", 1.5), dec("new:10m", 1 / 6)]);
  p.state().selected = "mid:90m";
  p.moveCursor(-1, false);
  assert.equal(p.picked(), null, "no block exists, so ← at the first decision holds still");
});

/* Where the block is drawn (claunch-ue1q6.3.2). `mainPositions` is lifted the
   same way, with the layout constants read out of the source, so a value that
   moves in app.js moves this measurement with it. */
const numConst = (name) => {
  const m = source.match(new RegExp(`const ${name} = ([0-9.]+);`));
  assert.ok(m, `${name} is not a numeric constant in app.js`);
  return m[1];
};

const mainLine = new Function(`
  let st = null;
  const GUTTER = ${numConst("GUTTER")};
  const BACKLOG_W = ${numConst("BACKLOG_W")};
  const DELTA = ${numConst("DELTA")};
  const BUNDLE_MAX = ${numConst("BUNDLE_MAX")};
  ${liftFunction("xOf")}
  ${liftFunction("mainPositions")}
  return { set: (v) => { st = v; }, positions: () => mainPositions(), GUTTER, BACKLOG_W };
`)();

test("the backlog block sits in the gutter, clear of the range's first decisions", () => {
  mainLine.set({
    view: { from: FROM, now: NOW },
    layout: { decisions: [OLD, OLD2, dec("mid:90m", 1.5), dec("new:10m", 1 / 6)] },
    t0: Date.parse(FROM), t1: Date.parse(NOW), width: 1200, expanded: new Set(),
  });
  const pos = mainLine.positions();
  const block = pos.find((p) => p.kind === "backlog");
  assert.ok(block, "something waits before the range, so the block is drawn");
  assert.ok(block.x + block.w <= mainLine.GUTTER,
    `the block ends inside the gutter (right ${block.x + block.w} vs axis ${mainLine.GUTTER})`);
  const inRange = pos.filter((p) => p.kind === "one" || p.kind === "bundle");
  assert.ok(inRange.length >= 2, "both decisions inside the range are drawn");
  assert.ok(inRange.every((p) => p.x >= mainLine.GUTTER),
    "the range itself still starts at the axis's left edge");
  const covered = inRange.filter((p) => p.x < block.x + block.w
    && p.x + (p.kind === "bundle" ? p.w : 8) > block.x);
  assert.deepEqual(covered.map((p) => p.id || p.d.key), [],
    "no decision inside the range is drawn under the block");
});

/* ---------- the tier walk (user, th-352803 2026-11-16) ----------
   The order inside the range is the distance from one anchor lane, one group
   per distance value. These cases build a page with lanes, because the walk
   reads `view.bands` (spawn_parent, category_path) and `layout.rows` (the
   display row it breaks ties with). */

const dOn = (lane, key, hoursAgo, over = {}) => ({
  key, t: at(hoursAgo), state: "open", lane, tier: 1, ignored: false, ...over,
});

/* `groups` is a list of lane lists (one per band), in display order; the row
   order the walk reads is that same order. */
function tierPage(decisions, groups, { selected = null, selectedLane = null } = {}) {
  const rows = [];
  const bands = [];
  let y = 0;
  for (const g of groups) {
    bands.push({ name: "band", lanes: g });
    rows.push({ type: "band", y, band: { name: "band", lanes: g } });
    y += 1;
    for (const l of g) { rows.push({ type: "lane", y, lane: l }); y += 1; }
  }
  walk.set({
    view: { from: FROM, now: NOW, version: 1, bands },
    layout: { decisions, open: decisions.filter((d) => d.state === "open"), rows, laneY: {}, total: y },
    selected, selectedLane, selBacklog: false, hidden: false, cursorIdx: 0,
  });
  return walk;
}
const lane = (id, spawn = null, path = ["x"]) => ({ id, spawn_parent: spawn, category_path: path });

test("the walk's rules are the values the user picked", () => {
  const r = walk.rules();
  assert.equal(r.metric, "session+cat");
  assert.equal(r.catStep, 1);
  assert.equal(r.group, "ring");
  assert.deepEqual(r.inner, ["row", "time"]);
});

test("the walk goes by distance from the selection, not by time", () => {
  // time order would be b(oldest), z, p, a(newest); distance says a, p, b, z
  const p = tierPage(
    [dOn("session:a", "a", 0.1), dOn("session:p", "p", 1),
     dOn("session:z", "z", 1.5), dOn("session:b", "b", 2)],
    [[lane("session:a", "session:p"), lane("session:p"), lane("session:b", "session:p"), lane("session:z")]],
    { selected: "a" });
  assert.equal(p.distances()["session:a"], 0);
  assert.equal(p.distances()["session:p"], 1);
  assert.equal(p.distances()["session:b"], 2);
  assert.deepEqual(p.walkStops(false).map((s) => s.d.key), ["a", "p", "b", "z"]);
});

test("a parent in another band is still one step away", () => {
  // the lane ordering drops spawn edges across bands; the distance keeps them
  const p = tierPage(
    [dOn("session:a", "a", 0.1), dOn("session:p", "p", 1), dOn("session:b", "b", 2)],
    [[lane("session:a", "session:p")], [lane("session:p"), lane("session:b", "session:p")]],
    { selected: "a" });
  assert.deepEqual(p.walkStops(false).map((s) => s.d.key), ["a", "p", "b"]);
});

test("a category step counts in the distance and settles a tie", () => {
  // b is a spawn sibling two steps away plus two category steps;
  // q and r share no spawn path with the anchor and differ only by category
  const p = tierPage(
    [dOn("session:a", "a", 0.1), dOn("session:p", "p", 1), dOn("session:b", "b", 2),
     dOn("session:r", "r", 3), dOn("session:q", "q", 4)],
    [[lane("session:a", "session:p", ["x", "y"]), lane("session:p", null, ["x", "y"]),
      lane("session:b", "session:p", ["x", "z"]), lane("session:q", null, ["x", "y"]),
      lane("session:r", null, ["x", "w"])]],
    { selected: "a" });
  const d = p.distances();
  assert.equal(d["session:b"], 4, "two spawn steps plus two category steps");
  assert.ok(d["session:q"] < d["session:r"], "same category as the anchor sits nearer");
  assert.deepEqual(p.walkStops(false).map((s) => s.d.key), ["a", "p", "b", "q", "r"],
    "r is older than q, and the distance still puts it last");
});

test("inside one distance the display row decides, then time", () => {
  // both children are one step away; c2's decision is older, c1 sits higher
  const p = tierPage(
    [dOn("session:c1", "c1", 1), dOn("session:c2", "c2", 2), dOn("session:a", "a", 0.1)],
    [[lane("session:a", null), lane("session:c1", "session:a"), lane("session:c2", "session:a")]],
    { selected: "a" });
  assert.equal(p.distances()["session:c1"], 1);
  assert.equal(p.distances()["session:c2"], 1);
  assert.deepEqual(p.walkStops(false).map((s) => s.d.key), ["a", "c1", "c2"]);
});

test("without the lane fields the walk is the time order it had before", () => {
  // a daemon that does not send spawn_parent/category_path yet
  const p = tierPage(
    [dOn("session:a", "a", 0.1), dOn("session:p", "p", 1), dOn("session:b", "b", 2)],
    [[{ id: "session:a" }, { id: "session:p" }, { id: "session:b" }]],
    { selected: "a" });
  assert.equal(p.distances(), null);
  assert.deepEqual(p.walkStops(false).map((s) => s.d.key), ["b", "p", "a"]);
});

test("the arrow moves along the distance order", () => {
  const p = tierPage(
    [dOn("session:a", "a", 0.1), dOn("session:p", "p", 1), dOn("session:b", "b", 2)],
    [[lane("session:a", "session:p"), lane("session:p"), lane("session:b", "session:p")]],
    { selected: "a" });
  p.moveCursor(1, false);
  assert.equal(p.picked().d.key, "p", "next is the parent, not the oldest decision");
});

test("the anchor is the first stop, so ← holds still", () => {
  const p = tierPage(
    [dOn("session:a", "a", 0.1), dOn("session:p", "p", 1), dOn("session:b", "b", 2)],
    [[lane("session:a", "session:p"), lane("session:p"), lane("session:b", "session:p")]],
    { selected: "a" });
  p.moveCursor(-1, false);
  assert.equal(p.picked(), null, "nothing sits before the anchor's own group");
});

/* The anchor must hold for a whole walk (reviewer, 2026-11-16). The real
   selectStop moves st.selected, and the anchor used to be read back from it:
   every move re-measured from the item it had just landed on, so the cursor
   ping-ponged between two lanes and never reached the far ones. */
test("two moves in a row keep the anchor of the walk's first move", () => {
  // g - p - a, one decision each: from a the order is a, p, g
  const p = tierPage(
    [dOn("session:a", "a", 0.1), dOn("session:p", "p", 1), dOn("session:g", "g", 2)],
    [[lane("session:g"), lane("session:p", "session:g"), lane("session:a", "session:p")]],
    { selected: "a" });
  assert.equal(p.anchor(), "session:a");
  p.moveCursor(1, false);
  assert.equal(p.picked().d.key, "p");
  assert.equal(p.state().walkAnchorLane, "session:a", "the move itself does not re-anchor");
  p.moveCursor(1, false);
  assert.equal(p.picked().d.key, "g", "the second move goes on, it does not turn back");
  assert.equal(p.state().walkAnchorLane, "session:a");
});

test("every stop of the walk is reachable, and the far end holds", () => {
  // root with two children: the whole walk is root -> x -> y
  const p = tierPage(
    [dOn("session:root", "kroot", 0.1), dOn("session:x", "kx", 1),
     dOn("session:y", "ky", 2)],
    [[lane("session:root"), lane("session:x", "session:root"),
      lane("session:y", "session:root")]],
    { selected: "kroot" });
  const seen = new Set();
  for (let i = 0; i < 20; i += 1) {
    seen.add(p.state().selected);
    p.moveCursor(1, false);
  }
  assert.deepEqual([...seen].sort(), ["kroot", "kx", "ky"],
    "20 presses visit every stop instead of circling between two of them");
  assert.equal(p.state().selected, "ky", "the walk ends at its last stop");
});

test("a pick made outside the arrows re-anchors the next walk", () => {
  const p = tierPage(
    [dOn("session:g", "g", 2), dOn("session:p", "p", 1), dOn("session:a", "a", 0.1)],
    [[lane("session:g"), lane("session:p", "session:g"), lane("session:a", "session:p")]],
    { selected: "a" });
  p.moveCursor(1, false);
  assert.equal(p.state().walkAnchorLane, "session:a", "the walk pinned its anchor");
  // a click on another decision is not a walk move
  p.select({ k: "dec", d: p.state().layout.decisions.find((d) => d.key === "g") });
  assert.equal(p.state().walkAnchorLane, null, "the pin is dropped");
  assert.equal(p.anchor(), "session:g", "the next walk measures from the pick");
  p.moveCursor(1, false);
  assert.equal(p.picked().d.key, "p", "and its order is measured from there");
});

/* A canvas click does not go through `selectStop`: the handler writes the
   selection straight into the state (reviewer, 2026-11-16). The pin has to be
   dropped there too, or the walk keeps measuring from an item the reader has
   clicked away from -- from the clicked sibling the next move did nothing at
   all, because the stale anchor put it at the end of the walk. */
test("a click on the canvas re-anchors the next walk", () => {
  const p = tierPage(
    [dOn("session:g", "g", 2), dOn("session:p", "p", 1), dOn("session:a", "a", 0.1)],
    [[lane("session:g"), lane("session:p", "session:g"), lane("session:a", "session:p")]],
    { selected: "a" });
  p.moveCursor(1, false);                       // pins session:a, lands on p
  assert.equal(p.picked().d.key, "p");
  assert.equal(p.state().walkAnchorLane, "session:a");
  p.click({ dataset: { dec: "g" } });           // the handler's own write path
  assert.equal(p.state().selected, "g", "the click lands on what was clicked");
  assert.equal(p.state().walkAnchorLane, null, "and it drops the walk's pin");
  assert.equal(p.anchor(), "session:g", "the next walk measures from the click");
  p.moveCursor(1, false);
  assert.equal(p.picked().d.key, "p",
    "→ from the clicked g goes on to p; from the stale anchor it held still");
});
