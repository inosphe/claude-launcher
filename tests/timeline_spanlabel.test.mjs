/* Runs the page's own spanBand to check that a grant-less wait which did NOT
   run into the ceiling is drawn with its reason, and that 「포기」 stays the
   timeout row's alone (claunch-d4klf.1).

   Why this file and not a browser harness: the playtime harnesses skip when
   playwright cannot be found (AGENTS.md), and a skipped assertion is no
   defence. spanBand is a pure function that touches no DOM, so it is lifted
   out of app.js and the body that runs in the browser is what is measured.

   Why the ledger test was not enough: it asserted the span's `title`, and
   nothing in the page reads that field. The bug the reviewer found was
   exactly that -- the reason reached the ledger and never the screen. These
   assertions read the markup spanBand returns. */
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

function liftConst(name) {
  const start = source.indexOf(`const ${name} = {`);
  assert.notEqual(start, -1, `${name} is not in app.js`);
  const end = source.indexOf("\n};", start);
  assert.notEqual(end, -1, `${name} does not close`);
  return source.slice(start, end + 3);
}

// spanBand closes over its neighbours the same way the browser sees them.
const { spanBand, endLabel } = new Function(
  `${liftConst("GRANTLESS_END_LABEL")}\n${lift("endLabel")}\n`
  + `${lift("spanMs")}\n${lift("fmtDur")}\n${lift("fmtTime")}\n${lift("esc")}\n`
  + `${lift("spanBand")}\nreturn { spanBand, endLabel };`)();

// A GRANT-LESS wait: it never got the window, so its `end` is a wait reason.
// collect.py marks it `grantless: true`, and that flag is what endLabel reads.
const span = (payload, body) => ({
  key: "win:g1:wait",
  kind: "span",
  source: "window",
  session: "w1",
  t: "2026-11-12T10:00:00Z",
  t_close: "2026-11-12T10:02:00Z",
  state: "done",
  title: "targeted 창 대기",  // what the ledger carries; the page never reads it
  body,
  payload: { phase: "wait", cls: "targeted", grant: "g1", grantless: true, ...payload },
});

// A GRANT-ACQUIRED wait: collect.py emits `phase: "wait"` with `end` set to
// the grant's end reason, and NO `grantless` flag. These outnumber the
// grant-less population by roughly two orders of magnitude in the window
// the collector reads, which is why one missing guard painted raw English
// on nearly every wait band (claunch-d4klf.1 review). No count is pinned
// here: the ledger moves and a number stops reproducing within the hour.
const grantedSpan = (end, body) => ({
  key: "win:g2:wait",
  kind: "span",
  source: "window",
  session: "w1",
  t: "2026-11-12T10:00:00Z",
  t_close: "2026-11-12T10:02:00Z",
  state: "done",
  title: "targeted 창 대기",
  body,
  payload: { phase: "wait", cls: "targeted", grant: "g2", end },
});

const LABEL = body => spanBand(body, 0, 10, 4);

test("a reaped wait is drawn with its reason, not as a give-up", () => {
  const out = LABEL(span({ gave_up: false, end: "reaped" }, "pytest tests/x.py"));
  assert.match(out, /회수됨/, "the tooltip must name the reason");
  assert.doesNotMatch(out, /포기/, "a reaped wait is not a give-up");
  assert.doesNotMatch(out, /span-gave-up/, "the red dashes are timeout's alone");
});

test("a timeout wait is drawn as a give-up", () => {
  const out = LABEL(span({ gave_up: true, end: "timeout" }, "pytest tests/x.py"));
  assert.match(out, /span-gave-up/);
});

test("the reason does not fall back to the raw end for known ones", () => {
  for (const [end, wanted] of [["reaped", "회수됨"], ["disconnected", "연결 끊김"],
                               ["cancelled", "취소됨"]]) {
    const out = LABEL(span({ gave_up: false, end }, "pytest"));
    assert.match(out, new RegExp(wanted), `${end} should read as ${wanted}`);
  }
});

test("an unknown reason is shown as itself rather than swallowed", () => {
  const out = LABEL(span({ gave_up: false, end: "mystery" }, "pytest"));
  assert.match(out, /mystery/);
});

test("a plain wait (no end) says nothing extra", () => {
  const out = LABEL(span({}, "pytest"));
  assert.doesNotMatch(out, /포기|회수됨|연결 끊김|취소됨/);
});

test("a hold band never carries a wait reason", () => {
  const out = spanBand({ ...span({ end: "reaped" }, "pytest"),
                         payload: { phase: "hold", cls: "targeted", end: "reaped" } },
                       0, 10, 4);
  assert.doesNotMatch(out, /회수됨/);
});

// The guard belongs to endLabel, not to each caller (claunch-d4klf.1 review).
// The first version of this fix had it only in spanBand, so the hover -- which
// calls endLabel directly -- printed `· released` on about 97% of the hold
// rows (7-day window, 9,091 of 9,417: measured on window-history.jsonl, which
// keeps 10,000 rows so the window has to be named). A caller that forgets the
// guard is now a no-op instead of a defect.
test("endLabel says nothing for a hold, whatever it ended by", () => {
  for (const end of ["released", "reaped", "human_skip", "human_skip_forced"]) {
    assert.equal(endLabel({ phase: "hold", end }),
                 "", `hold/${end} must draw no reason`);
  }
});

test("the hold guard does not swallow a wait's reason", () => {
  assert.equal(endLabel({ phase: "wait", grantless: true, end: "reaped" }), "회수됨");
  assert.equal(endLabel({ phase: "wait", grantless: true, end: "disconnected" }),
               "연결 끊김");
  assert.equal(endLabel({ grantless: true, end: "reaped" }), "회수됨",
               "a span without a phase is still a wait");
});

// A grant-ACQUIRED wait carries `end` too, but there it is why the hold
// ended -- `released` for ~97% of them. Drawing it puts raw English on
// nearly every wait band, and did: this is the regression the third review
// found, and the reason every payload below must go through the same guard.
test("a grant-acquired wait draws no reason at all", () => {
  for (const end of ["released", "reaped", "human_skip", "human_skip_forced"]) {
    assert.equal(endLabel({ phase: "wait", end }),
                 "", `granted wait/${end} must draw no reason`);
    const out = LABEL(grantedSpan(end, "pytest tests/x.py"));
    assert.doesNotMatch(out, new RegExp(end), `raw ${end} must not reach the band`);
  }
});

test("a grant-acquired wait keeps its command and its plain label", () => {
  const out = LABEL(grantedSpan("released", "pytest tests/x.py"));
  assert.match(out, /pytest tests\/x\.py/, "the body is still the card's job");
  assert.match(out, /targeted 창 대기/, "it is still drawn as an ordinary wait");
  assert.doesNotMatch(out, /span-gave-up/);
});
