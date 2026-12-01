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
     Object.assign(ctx, {
       conditional: sessionCacheConditional,
       note: sessionCacheNote,
       apply: sessionCacheApply,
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

const other = makePage([{ name: "a", status: "running" }]);
other.apply({
  changed: { sessions: { rows: [{ name: "z", status: "exited", archived_at: "x" }] } },
  removed: [],
});
check("a row outside the live set is not added by patch",
      other.rows().map((s) => s.name), ["a"]);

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
