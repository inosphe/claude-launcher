/* The reads that happen together go out on one connection.

   A browser holds a small number of connections to one server — Firefox's
   default is six — and a request in flight owns one for its whole life. The
   dashboard's tick asked for nine paths at once, which took all six, and a
   WebSocket needs a connection of its own: its handshake sat in the queue,
   was never sent, and the terminal never came up. The daemon saw nothing to
   refuse, which is why every record it kept read as calm
   (claunch-restart-disconnect-banner-12p2).

   What is held here is the part that must not become a scheduler. Batching
   is a matter of transport: it notices that several callers asked in the
   same turn and gives them one request. It never decides when anything is
   read, so a caller on a slower period is simply absent from the batches it
   skips — that property is the first check below.

   The rest are the ways this could quietly cost a reader something it had
   before: a write must never be folded in, one read must not pay for a batch
   it does not need, a failed path must not take the others down, and a
   daemon too old to know the route must still be usable.

   Since claunch-riq5 the page prefers a control WebSocket for these reads
   and falls back to `POST /api/batch` when it is not up. This file drives
   the fallback: `controlRead` is stubbed as permanently down, so every check
   below is the shape the page takes against an old daemon, a refused
   upgrade, or a socket that has just died. The socket path itself is
   controlsocket_check.js. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

/* The deadline `api` puts on a request, read off the shipped constant: the
   check that a request nobody answers still settles must fail when the page
   stops bounding its reads at all, and it moves with the value the page uses
   rather than with a number retyped here. */
const API_TIMEOUT = src.match(/const API_TIMEOUT_MS = (\d+);/);
if (!API_TIMEOUT) throw new Error("cannot locate API_TIMEOUT_MS");
const ACTION_TIMEOUT = src.match(/const API_ACTION_TIMEOUT_MS = (\d+);/);
if (!ACTION_TIMEOUT) throw new Error("cannot locate API_ACTION_TIMEOUT_MS");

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

/* ---- the harness ------------------------------------------------------- */
/* `api` is sliced in whole, so the batching decision under test is the one
   the page actually makes. fetch is a stub that records every request. */
function build(handler, extra = {}) {
  const calls = [];
  const scope = Object.assign({
    calls,
    setTimeout,
    clearTimeout,
    AbortController: typeof AbortController === "function" ? AbortController : undefined,
    url: (p) => p,
    relogin: async () => false,
    showAuth: () => { scope.authShown = true; },
    fetch: async (u, opts = {}) => {
      calls.push({ url: u, method: (opts.method || "GET").toUpperCase(), opts });
      return handler(u, opts, calls.length);
    },
  }, extra);
  const code = [
    `const API_TIMEOUT_MS = ${API_TIMEOUT[1]};`,
    `const API_ACTION_TIMEOUT_MS = ${ACTION_TIMEOUT[1]};`,
    slice("api"),
    slice("apiFetch"),
    slice("budgeted"),
    slice("batchResponse"),
    slice("headerBag"),
    slice("notModifiedResponse"),
    slice("batchResponses"),
    slice("batchKeptResponse"),
    slice("batchKeep"),
    "const BATCH_KEPT_MAX = 64;",
    "const batchKept = new Map();",
    slice("batchable"),
    slice("batchQueue"),
    slice("batchFlush"),
    slice("flushReads"),
    slice("urgentReadable"),
    slice("urgentRead"),
    "let openingReadDepth = 0;",
    "const ACTED_READ_MS = 300;",
    "let actedUntil = 0;",
    slice("noteActed"),
    // The control socket is down for every check in this file, which is what
    // makes them the HTTP fallback's tests: the reads below are the ones the
    // page issues when the socket it prefers is not available.
    "const controlRead = () => Promise.reject(new Error('control socket down'));",
    "const BATCH_MAX = 24;",
    "const BATCH_WINDOW_MS = 0;",   // the harness drives the flush by hand
    "const HTTP_BUDGET = 4;",
    "let httpInFlight = 0;",
    "const httpWaiting = [];",
    "let batchPending = null;",
    "return { api, batchable, batchFlush };",
  ].join("\n");
  const make = new Function(
    "url", "fetch", "relogin", "showAuth", "setTimeout", "clearTimeout",
    "AbortController", "scope", code
  );
  Object.assign(scope, make(
    scope.url, scope.fetch, scope.relogin, scope.showAuth, scope.setTimeout,
    scope.clearTimeout, scope.AbortController, scope
  ));
  return scope;
}

function jsonResponse(payload, ok = true, status = 200) {
  return { ok, status, json: async () => payload, text: async () => JSON.stringify(payload) };
}

/* A fetch Response as the browser hands it over: its body is a stream and
   reads once. A second read throws, which is what a waiter handed somebody
   else's response runs into; clone() is the only way to read it twice. */
function streamResponse(payload, ok = true, status = 200) {
  let read = false;
  const take = async () => {
    if (read) throw new TypeError("body stream already read");
    read = true;
    return payload;
  };
  return {
    ok, status,
    json: take,
    text: async () => JSON.stringify(await take()),
    clone: () => streamResponse(payload, ok, status),
  };
}

function batchOf(call) {
  return JSON.parse(call.opts.body).paths;
}

/* ---- 1. the caller keeps its own cadence ------------------------------- */
/* Two reads asked for together travel together; a read that is not due is
   not in the batch, because nothing here knows or decides its period. */
async function cadenceStaysWithTheCaller() {
  const app = build(async (u, opts) => {
    if (u === "/api/batch") {
      const answers = {};
      for (const p of JSON.parse(opts.body).paths) answers[p] = { path: p };
      return jsonResponse({ answers, errors: {} });
    }
    return jsonResponse({ path: u });
  });

  const tick = await Promise.all([
    app.api("/api/sessions"),
    app.api("/api/mesh?view=rail"),
    app.api("/api/cflow"),
  ]);
  assert.strictEqual(app.calls.length, 1, "three reads, one request");
  assert.strictEqual(app.calls[0].url, "/api/batch");
  assert.deepStrictEqual(
    batchOf(app.calls[0]).sort(),
    ["/api/cflow", "/api/mesh?view=rail", "/api/sessions"]
  );
  // Each caller gets its own answer back, under the path it asked for.
  assert.deepStrictEqual(await tick[0].json(), { path: "/api/sessions" });
  assert.deepStrictEqual(await tick[1].json(), { path: "/api/mesh?view=rail" });

  // The next tick: one part skipped its turn, so it is simply not there.
  app.calls.length = 0;
  await Promise.all([app.api("/api/sessions"), app.api("/api/cflow")]);
  assert.deepStrictEqual(
    batchOf(app.calls[0]).sort(), ["/api/cflow", "/api/sessions"]
  );
}

/* ---- 2. what must never be folded in ----------------------------------- */
async function writesAndProbesGoOutAlone() {
  const app = build(async () => jsonResponse({ ok: true }));
  assert.ok(app.batchable("/api/sessions", {}), "a read is batchable");
  assert.ok(!app.batchable("/api/sessions", { method: "POST" }), "a write is not");
  assert.ok(
    !app.batchable("/api/sessions", { method: "GET", body: "x" }),
    "a GET carrying a body is not"
  );
  // The liveness probe has to answer while everything else is refused, and a
  // batch cannot carry a batch.
  assert.ok(!app.batchable("/api/health", {}), "the health probe is not");
  assert.ok(!app.batchable("/api/batch", {}), "the batch route is not");
  // Not this daemon's own API, so not this daemon's batch.
  assert.ok(!app.batchable("https://example.com/api/sessions", {}));
  // The fallback flag, so a retry after a failed batch cannot re-queue.
  assert.ok(!app.batchable("/api/sessions", { noBatch: true }));

  await app.api("/api/sessions", { method: "POST", body: "{}" });
  assert.strictEqual(app.calls.length, 1);
  assert.strictEqual(app.calls[0].url, "/api/sessions");
  assert.strictEqual(app.calls[0].method, "POST");
}

/* ---- 3. a read that ends up alone still costs one connection ----------- */
/* The window is what gathers callers whose timers are merely out of phase;
   a read that nobody joined is sent as a batch of one. It costs the same
   single connection either way, and keeping one path here means there is one
   place where a read becomes a request. */
async function aReadThatEndsUpAloneIsStillOneRequest() {
  const app = build(async (u, opts) => {
    if (u === "/api/batch") {
      const answers = {};
      for (const p of JSON.parse(opts.body).paths) answers[p] = { path: p };
      return jsonResponse({ answers, errors: {} });
    }
    return jsonResponse({ path: u });
  });
  const resp = await app.api("/api/workspaces");
  assert.strictEqual(app.calls.length, 1, "one read, one request");
  assert.strictEqual(app.calls[0].url, "/api/batch");
  assert.deepStrictEqual(batchOf(app.calls[0]), ["/api/workspaces"]);
  assert.deepStrictEqual(await resp.json(), { path: "/api/workspaces" });
}

/* ---- 4. one bad path does not take the others down --------------------- */
async function aFailedReadIsAloneInFailing() {
  const app = build(async (u, opts) => {
    if (u === "/api/batch") {
      const paths = JSON.parse(opts.body).paths;
      const answers = {};
      for (const p of paths) if (p !== "/api/broken") answers[p] = { path: p };
      return jsonResponse({ answers, errors: { "/api/broken": "404 Not Found" } });
    }
    return jsonResponse({ path: u });
  });

  const [good, bad, alsoGood] = await Promise.all([
    app.api("/api/sessions"), app.api("/api/broken"), app.api("/api/cflow"),
  ]);
  assert.ok(good.ok && alsoGood.ok, "the reads that worked still answer");
  assert.deepStrictEqual(await good.json(), { path: "/api/sessions" });
  assert.ok(!bad.ok, "the one that did not is not pretended to have");
  assert.strictEqual(bad.status, 502);
}

/* ---- 4b. a refused read keeps the status its route answered ----------- */
/* The briefing card tells 400 "not configured" and 404 "no record" from a
   502 failure by status, and shows the route's own message. Every failed
   batched read used to come back as 502 with "-1 502" as its text
   (claunch-authx). */
async function aRefusedReadKeepsItsRouteStatus() {
  const app = build(async (u, opts) => {
    if (u === "/api/batch") {
      return jsonResponse({
        answers: { "/api/sessions": { ok: 1 } },
        errors: {
          "/api/sessions/x/briefing": "no session named 'x'",
          "/api/sessions/y/briefing": "llm call failed: timeout",
          "/api/old": "boom",
        },
        statuses: {
          "/api/sessions/x/briefing": 404,
          "/api/sessions/y/briefing": 502,
        },
      });
    }
    return jsonResponse({ path: u });
  });
  const [, gone, failed, bare] = await Promise.all([
    app.api("/api/sessions"),
    app.api("/api/sessions/x/briefing"),
    app.api("/api/sessions/y/briefing"),
    app.api("/api/old"),
  ]);
  assert.strictEqual(gone.status, 404);
  assert.deepStrictEqual(await gone.json(), { error: "no session named 'x'" });
  assert.strictEqual(failed.status, 502);
  assert.deepStrictEqual(await failed.json(), { error: "llm call failed: timeout" });
  assert.strictEqual(bare.status, 502, "no reported status is still a failure");
}

/* ---- 5. a daemon that has never heard of the route --------------------- */
/* New assets are served by an old daemon after an upgrade until it restarts;
   the page must keep working, one connection per read as before. */
async function anOlderDaemonStillServesThePage() {
  const app = build(async (u) => {
    if (u === "/api/batch") return jsonResponse({ error: "not found" }, false, 404);
    return jsonResponse({ path: u });
  });

  const [a, b] = await Promise.all([
    app.api("/api/sessions"), app.api("/api/cflow"),
  ]);
  assert.deepStrictEqual(await a.json(), { path: "/api/sessions" });
  assert.deepStrictEqual(await b.json(), { path: "/api/cflow" });
  const tried = app.calls.map((c) => c.url);
  assert.ok(tried.includes("/api/batch"), tried.join(","));
  assert.ok(tried.includes("/api/sessions") && tried.includes("/api/cflow"), tried.join(","));
}

/* ---- 5b. two callers of one path each read their own answer ------------ */
/* The fallbacks send one GET per path and used to hand that one Response to
   every caller waiting on the path. Its body reads once, so the second
   caller's json() threw; the rail's poll swallows that and returns, and an
   explicit refresh that shared a batch with the timer's poll drew nothing
   (claunch-qnq1c.3). Both fallbacks: the old daemon, and a set past
   BATCH_MAX. */
async function twoCallersOfOnePathEachReadTheirOwnAnswer() {
  const old = build(async (u) => {
    if (u === "/api/batch") return streamResponse({ error: "not found" }, false, 404);
    return streamResponse({ path: u });
  });
  const [a, b] = await Promise.all([
    old.api("/api/sessions"), old.api("/api/sessions"),
  ]);
  assert.deepStrictEqual(await a.json(), { path: "/api/sessions" });
  assert.deepStrictEqual(await b.json(), { path: "/api/sessions" },
    "the second caller of the same path reads an answer of its own");
  assert.strictEqual(
    old.calls.filter((c) => c.url === "/api/sessions").length, 1,
    "the two callers still share one request");

  const wide = build(async (u) => streamResponse({ path: u }));
  const many = [];
  for (let i = 0; i < 25; i++) many.push(wide.api(`/api/thing/${i}`));
  many.push(wide.api("/api/thing/0"));
  const answers = await Promise.all(many);
  assert.ok(!wide.calls.some((c) => c.url === "/api/batch"), "past BATCH_MAX, no batch");
  assert.deepStrictEqual(await answers[0].json(), { path: "/api/thing/0" });
  assert.deepStrictEqual(await answers[25].json(), { path: "/api/thing/0" },
    "past BATCH_MAX the duplicate caller also reads its own answer");
}

/* ---- 6. the page keeps room for the terminal --------------------------- */
/* Batching reduces how often the ceiling is approached; the budget is what
   makes the headroom a guarantee. A request past it waits in the page rather
   than in the browser's connection queue, where a WebSocket handshake would
   be stuck behind it with nothing to report. */
async function requestsPastTheBudgetWaitInThePage() {
  const release = [];
  const app = build(() => new Promise((resolve) => release.push(
    () => resolve(jsonResponse({ ok: true }))
  )));

  // Writes, so nothing is batched and each one is a request of its own.
  const sent = [];
  for (let i = 0; i < 7; i++) {
    sent.push(app.api(`/api/thing/${i}`, { method: "POST", body: "{}" }));
  }
  for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0));
  assert.strictEqual(app.calls.length, 4, "four in flight, three waiting");

  // One answers; the connection it held goes to the next in line, and no
  // more than that.
  release.shift()();
  for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0));
  assert.strictEqual(app.calls.length, 5, "one finished, one let through");

  // Draining takes several rounds: each one that answers lets a waiter start
  // a request of its own, which is the property being shown.
  for (let round = 0; round < 12 && release.length; round++) {
    while (release.length) release.shift()();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  await Promise.all(sent);
  assert.strictEqual(app.calls.length, 7, "and every one of them was sent");
}

/* ---- 9. a request nobody answers still settles ------------------------- */
/* The dashboard tick runs one batch at a time and this budget is what hands
   the slots out, so a fetch that never answers held its slot for the life of
   the page. Two of them and every later request waited here forever: the tick
   never finished, `polling` stayed true, no refresh ran again, and the cards
   the tick takes down stayed up while the page looked alive -- the leader
   card, which has no timeout of its own, is how that was found
   (claunch-8vl1s.1). The deadline is what makes an unanswered request
   settle; `daemonHealth` has carried one since claunch-fm3ud. */
async function aRequestNobodyAnswersStillSettles() {
  const delays = [];
  const hung = (u, opts = {}) => new Promise((resolve, reject) => {
    const sig = opts.signal;
    if (!sig || typeof sig.addEventListener !== "function") return;   // never settles
    sig.addEventListener("abort", () => reject(new Error("aborted")));
  });
  // The deadline is not waited for: the timer fires on the next turn.
  const app = build(hung, {
    setTimeout: (fn, ms) => { delays.push(ms); return setTimeout(fn, 0); },
  });

  // Bounded by the harness as well: without the deadline the request never
  // settles, and an `await` on it would end this file silently rather than
  // failing it (the pass line is printed at the end, and node exits 0 when
  // the loop drains).
  // The guard is cleared once the race is decided: left pending it held the
  // process open for its full 2 s after the request had already been cut
  // (claunch-1tzhf).
  let guard;
  const outcome = await Promise.race([
    app.api("/api/hangs", { method: "GET", noBatch: true })
      .then((resp) => `answered ${resp.status}`, (err) => `rejected ${err.message}`),
    new Promise((resolve) => { guard = setTimeout(() => resolve("never settled"), 2000); }),
  ]);
  clearTimeout(guard);
  assert.strictEqual(outcome, "rejected aborted",
    "a request that is never answered is cut at the deadline");
  assert.ok(delays.includes(Number(API_TIMEOUT[1])),
            `the deadline is the constant app.js declares (${API_TIMEOUT[1]}), saw ${delays}`);

  // The slot it held went back to the page: the budget is what the next
  // request needs, and nothing was left in flight.
  const ok = build(async () => jsonResponse({ ok: true }));
  const done = await ok.api("/api/after", { method: "POST", body: "{}" });
  assert.strictEqual(done.status, 200, "the page still talks to the daemon after a hang");

  // A caller with a budget of its own keeps it, and one that wants none is
  // left alone rather than silently bounded by this one.
  const seen = [];
  const own = new AbortController();
  const plain = build(async (u, opts = {}) => {
    seen.push(opts.signal);
    return jsonResponse({ ok: true });
  });
  await plain.api("/api/own", { method: "POST", body: "{}", signal: own.signal });
  assert.strictEqual(seen[0], own.signal, "a caller's own signal is the one used");
  await plain.api("/api/free", { method: "POST", body: "{}", timeout: 0 });
  assert.strictEqual(seen[1], undefined, "timeout: 0 leaves the request unbounded");
  await plain.api("/api/bounded", { method: "GET", noBatch: true });
  assert.ok(seen[2] && typeof seen[2].aborted === "boolean",
            "an ordinary read carries a deadline signal");
  assert.ok(!("timeout" in plain.calls[2].opts),
            "the deadline is the page's, not an option handed to fetch");
}

async function sessionActionsOutliveTheReadDeadline() {
  assert.ok(Number(ACTION_TIMEOUT[1]) > Number(API_TIMEOUT[1]));
  for (const [url, opts, limit, sessionAction] of [
    ["/api/sessions", { method: "POST" }, Number(ACTION_TIMEOUT[1]), true],
    ["/api/sessions/parent/children", { method: "POST" }, Number(ACTION_TIMEOUT[1]), true],
    ["/api/sessions/s1/kill", { method: "POST" }, Number(ACTION_TIMEOUT[1]), true],
    ["/api/sessions/s1/kill?winddown=0", { method: "POST" }, Number(ACTION_TIMEOUT[1]), true],
    ["/api/fleet/launch", { method: "POST" }, Number(ACTION_TIMEOUT[1]), true],
    ["/api/fleet/launches", { method: "GET", noBatch: true }, Number(API_TIMEOUT[1]), false],
    ["/api/fleet/launch/x", { method: "POST" }, Number(API_TIMEOUT[1]), false],
    // claunch-3gvfu: a Fleet status action is a press that writes.
    ["/api/fleet/launches/fl-1/actions/attach", { method: "POST" }, Number(ACTION_TIMEOUT[1]), true],
    ["/api/fleet/launches/fl-1/actions/attach/x", { method: "POST" }, Number(API_TIMEOUT[1]), false],
    ["/api/fleet/launches/fl-1/status", { method: "GET", noBatch: true }, Number(API_TIMEOUT[1]), false],
    ["/api/fleet/preflight", { method: "POST" }, Number(API_TIMEOUT[1]), false],
    ["/api/sessions", { method: "GET", noBatch: true }, Number(API_TIMEOUT[1]), false],
    ["/api/sessions/check", { method: "POST" }, Number(API_TIMEOUT[1]), false],
    ["/api/settings", { method: "POST" }, Number(API_TIMEOUT[1]), false],
    ["/api/batch", { method: "POST" }, Number(API_TIMEOUT[1]), false],
    ["/api/sessions/s1", { method: "DELETE" }, Number(API_TIMEOUT[1]), false],
    ["/api/sessions", { method: "POST", timeout: 42 }, 42, true],
  ]) {
    let expire, delay, finish, cleared = false;
    const app = build((u, init) => new Promise((resolve, reject) => {
      finish = () => resolve(jsonResponse({ name: "s1", status: "exited" }));
      init.signal.addEventListener("abort", () => reject(init.signal.reason));
    }), {
      setTimeout: (fn, ms) => { expire = fn; delay = ms; cleared = false; return 1; },
      clearTimeout: () => { cleared = true; },
    });
    const response = app.api(url, opts);
    await Promise.resolve();
    assert.strictEqual(delay, limit, `${url} uses its operation's deadline`);
    // A response arriving after the old 30 s limit still reaches the caller.
    const elapsed = Number(API_TIMEOUT[1]) + 1;
    if (limit > Number(API_TIMEOUT[1]) && delay <= elapsed) expire();
    finish();
    assert.strictEqual((await response).status, 200);
    assert.ok(cleared, "a completed request removes its deadline timer");

    const timed = app.api(url, opts);
    await Promise.resolve();
    expire();
    await assert.rejects(timed, (err) => sessionAction
      ? err.name === "TimeoutError" && /may still complete.*check its status/.test(err.message)
      : err.name === "AbortError");
  }
}

/* ---- what counts as a person's action ---------------------------------- */
/* The page marks a click, a submit and a change -- in the capture phase, so a
   handler that stops the event still marks it -- and not a keystroke: typing
   in a terminal is a stream of keydowns, and every poll in it would leave the
   batch (claunch-az31y.2.1.2). Run against the shipped registration, with a
   document that records what is listened for. */
function actionsAreMarked() {
  const start = src.indexOf("if (typeof document !== \"undefined\" && typeof document.addEventListener === \"function\") {\n  for (const kind of");
  if (start < 0) throw new Error("cannot locate the action listeners");
  const end = src.indexOf("\n}\n", start) + 2;
  const heard = [];
  const document = { addEventListener: (kind, fn, capture) => heard.push([kind, fn, capture]) };
  let marked = 0;
  new Function("document", "noteActed", src.slice(start, end))(document, () => { marked += 1; });
  assert.deepStrictEqual(heard.map(([k, , c]) => [k, c]).sort(),
    [["change", true], ["click", true], ["submit", true]]);
  heard.forEach(([, fn]) => fn());
  assert.strictEqual(marked, 3, "each of them marks the action");
}

(async () => {
  actionsAreMarked();
  await cadenceStaysWithTheCaller();
  await requestsPastTheBudgetWaitInThePage();
  await writesAndProbesGoOutAlone();
  await aReadThatEndsUpAloneIsStillOneRequest();
  await aFailedReadIsAloneInFailing();
  await aRefusedReadKeepsItsRouteStatus();
  await anOlderDaemonStillServesThePage();
  await twoCallersOfOnePathEachReadTheirOwnAnswer();
  await aRequestNobodyAnswersStillSettles();
  await sessionActionsOutliveTheReadDeadline();
  console.log("batchpoll_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
