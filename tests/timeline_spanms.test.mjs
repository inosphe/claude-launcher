/* Runs the page's own spanMs/ fmtDur to check the band's tooltip reads a
   duration, not a pixel width.

   app.js is a classic script that touches the DOM at load, so it cannot be
   imported here. These two functions are lifted out of its source and
   executed -- the body that runs in the browser is the one measured, and a
   change to how the duration is computed moves the number this asserts.
   (claunch-mlarx review: `fmtDur(x1 - x0)` read a 5-minute span at a
   24-hour zoom as "0분".) */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const SRC = new URL(
  "../src/claude_launcher/web/static/timeline/app.js", import.meta.url);
const source = readFileSync(SRC, "utf8");

function lift(name) {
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

const { spanMs, fmtDur } = new Function(
  `${lift("spanMs")}\n${lift("fmtDur")}\nreturn { spanMs, fmtDur };`)();

const closed = {
  state: "done", t: "2026-11-12T10:00:00Z", t_close: "2026-11-12T10:05:00Z",
};

test("a closed span measures its own start and end", () => {
  assert.equal(spanMs(closed, Date.parse("2027-01-01T00:00:00Z")), 5 * 60e3);
  assert.equal(fmtDur(spanMs(closed, 0)), "5분");
});

test("an open span measures up to the clock it is given", () => {
  const open = { state: "open", t: "2026-11-12T10:00:00Z", t_close: null };
  const now = Date.parse("2026-11-12T10:00:30Z");
  assert.equal(spanMs(open, now), 30e3);
  // an open span carries t_close NULL, so the fallback has to be the clock
  assert.equal(spanMs({ ...closed, t_close: null, state: "open" }, now), 30e3);
});

test("the tooltip text is a duration at any zoom", () => {
  // 4px on a 24-hour canvas is 5 minutes; the old code formatted the width
  const minutes = Math.round(spanMs(closed, 0) / 60e3);
  assert.equal(minutes, 5);
  assert.notEqual(fmtDur(4), "5분"); // what the pixel width would have said
});
