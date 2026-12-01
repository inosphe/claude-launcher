/* The session cache is patched from mutation answers and read conditionally
   (claunch-j5agx, the client half of claunch-4kysk's contract).

   Two things the page now assumes, each of which fails quietly:

   - the poll carries `If-None-Match` with the version it holds and treats a
     `304` as "the cache already says this". A page that keeps sending the
     conditional header past the 60-second window, or across a state that
     version does not describe, would show a stale rail with nothing failing.
   - a mutation's answer carries `changed.sessions.rows` and `removed`; the
     four session verbs patch the cache from it and redraw without a poll. A
     patch that ignored `removed` would leave an archived row on the rail
     until the next full read; one that added rows from another state's set
     would put an archived row back into the live one.

   The helpers are read out of the shipped source and evaluated here, so a
   change to them moves this harness with it. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function decl(pattern) {
  const m = src.match(new RegExp(pattern, "m"));
  if (!m) throw new Error(`cannot locate ${pattern}`);
  return m[0] + "\n";
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name}`);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

/* A page-shaped context: the cache, the version globals, and the two functions
   that live outside these helpers (the sort and the category rule). */
function makePage(rows) {
  const ctx = {
    sessionsCache: rows,
    railSortByOrder: (list) => list,
    sessionCategory: (s) => s.status,
  };
  new Function(
    "ctx",
    `let sessionsCache = ctx.sessionsCache;
     let railSortByOrder = (list) => list;
     let sessionCategory = (s) => s.status;
     const SESSION_CACHE_FULL_MS = ${src.match(/const SESSION_CACHE_FULL_MS = [^;]+;/)[0].split("= ")[1]}
     ${decl("let sessionCacheVersion = [^;]+;")}
     ${decl("let sessionCacheVersionAt = [^;]+;")}
     ${decl("let sessionCacheVersionState = [^;]+;")}
     ${slice("sessionCacheConditional")}
     ${slice("sessionCacheNote")}
     ${slice("sessionCacheApply")}
     ${slice("matchesSessionState")}
     ${slice("batchable")}
     Object.assign(ctx, {
       conditional: sessionCacheConditional,
       note: sessionCacheNote,
       apply: sessionCacheApply,
       batchable: batchable,
       matches: matchesSessionState,
       rows: () => sessionsCache,
       version: () => sessionCacheVersion,
       versionState: () => sessionCacheVersionState,
     });`
  )(ctx);
  return ctx;
}

const respWith = (etag) => ({ headers: { get: (k) => (k === "ETag" ? etag : null) } });

/* ---- the conditional header ------------------------------------------- */
const fresh = makePage([]);
check("no version held: the read is full", fresh.conditional("current"), null);
fresh.note(respWith('"abc"'), "current");
check("a fresh version is sent back", fresh.conditional("current"), '"abc"');
check("another state's read is full",
      fresh.conditional("all"), null);
const past = Date.now() + 60 * 1000;
check("past the window the read is full",
      fresh.conditional("current", past), null);
check("just inside the window it is still conditional",
      fresh.conditional("current", Date.now() + 59 * 1000), '"abc"');
fresh.note(respWith(null), "current");
check("an answer without a version clears it", fresh.conditional("current"), null);

/* A batched answer has no header bag at all (batchResponse). It says nothing
   about the collection's version, so it must leave the held one alone --
   otherwise every batch poll from another filter state wipes it. */
const batched = makePage([]);
batched.note(respWith('"kept"'), "current");
batched.note({ batched: true, json: async () => ({}) }, "current");
check("a batched answer leaves the version alone",
      batched.conditional("current"), '"kept"');

/* ---- the conditional read stays off the batch connection --------------- */
/* A batch request carries no per-path headers and its answer no headers, so
   the version would never reach the server: the poll must go over HTTP. */
check("a read with headers is not batched",
      fresh.batchable("/api/sessions?view=rail&state=current",
                      { headers: { "If-None-Match": '"abc"' } }), false);
check("a plain read is still batched",
      fresh.batchable("/api/sessions?view=rail&state=current", {}), true);
check("the poll names its header",
      /readOpts\.headers = \{ "If-None-Match": conditional \}/.test(src), true);

/* ---- the patch --------------------------------------------------------- */
const page = makePage([
  { name: "a", status: "running" },
  { name: "b", status: "running" },
]);
const applied = page.apply({
  changed: { sessions: { version: '"v2"', rows: [
    { name: "a", status: "exited", held_at: "now" },
  ] } },
  removed: ["b"],
});
check("the patch applies", applied, true);
check("the changed row is the daemon's final state",
      page.rows().find((s) => s.name === "a"),
      { name: "a", status: "exited", held_at: "now" });
check("a removed row leaves the cache",
      page.rows().map((s) => s.name), ["a"]);
check("the version it carried is held", page.version(), '"v2"');
check("the held version belongs to the live state", page.versionState(), "current");

const noop = makePage([{ name: "a", status: "running" }]);
check("an answer without the envelope applies nothing",
      noop.apply({ killed: [] }), false);
check("a no-op answer still holds its version",
      (noop.apply({ changed: { sessions: { version: '"v3"', rows: [] } },
                    removed: [] }), noop.version()), '"v3"');

/* The contract's idempotent case (rev 2 item 4): the version is the
   collection's own bytes hashed, so an answer carrying the version already
   held is a repeat and moves nothing. */
const repeat = makePage([{ name: "a", status: "running" }]);
check("the first answer applies",
      repeat.apply({ changed: { sessions: { version: '"v4"', rows: [
        { name: "a", status: "exited" } ] } }, removed: [] }), true);
check("the same version again applies nothing",
      repeat.apply({ changed: { sessions: { version: '"v4"', rows: [
        { name: "a", status: "running" } ] } }, removed: [] }), false);
check("and the cache did not move back",
      repeat.rows().find((s) => s.name === "a").status, "exited");

const other = makePage([{ name: "a", status: "running" }]);
other.apply({
  changed: { sessions: { rows: [{ name: "z", status: "exited", archived_at: "x" }] } },
  removed: [],
});
check("a row outside the live set is not added by patch",
      other.rows().map((s) => s.name), ["a"]);

/* ---- the two copies of "is this row in the set" agree ------------------- */
/* The poll keeps its own copy because harnesses evaluate it alone (see the
   comment at the definition in app.js); this is what keeps the copies from
   drifting. The rule is taken out of the shipped source as written. */
function pollRule(state) {
  const start = src.indexOf("const matchesPollState = (session) => {");
  if (start < 0) throw new Error("cannot locate matchesPollState");
  const end = src.indexOf("\n  };", start) + 4;
  return new Function("state", "sessionCategory",
    `${src.slice(start, end)}\nreturn matchesPollState;`)(
      state, (s) => s.status);
}
{
  const samples = [
    { name: "run", status: "running" },
    { name: "dead", status: "exited" },
    { name: "old", status: "exited", archived_at: "x" },
    { name: "held", status: "exited", held_at: "x" },
  ];
  const patchRule = makePage([]).matches;
  let disagreements = 0;
  for (const state of ["all", "active", "current", "running", "exited"]) {
    const poll = pollRule(state);
    for (const row of samples) {
      if (poll(row) !== patchRule(row, state)) disagreements++;
    }
  }
  check("the poll and the patch apply one rule", disagreements, 0);
}

/* ---- through the real batch decision ----------------------------------- */
/* batchable alone says "not batched"; this runs the shipped queue that the
   decision actually happens in (batchQueue), with its flush stubbed out, and
   asks what it does with each request. */
function makeQueue() {
  const ctx = {};
  new Function("ctx", `
    let batchPending = null;
    const BATCH_WINDOW_MS = 40;
    const setTimeout = () => {};
    const batchFlush = () => {};
    ${slice("batchable")}
    ${slice("batchQueue")}
    Object.assign(ctx, {
      enqueue: (path, opts) => batchQueue(path, opts),
      open: () => batchPending !== null,
    });`)(ctx);
  return ctx;
}
{
  const q = makeQueue();
  const rail = "/api/sessions?view=rail&state=current";
  check("the queue refuses a read carrying headers",
        q.enqueue(rail, { headers: { "If-None-Match": '"e1"' } }), null);
  check("and opens nothing for it", q.open(), false);
  const queued = q.enqueue(rail, {});
  check("a plain read is queued", queued !== null && typeof queued.then === "function", true);
  check("and the queue is open", q.open(), true);
}
check("an unbatched read reaches apiFetch with its opts",
      /budgeted\(\(\) => apiFetch\(path, opts\)\)/.test(src), true);

/* ---- the poll wires it ------------------------------------------------- */
check("the poll asks conditionally when it has a version",
      /sessionCacheConditional\(state\)/.test(src), true);
check("the poll sends it as If-None-Match",
      /"If-None-Match": conditional/.test(src), true);
check("a 304 skips the body and the cache", /resp\.status === 304\) return;/.test(src), true);
check("a 200 stores the answer's version",
      /sessionCacheNote\(resp, state\)/.test(src), true);
check("a tab coming back makes the next read full",
      /sessionCacheVersion = null;/.test(src), true);

/* ---- the four verbs patch instead of polling --------------------------- */
for (const fn of ["killSession", "pauseSession", "holdSession", "archiveSession"]) {
  const body = slice(fn);
  check(`${fn} patches the cache from its answer`,
        /sessionCacheApply\(info\)/.test(body), true);
  check(`${fn} does not merge the envelope into the row`,
        /delete f\.changed; delete f\.removed;/.test(body), true);
}
check("kill redraws from the patched cache", /cached: patched/.test(slice("killSession")), true);
check("pause redraws from the patched cache", /cached: patched/.test(slice("pauseSession")), true);
check("hold redraws from the patched cache", /cached: patched/.test(slice("holdSession")), true);
check("archive redraws from the patched cache", /cached: patched/.test(slice("archiveSession")), true);

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("sessionscache: ok");
