/* A run view asks for the v1 and the v2 run in one batch (claunch-74t39).

   The run page (refreshWf), the split pane under the terminal (refreshSplit)
   and the detail panel's run fold (refreshSessRun) each read
   /api/cflow/run, and draw /api/cflow2/run when the v1 slot is idle and
   points at v2 -- which is the usual case now. The v2 read used to go out
   only after the v1 answer had arrived, so every open and every poll paid two
   round trips on the daemon's loop. Both reads now leave in the same turn,
   which puts them in the same batch window (batchQueue).

   Pinned here, against the three functions sliced out of the shipped app.js
   with `api` stubbed:
     - both paths are asked before either answer is in;
     - an idle v1 slot that names v2 draws the v2 answer, and only it;
     - a live v1 run draws the v1 answer and leaves the v2 one unused. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function slice(head) {
  const start = src.indexOf(head);
  if (start < 0) throw new Error(`cannot locate ${head}`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth += 1;
    else if (src[j] === "}") { depth -= 1; if (depth === 0) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${head}`);
}

const code = [
  slice("async function fetchCflow2Run("),
  slice("async function refreshWf("),
  slice("async function refreshSplit("),
  slice("async function refreshSessRun("),
].join("\n");

const V1_IDLE = { status: "idle", v2: true };
const V1_LIVE = { status: "running", step: "s1" };
const V2_DOC = { run: { status: "running" }, chart: {} };

function world() {
  const asked = [];
  const drawn = [];
  const body = { innerHTML: "", appendChild() {} };
  const fold = {
    open: true,
    dataset: { cwd: "/repo", scope: "s1" },
    querySelector: () => body,
  };
  const ctx = {
    asked, drawn, fold,
    $: () => ({ innerHTML: "", appendChild() {} }),
    el: () => ({}),
    api(p, opts) {
      return new Promise((resolve) => {
        asked.push({ path: p, noBatch: !!(opts && opts.noBatch),
                     answer: (doc) => resolve({ ok: true, json: async () => doc }) });
      });
    },
    renderCflow2Into: (_into, doc) => drawn.push(["v2", doc]),
    renderWf: (doc) => drawn.push(["v1", doc]),
    renderSplit: (_rec, doc) => drawn.push(["v1", doc]),
    renderSessRun: (_body, doc) => drawn.push(["v1", doc]),
    refreshCflow() {},
  };
  vm.createContext(ctx);
  vm.runInContext(`
    let wfCwd = "/repo", wfScope = "s1", wfRefreshRequest = 0, wfLastData = null;
    // The run pane's own record (app.js keeps one per open pane kind): what
    // refreshSplit reads its session, slot, body and last payload from.
    const splitPanes = new Map();
    const splitRec = { kind: "run", name: "s1", cwd: "/repo", scope: "s1",
                       body: { innerHTML: "", appendChild() {} }, lastData: null };
    splitPanes.set("run", splitRec);
    function paneFor(kind) { return splitPanes.get(kind) || null; }
    let sessRunFold = fold;
    const sessMetaKept = new Map();
    this.splitRec = splitRec;
    this.sessMetaKept = sessMetaKept;
    ${code}
    this.refreshWf = refreshWf;
    this.refreshSplit = refreshSplit;
    this.refreshSessRun = refreshSessRun;
  `, ctx);
  return ctx;
}

const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };

async function scenario(fn, v1doc, w = world(), arg) {
  const done = w[fn](arg);
  await flush();
  const paths = w.asked.map((a) => a.path.split("?")[0]);
  check(`${fn}: both reads leave before either answer`,
        paths.includes("/api/cflow/run") && paths.includes("/api/cflow2/run"), paths);
  for (const a of w.asked) {
    a.answer(a.path.startsWith("/api/cflow2/") ? V2_DOC : v1doc);
  }
  await done;
  await flush();
  return w.drawn;
}

(async () => {
  for (const fn of ["refreshWf", "refreshSplit", "refreshSessRun"]) {
    const idle = await scenario(fn, V1_IDLE);
    check(`${fn}: idle v1 naming v2 draws the v2 run`,
          idle.length === 1 && idle[0][0] === "v2" && idle[0][1] === V2_DOC, idle);
    const live = await scenario(fn, V1_LIVE);
    check(`${fn}: a live v1 run draws v1`,
          live.length === 1 && live[0][0] === "v1" && live[0][1] === V1_LIVE, live);
  }
  /* claunch-az31y.2.1: the opening read goes outside the read batch (a
     batched read waits for the slowest path beside it), the poll stays in
     it. The page and the fold say so with `urgent`; the split pane's first
     read is the one before it has drawn. */
  const how = (w) => w.asked.map((a) => a.noBatch);
  for (const fn of ["refreshWf", "refreshSessRun"]) {
    const opening = world();
    await scenario(fn, V1_IDLE, opening, true);
    check(`${fn}(true): the opening reads skip the batch`, how(opening).join() === "true,true", how(opening));
    const poll = world();
    await scenario(fn, V1_IDLE, poll);
    check(`${fn}(): the poll stays batched`, how(poll).join() === "false,false", how(poll));
  }
  const split = world();
  await scenario("refreshSplit", V1_IDLE, split);
  check("refreshSplit: reads before the first draw skip the batch", how(split).join() === "true,true", how(split));
  split.asked.length = 0;
  await scenario("refreshSplit", V1_IDLE, split);
  check("refreshSplit: the poll after the first draw is batched", how(split).join() === "false,false", how(split));
  // The slot comes from the details panel's kept meta: no meta read of its own.
  const kept = world();
  kept.splitRec.cwd = null; kept.splitRec.scope = null;
  kept.sessMetaKept.set("s1", { cflow: { cwd: "/repo", scope: "s1" } });
  await scenario("refreshSplit", V1_IDLE, kept);
  const keptPaths = kept.asked.map((a) => a.path.split("?")[0]);
  check("refreshSplit: kept meta resolves the slot without asking",
        !keptPaths.some((p) => p.endsWith("/meta")) && kept.splitRec.cwd === "/repo", keptPaths);
  // Nothing kept: the meta read itself goes outside the batch.
  const asked = world();
  asked.splitRec.cwd = null; asked.splitRec.scope = null;
  const pending = asked.refreshSplit();
  await flush();
  check("refreshSplit: the slot's meta read skips the batch",
        asked.asked.length === 1 && asked.asked[0].path.endsWith("/meta") && asked.asked[0].noBatch,
        asked.asked.map((a) => [a.path, a.noBatch]));
  asked.asked[0].answer({ cflow: { cwd: "/repo", scope: "s1" } });
  await flush();
  for (const a of asked.asked.slice(1)) a.answer(a.path.startsWith("/api/cflow2/") ? V2_DOC : V1_IDLE);
  await pending;

  if (failures) {
    console.log(`runbatch_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("runbatch_check: run page, split pane and detail run fold batch their v1 and v2 reads");
})();
