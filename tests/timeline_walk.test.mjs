/* The arrow walk stays inside 「표시 기간」 (user, th-e526d4 2026-11-15).

   app.js is a classic script that touches the DOM at load, so it cannot be
   imported here: the functions that decide where the walk stops are lifted out
   of its source and run against a fake page state, so the body that runs in
   the browser is the one measured. `selectStop` is not lifted -- the walk's
   decision of *which* stop comes next is what this file pins, and the real one
   only paints it.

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

// `st` is the page's state object: the lifted functions read st.view.from and
// st.layout.decisions, so the fake only has to carry those.
const walk = new Function(`
  let st = null;
  let picked = null;
  ${liftFunction("inRange")}
  ${liftFunction("walkList")}
  ${liftFunction("walkStops")}
  ${liftFunction("stopT")}
  function selectStop(s) { picked = s; }
  ${liftFunction("moveCursor")}
  return {
    set: (v) => { st = v; picked = null; },
    state: () => st,
    picked: () => picked,
    walkStops: (openOnly) => walkStops(openOnly),
    moveCursor: (delta, openOnly) => moveCursor(delta, openOnly),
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
