/* What a dashboard tab keeps alive, and what it rebuilds every poll.

   Two Firefox profiles of a dashboard left open for a day and for two
   (claunch-1aayg) spent 77% and 88% of the tab's main thread in GC and the
   cycle collector, on a JS heap of 1.18 GB and 3.5 GB. Most of what the
   collector walked was alive, not garbage, and a headless measurement of the
   live page found two shapes behind it:

   - Kept answers that held their whole reply. The text a conditional read
     keeps (batchKeep) was cut out of the socket frame with `raw.slice()`,
     which in V8 and SpiderMonkey alike is a view that keeps the whole frame
     alive. Each kept path held the frame it last changed in -- several MB,
     up to BATCH_KEPT_MAX of them. `detachText` is the copy that lets the
     frame go; the first check holds it to that with the collector itself.

   - "Did it move?" answered by building the answer's text. The sessions
     rail inlined every row's stamp into its signature (6 MB with a thousand
     rows, every poll), and the cflow2 rail stringified its rows to compare
     them (another 6 MB). The rest of this file holds the replacements --
     interned stamp numbers and an allocation-free comparison -- to the same
     answers the strings gave. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const v8 = require("v8");
const vm = require("vm");

const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

let failures = 0;
function check(name, fn) {
  try {
    fn();
    console.log("ok " + name);
  } catch (err) {
    failures += 1;
    console.log("FAIL " + name + "\n  " + (err && err.stack || err));
  }
}

/* ---- 1. a kept answer does not keep its frame ------------------------- */

v8.setFlagsFromString("--expose-gc");
const gc = vm.runInNewContext("gc");

/* controlAnswer as shipped, with what it touches stubbed: it resolves the
   waiter with a `text(path)` that cuts each answer out of the raw frame. */
function answerKit() {
  const scope = { controlWaiting: new Map() };
  const code = [slice("controlAnswer"), slice("detachText"),
    "return { controlAnswer, detachText, controlWaiting };"].join("\n");
  return new Function(...Object.keys(scope), code)(...Object.values(scope));
}

check("a kept answer's text lets the reply frame go", () => {
  const kit = answerKit();
  const kept = [];
  gc(); gc();
  const before = process.memoryUsage().heapUsed;
  // Twenty frames of ~5 MB, each with a 4 kB answer kept from it -- the
  // shape batchKept takes when its paths changed in different frames.
  for (let id = 1; id <= 20; id += 1) {
    const answer = JSON.stringify({ rows: "r".repeat(4000), id });
    let raw = `{"type":"read_result","id":${id},"pad":"${"x".repeat(5e6)}","a":`;
    const start = raw.length;
    raw += answer + "}";
    let got = null;
    kit.controlWaiting.set(id, { resolve: (v) => { got = v; }, timer: null });
    kit.controlAnswer({ id, answers: { "/api/x": JSON.parse(answer) },
      spans: { "/api/x": [start, start + answer.length] } }, raw);
    const text = got.text("/api/x");
    assert.strictEqual(text, answer, "the kept text is the answer's own text");
    kept.push(text);
    raw = null;
  }
  gc(); gc();
  const held = process.memoryUsage().heapUsed - before;
  // 20 x 4 kB of answers is ~0.1 MB; the frames are 100 MB. Anything near
  // the frames' size means a kept slice still points into them.
  assert.ok(held < 20e6, `kept answers retain ${(held / 1e6).toFixed(1)} MB (frames: 100 MB)`);
  assert.strictEqual(kept.length, 20);
});

check("an answer that is most of its frame is kept as it came", () => {
  const kit = answerKit();
  const answer = JSON.stringify({ rows: "r".repeat(100000) });
  const raw = `{"type":"read_result","id":7,"a":${answer}}`;
  const start = raw.indexOf(answer);
  let got = null;
  kit.controlWaiting.set(7, { resolve: (v) => { got = v; }, timer: null });
  kit.controlAnswer({ id: 7, answers: {}, spans: { "/api/x": [start, start + answer.length] } }, raw);
  assert.strictEqual(got.text("/api/x"), answer);
  assert.strictEqual(got.text("/api/none"), null);
});

check("detachText returns the same characters", () => {
  const { detachText } = answerKit();
  for (const s of ["", "short", "x".repeat(15), "x".repeat(16), "한글 ".repeat(40), '{"a":[1,2,"\\u0000"]}'.repeat(3)]) {
    assert.strictEqual(detachText(s), s);
  }
  assert.strictEqual(detachText(null), null);
});

/* ---- 2. the rail's "did it move?" without building its text ----------- */

const { jsonSame } = new Function(slice("jsonSame") + "\nreturn { jsonSame };")();

check("jsonSame agrees with comparing the JSON text", () => {
  const cases = [
    [{}, {}], [[], []], [null, null], [1, 1], ["a", "a"], [true, false],
    [{ a: 1 }, { a: 1 }], [{ a: 1 }, { a: 2 }], [{ a: 1 }, { b: 1 }],
    [{ a: 1 }, { a: 1, b: 2 }], [{ a: 1, b: 2 }, { a: 1 }],
    [[1, 2], [1, 2]], [[1, 2], [2, 1]], [[1], [1, 1]],
    [{ a: [1, { b: "x" }] }, { a: [1, { b: "x" }] }],
    [{ a: [1, { b: "x" }] }, { a: [1, { b: "y" }] }],
    [{ a: null }, { a: {} }], [{ a: [] }, { a: {} }], [{ a: 0 }, { a: "0" }],
    [{ a: 1 }, null], [[], {}],
  ];
  for (const [a, b] of cases) {
    assert.strictEqual(jsonSame(a, b), JSON.stringify(a) === JSON.stringify(b),
      `${JSON.stringify(a)} vs ${JSON.stringify(b)}`);
  }
});

check("jsonSame reads two answers with keys in another order as the same", () => {
  assert.strictEqual(jsonSame({ a: 1, b: { c: 2, d: 3 } }, { b: { d: 3, c: 2 }, a: 1 }), true);
});

/* The cflow2 rail, sliced whole: a repeated answer moves nothing, a changed
   one repaints once, and the revision it publishes (observer.js reads it as
   a change token) moves only on a change. */
function railKit() {
  const scope = {
    answers: [], painted: 0, gated: 0,
    globalThis: {},
  };
  const code = [
    "let cflow2RailCache = {};", "let cflow2RailSig = null;", "let railClockSkew = 0;",
    // The poll now feeds the answer through the ended-row pointer helpers
    // (claunch-dkqvr, raildetail_check): this harness tests the repaint
    // decision, so they are inert here -- no row of these answers is a
    // pointer, and none asks to be read.
    "let cflow2RailRaw = {};",
    "const railDetailTrack = () => 0;",
    "const railDetailRows = (rows) => rows;",
    "const api = async () => { const body = answers.shift(); return { ok: true, json: async () => JSON.parse(body) }; };",
    "const gateFeedPartialNote = () => false;",
    "const railSkewOf = (now, prev) => prev;",
    "const runGateFeed = () => { kit.gated += 1; };",
    "const applyCflow2Badges = () => { kit.painted += 1; };",
    slice("jsonSame"),
    slice("refreshCflow2Rail"),
    "const kit = { refreshCflow2Rail, get sig() { return cflow2RailSig; }, get cache() { return cflow2RailCache; }, painted: 0, gated: 0, answers };",
    "return kit;",
  ].join("\n");
  return new Function("answers", "globalThis", code)(scope.answers, scope.globalThis);
}

(async () => {
  const kit = railKit();
  const a = JSON.stringify({ now: 1, rows: { s1: { run: "r1", gated: false, answers: [] } } });
  const b = JSON.stringify({ now: 2, rows: { s1: { run: "r1", gated: false, answers: [] } } });
  const c = JSON.stringify({ now: 3, rows: { s1: { run: "r1", gated: true, answers: [{ kind: "ask" }] } } });
  kit.answers.push(a, b, c, c);
  try {
    await kit.refreshCflow2Rail();
    assert.strictEqual(kit.painted, 1, "the first answer paints");
    const first = kit.sig;
    assert.ok(first !== null, "the first answer publishes a revision");
    await kit.refreshCflow2Rail();
    assert.strictEqual(kit.painted, 1, "an answer whose rows did not move paints nothing");
    assert.strictEqual(kit.sig, first, "and does not move the revision");
    assert.strictEqual(kit.gated, 2, "the gate feed still runs every poll");
    await kit.refreshCflow2Rail();
    assert.strictEqual(kit.painted, 2, "changed rows paint");
    assert.notStrictEqual(kit.sig, first, "and move the revision");
    assert.strictEqual(kit.cache.s1.gated, true, "the cache holds the newest rows");
    await kit.refreshCflow2Rail();
    assert.strictEqual(kit.painted, 2);
    console.log("ok cflow2 rail repaints only on a change");
  } catch (err) {
    failures += 1;
    console.log("FAIL cflow2 rail repaints only on a change\n  " + err.stack);
  }

  /* ---- 3. the sessions rail's stamp numbers --------------------------- */
  const { sessionStampId } = new Function(slice("sessionStampId") + "\nreturn { sessionStampId };")();
  check("equal stamps share a number, different stamps never do", () => {
    const one = sessionStampId('{"name":"s1","x":1}');
    assert.strictEqual(sessionStampId('{"name":"s1","x":1}'), one);
    const two = sessionStampId('{"name":"s1","x":2}');
    assert.notStrictEqual(two, one);
    // Past the table's bound it is cleared; numbers keep growing, so a stamp
    // seen before the clear cannot collide with a different one after it.
    const seen = new Set([one, two]);
    for (let i = 0; i < 9000; i += 1) {
      const id = sessionStampId("stamp " + i);
      assert.ok(!seen.has(id), "a fresh stamp got a number already used");
      seen.add(id);
    }
    assert.ok(sessionStampId._ids.size <= 8192, "the table stays bounded");
  });
  check("the sessions rail signature carries stamp numbers, not stamp text", () => {
    const body = slice("refreshSessions");
    assert.ok(/stampId\(typeof sessionRowStamp === "function"/.test(body),
      "rowStamp must intern the stamp (sessionStampId) before it goes into the signature");
  });
  check("no rail compares by stringifying its rows", () => {
    for (const name of ["refreshCflow2Rail", "refreshThreadsRail", "refreshPlanRail", "refreshWrapupRail"]) {
      assert.ok(!/const sig = JSON\.stringify\(rows\)/.test(slice(name)), name);
    }
  });

  if (failures) {
    console.log(`heapretain_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("heapretain_check: ok");
})();
