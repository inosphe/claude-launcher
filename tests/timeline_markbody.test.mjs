/* Runs the page's own markBody -- the expression that decides a mark card's
   body line (claunch-d4klf.1 review).

   Why this is its own file rather than an assertion inside
   timeline_spanlabel.test.mjs: markCard builds the whole card and calls
   sessionTools/winBtn, which reach into the DOM, so lifting markCard would
   drag half of app.js with it. The reviewer's suggestion was to pull the one
   expression out into a function and measure that instead -- which is also
   why markBody exists as a named function in app.js at all.

   Why it is worth a test: an earlier version of this fix made the body
   `e.title || e.body` for spans. The card's title line already prints the
   title, so that change dropped the pytest command from every span card --
   4,765 hold rows and 235 wait rows in a 7-day window. Nothing caught it:
   the ledger test asserts the span record, and the spanBand test never
   touches the card. */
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

const { markBody } = new Function(`${lift("markBody")}\nreturn { markBody };`)();

test("a span card keeps its command even though it has a title", () => {
  const e = {
    kind: "span",
    title: "targeted 창 점유",              // the card head already draws this
    body: "pytest tests/test_timeline.py",   // this is what the card must keep
  };
  assert.equal(markBody(e), "pytest tests/test_timeline.py");
});

test("a span without a body still shows something", () => {
  assert.equal(markBody({ kind: "span", title: "targeted 창 대기", body: "" }),
               "targeted 창 대기");
});

test("a landing card is unchanged -- body first, then title", () => {
  assert.equal(markBody({ kind: "landing", title: "착지", body: "PR #12" }),
               "PR #12");
  assert.equal(markBody({ kind: "landing", title: "착지", body: "" }), "착지");
});

test("nothing at all is an empty string, not undefined", () => {
  assert.equal(markBody({ kind: "span" }), "");
});
