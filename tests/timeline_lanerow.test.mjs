/* Runs the page's own laneRowHtml to check a gutter row is built at all.
   app.js is a classic script that touches the DOM at load, so it cannot be
   imported here; laneRowHtml and the three helpers it calls are lifted out of
   its source and executed, so the body that runs in the browser is the one
   measured.

   Why this test exists (claunch-mlarx review, s6535-rev): the row was inlined
   in render(), a deletion there took the `tx` its title line reads, and
   render() threw a ReferenceError on the first row -- the canvas drew no
   lanes. Every test stayed green because the only thing that exercised this
   code was tests/web/timelinecursor_browser.cjs, which test_browser_harness
   skips unless NODE_PATH reaches a Playwright install. This runs in the
   targeted gate, so the regression is caught where the browser harness is
   not. */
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

function liftConst(name) {
  const start = source.indexOf(`const ${name} = `);
  assert.notEqual(start, -1, `${name} is not in app.js`);
  const end = source.indexOf("\n", start);
  return source.slice(start, end);
}

const { laneRowHtml } = new Function(
  `${liftConst("GUTTER")}\n${liftConst("LANE_H")}\n` +
  `${liftFunction("esc")}\n${liftFunction("trunc")}\n` +
  `${liftFunction("fitPx")}\n${liftFunction("laneRowHtml")}\n` +
  "return { laneRowHtml };")();

const lane = (over) => ({
  id: "session:s1", kind: "session", ref: "s1", depth: 0,
  title: "타임라인 세션", sessions: ["s1"], members: [], open: 0, ...over,
});

test("a row is produced for every lane, leader or not", () => {
  // the leader flag is what the old inline code branched on; both branches
  // have to emit a whole row, or the loop stops at the first lane
  for (const isLeader of [false, true]) {
    const html = laneRowHtml(lane(), 40, "", isLeader);
    assert.match(html, /class="lane-row[^"]*"/, `isLeader=${isLeader}`);
    assert.match(html, /class="lane-id"/, `isLeader=${isLeader}`);
    assert.match(html, /class="lane-text"/, `isLeader=${isLeader}`);
    assert.match(html, /<\/g>$/, `isLeader=${isLeader}`);
  }
});

test("a leader lane carries exactly one badge, and the title clears it", () => {
  const html = laneRowHtml(lane(), 40, "", true);
  const badges = html.match(/class="lane-leader"/g) || [];
  assert.equal(badges.length, 1, "the badge used to be pushed twice at one x");
  const badgeX = Number(html.match(/lane-leader" x="([-\d.]+)"/)[1]);
  const textX = Number(html.match(/lane-text" x="([-\d.]+)"/)[1]);
  assert.equal(textX - badgeX, 40, "the title starts past the badge, not on it");
});

test("a plain lane puts its title where the id ends", () => {
  const html = laneRowHtml(lane({ kind: "issue", id: "issue:q1", ref: "q1" }), 40, "", false);
  assert.doesNotMatch(html, /lane-leader/, "no badge on a non-leader lane");
  const idX = Number(html.match(/lane-id" x="([-\d.]+)"/)[1]);
  const textX = Number(html.match(/lane-text" x="([-\d.]+)"/)[1]);
  const tx = idX + Math.min(150, 7 * Math.min(22, "q1".length) + 8);
  assert.equal(textX, tx);
});

test("the selection class reaches the row it belongs to", () => {
  assert.match(laneRowHtml(lane(), 40, " lane-sel", false), /class="lane-row lane-sel/);
  assert.doesNotMatch(laneRowHtml(lane(), 40, "", false), /lane-sel/);
});
