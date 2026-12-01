/* Ended rows arrive as pointers, and the page reads the whole row once
   (claunch-dkqvr).

   The rail's poll sends an ended session's line as four words -- scope,
   status, session_status, session_category -- because those 226 rows were
   91.6% of a 1.34 MB answer polled every couple of seconds. Everything the
   page draws from such a row is read on demand (`?names=`, batched) and
   merged back into the cache before any painter runs.

   What this pins is the cache's contract, because the failure mode is a
   request per poll: a row is asked for once per stub, a failed read is not
   retried until the stub changes, and the detail is dropped the moment the
   row is no longer a pointer (the session came back, or its gate closed and
   the row left the answer). */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

const start = src.indexOf("const RAIL_DETAIL_BATCH = 25;");
const end = src.indexOf("/* Which WF_GLYPH shape a v2 run wears.");
if (start < 0 || end <= start) throw new Error("cannot locate the rail detail block");
const code = src.slice(start, end);

/* ---- the page's stubs -------------------------------------------------- */
let calls = [];
let next = () => ({ ok: true, body: { rows: {} } });
const api = async (p) => {
  calls.push(p);
  const r = next(p);
  return { ok: r.ok, status: r.ok ? 200 : 400, json: async () => r.body };
};
let badges = 0;
const applyCflow2Badges = () => { badges += 1; };
let feeds = 0;
const runGateFeed = () => { feeds += 1; };

const ctx = {};
new Function(
  "exports", "api", "applyCflow2Badges", "runGateFeed", "cflow2RailCache",
  code + "\nObject.assign(exports, {railRowIsPointer, railStubSame, "
       + "railDetailTrack, railDetailRows, railDetailFetch, cflow2RailFull, "
       + "setCache: (v) => { cflow2RailCache = v; }});"
)(ctx, api, applyCflow2Badges, runGateFeed, {});

/* ---- fixtures ---------------------------------------------------------- */
const stub = (extra = {}) => ({
  scope: "s1", status: "waiting_approval",
  session_status: "exited", session_category: "killed", ...extra,
});
const whole = (extra = {}) => ({
  ...stub(), cwd: "/repo/a", run: "r1", workflow: "improv-worker-v2",
  owed: ["ask: a"], optional: [], gated: true, blocking: true,
  answers: [{ kind: "ask", prompt: "may I?" }], ...extra,
});
const flush = () => new Promise((r) => setTimeout(r, 0));

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

(async () => {
  /* ---- what counts as a pointer ---------------------------------------- */
  check("a four-word row is a pointer", ctx.railRowIsPointer(stub()));
  check("a whole ended row is not", !ctx.railRowIsPointer(whole()));
  check("a live row is not", !ctx.railRowIsPointer({ ...whole(), session_status: "busy" }));
  check("nothing is not", !ctx.railRowIsPointer(null));
  check("the same stub matches", ctx.railStubSame(stub(), stub()));
  check("a moved status is a different row",
        !ctx.railStubSame(stub(), stub({ status: "done" })));

  /* ---- a row already read comes back whole ------------------------------ */
  {
    ctx.cflow2RailFull.set("s1", { stub: stub(), row: whole() });
    const rows = { s1: stub(), live: { ...whole(), session_status: "busy" } };
    check("nothing left to read", ctx.railDetailTrack(rows) === 0);
    const drawn = ctx.railDetailRows(rows);
    check("the whole row is put back", drawn.s1 === ctx.cflow2RailFull.get("s1").row);
    check("the answer itself is untouched", ctx.railRowIsPointer(rows.s1));
    check("a live row is left alone", drawn.live.answers.length === 1);
  }

  /* ---- a changed stub asks again --------------------------------------- */
  {
    const rows = { s1: stub({ status: "done" }) };
    check("a moved stub is owed a read", ctx.railDetailTrack(rows) === 1);
    const drawn = ctx.railDetailRows(rows);
    check("the stale row is not drawn", drawn.s1.status === "done"
          && drawn.s1.owed === undefined);
  }

  /* ---- a failed read is not retried for the same stub ------------------- */
  {
    ctx.cflow2RailFull.set("s1", { stub: stub(), row: null });
    const rows = { s1: stub() };
    check("a failed read is answered (with nothing)",
          ctx.railDetailTrack(rows) === 0);
    check("and the row stays a pointer", ctx.railRowIsPointer(rows.s1));
  }

  /* ---- the detail is dropped when the row stops being a pointer --------- */
  {
    ctx.cflow2RailFull.set("s1", { stub: stub(), row: whole() });
    const rows = { s1: whole({ session_status: "busy" }) };
    check("a session back alive keeps no detail", ctx.railDetailTrack(rows) === 0
          && !ctx.cflow2RailFull.has("s1"));
    ctx.cflow2RailFull.set("s2", { stub: stub(), row: whole() });
    check("a row that left the answer keeps no detail",
          ctx.railDetailTrack({}) === 0 && !ctx.cflow2RailFull.has("s2"));
  }

  /* ---- one read per row per stub, batched ------------------------------- */
  {
    calls = [];
    ctx.cflow2RailFull.clear();
    const rows = {};
    for (let i = 0; i < 30; i += 1) rows[`s${i}`] = stub({ scope: `s${i}` });
    ctx.setCache(rows);
    next = () => {
      const body = { rows: {} };
      for (const name of Object.keys(rows)) body.rows[name] = whole({ scope: rows[name].scope });
      return { ok: true, body };
    };
    await ctx.railDetailFetch(rows);
    check("thirty pointers are read in two batches", calls.length === 2, calls.length);
    check("the batch is a names= read",
          calls[0].startsWith("/api/cflow2/rail?names="), calls[0]);
    check("every row came back whole",
          ctx.railDetailTrack(rows) === 0
          && Object.keys(ctx.railDetailRows(rows)).every(
            (n) => ctx.railDetailRows(rows)[n].owed !== undefined));
    check("the repaint ran once", badges === 1 && feeds === 1, [badges, feeds]);
    // The next poll: the same stubs, so nothing is asked for. The cache is
    // the poll's own answer, which is what the cleanup rule reads.
    calls = [];
    const again = {};
    for (let i = 0; i < 30; i += 1) again[`s${i}`] = stub({ scope: `s${i}` });
    ctx.setCache(again);
    await ctx.railDetailFetch(again);
    check("an unchanged poll asks nothing", calls.length === 0, calls.length);
  }

  /* ---- a failed batch is remembered, not retried ------------------------ */
  {
    calls = [];
    ctx.cflow2RailFull.clear();
    next = () => ({ ok: false, body: {} });
    const first = { s1: stub() };
    ctx.setCache(first);
    await ctx.railDetailFetch(first);
    check("one failed read", calls.length === 1);
    const second = { s1: stub() };
    ctx.setCache(second);
    await ctx.railDetailFetch(second);
    check("and it is not asked again", calls.length === 1, calls.length);
    const third = { s1: stub({ status: "done" }) };
    ctx.setCache(third);
    await ctx.railDetailFetch(third);
    check("until the stub changes", calls.length === 2, calls.length);
  }

  console.log(failures ? `\n${failures} failure(s)` : "all rail detail checks passed");
  process.exit(failures ? 1 : 0);
})().catch((err) => { console.error(err); process.exit(1); });
