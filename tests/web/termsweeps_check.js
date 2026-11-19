/* The session's sweep line (claunch-h1gi4): the delayed-sweep jobs the
   attached session enqueued that have not reached a verdict yet, from
   GET /api/sessions/<name>/sweeps, each with a `stop` that ends the runner
   and the pytest tree under it.
   What it must get right — the line and its header button exist only while
   there is a job (and a terminal is on screen), the button folds the line
   without hiding the button, a read for the previous session is ignored, a
   job's state word and its facts come from the job (a retired runner is
   reported, the batch tip's covered count, the attempt number), only a
   running job with a live pid offers `stop`, and stop asks first and then
   POSTs the job's route. Slice the real functions out of app.js and drive
   them against a stub DOM. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");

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

/* ---- stub DOM ---------------------------------------------------------- */
function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), handlers: {}, attrs: {},
    dataset: {}, title: "", type: "", removed: false,
    get textContent() { return n.text; },
    set textContent(v) { n.text = String(v); },
    appendChild(c) { this.kids.push(c); return c; },
    addEventListener(k, fn) { (n.handlers[k] ||= []).push(fn); },
    fire(k, ev) { return Promise.all((n.handlers[k] || []).map((fn) => fn(ev))); },
    setAttribute(k, v) { n.attrs[k] = String(v); },
    querySelector(sel) { return walk(n).find((k) => !k.removed && k.classes.has(sel.slice(1))) || null; },
    remove() { n.removed = true; },
    set innerHTML(v) { if (v === "") this.kids = []; },
    classList: {
      add: (...cs) => cs.forEach((c) => n.classes.add(c)),
      remove: (...cs) => cs.forEach((c) => n.classes.delete(c)),
      contains: (c) => n.classes.has(c),
      toggle: (c, on) => { if (on) n.classes.add(c); else n.classes.delete(c); },
    },
  };
  return n;
}
function walk(n, out = []) {
  for (const k of n.kids) { out.push(k); walk(k, out); }
  return out;
}
const texts = (n) => walk(n).map((k) => k.text).join(" | ");
const byClass = (n, cls) => walk(n).filter((k) => k.classes.has(cls));

const box = node("div");
box.classes.add("hidden");
const button = node("button");
button.classes.add("hidden");
const $ = (id) => {
  if (id === "term-sweeps") return box;
  if (id === "term-sweepsbtn") return button;
  throw new Error("unexpected $: " + id);
};
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) String(cls).split(/\s+/).forEach((c) => c && n.classes.add(c));
  if (text !== undefined) n.text = String(text);
  return n;
}

const stubs = `
let currentPage = "terminal";
let currentName = "s16";
let refits = 0;
function refitSoon() { refits++; }
let termSweepsOpen = true;
let termSweepsView = null;
const localStorage = { setItem() {} };
const calls = [];
let confirmAnswer = true;
async function modalConfirm(title, body, label) { calls.push(["confirm", title, label]); return confirmAnswer; }
async function modalInfo(title, body) { calls.push(["info", title, body]); }
async function api(url, opts) {
  calls.push(["api", url, (opts || {}).method || "GET"]);
  return { ok: true, status: 200, json: async () => ({ session: "s16", sweeps: [] }) };
}
async function refreshSessions() { calls.push(["refresh"]); }
`;

const ctx = {};
new Function(
  "exports", "$", "el",
  stubs
  + slice("fmtSpan") + slice("fmtAge")
  + slice("sweepRow") + slice("sweepTitle") + slice("stopSessionSweep")
  + slice("setTermSweepsOpen") + slice("renderTermSweeps") + `
Object.assign(exports, {
  renderTermSweeps, setTermSweepsOpen, sweepRow, sweepTitle,
  refits: () => refits,
  calls,
  setPage: (p) => { currentPage = p; },
  setName: (n) => { currentName = n; },
  setConfirm: (v) => { confirmAnswer = v; },
});`
)(ctx, $, el);

let failures = 0;
const check = (name, cond, extra) => {
  if (cond) return;
  failures++;
  console.log(`FAIL ${name}${extra === undefined ? "" : " — " + JSON.stringify(extra)}`);
};

const NOW = Date.now();
Date.now = () => NOW;
const T = NOW / 1000;
const RUN = {
  job: "abc123def456", sha: "0123456789ab", issue: "claunch-h1gi4", status: "running",
  pid: 4242, live: true, attempts: 1, created: T - 9000, started: T - 130, available: 0,
  covered: 0, batch_tip: false, child: "", detail: "", promoted: false,
};
const VIEW = (sweeps, over) => ({ session: "s16", sweeps, ...over });
const settle = () => new Promise((r) => setTimeout(r, 0));

(async () => {
  /* ---- nothing running: no line, no button ---- */
  ctx.renderTermSweeps(VIEW([]));
  check("no job, no line", box.classes.has("hidden"));
  check("no job, no button", button.classes.has("hidden"));
  ctx.renderTermSweeps(null);
  check("no payload (old daemon) leaves both hidden",
        box.classes.has("hidden") && button.classes.has("hidden"));

  /* ---- a running sweep ---- */
  const before = ctx.refits();
  ctx.renderTermSweeps(VIEW([RUN]));
  check("a job shows the line", !box.classes.has("hidden"));
  check("and the header button, with the count", !button.classes.has("hidden")
        && button.text.startsWith("sweeps 1"), button.text);
  check("the button says the line is open", button.attrs["aria-pressed"] === "true");
  check("appearing refits the terminal", ctx.refits() === before + 1);
  let t = texts(box);
  check("the line names the state, the merge and the issue",
        t.includes("running") && t.includes("0123456789ab") && t.includes("claunch-h1gi4"), t);
  // The runner's start, not the enqueue time: this job was queued 2h30m ago
  // and its runner started 2m ago, so "running 2h30m" would be wrong.
  check("a live runner says how long it has run", t.includes("running 2m"), t);
  check("and not how long the merge waited in the queue", !t.includes("running 2h"), t);
  const line = byClass(box, "ts-line")[0];
  check("the hover names the runner pid and the job id",
        line.title.includes("4242") && line.title.includes("abc123def456"), line.title);
  ctx.renderTermSweeps(VIEW([RUN]));
  check("the same rows do not refit again", ctx.refits() === before + 1);

  /* ---- a fold ---- */
  ctx.setTermSweepsOpen(false);
  check("folded: the line goes", box.classes.has("hidden"));
  check("folded: the button stays to bring it back", !button.classes.has("hidden")
        && button.attrs["aria-pressed"] === "false", button.attrs);
  ctx.setTermSweepsOpen(true);
  check("unfolded: the line is back", !box.classes.has("hidden") && texts(box).includes("running"));

  /* ---- a read for the session we left, and other pages ---- */
  ctx.renderTermSweeps(VIEW([RUN], { session: "s99" }));
  check("another session's read is ignored", box.classes.has("hidden") && button.classes.has("hidden"));
  ctx.renderTermSweeps(VIEW([RUN]));
  ctx.setPage("transcript");
  ctx.renderTermSweeps(VIEW([RUN]));
  check("no line off the terminal page", box.classes.has("hidden"));
  ctx.setPage("terminal");
  ctx.renderTermSweeps(VIEW([RUN]));

  /* ---- the states, and which of them can be stopped ---- */
  ctx.renderTermSweeps(VIEW([
    { ...RUN, job: "q1", status: "queued", pid: 0, live: false, attempts: 0 },
    { ...RUN, job: "r1", status: "retry", pid: 0, live: false, attempts: 3 },
    { ...RUN, job: "g1", status: "running", pid: 99, live: false },
    { ...RUN, job: "b1", covered: 4 },
  ]));
  t = texts(box);
  check("a queued job has no runner and no stop", t.includes("queued"));
  check("a retry says which attempt", t.includes("attempt 3"), t);
  check("a runner that died without reporting says so", t.includes("runner gone"), t);
  check("a batch tip counts the merges it answers for", t.includes("covers 4 more"), t);
  const stops = byClass(box, "ts-stop");
  check("only the live, running job offers stop", stops.length === 1, stops.length);
  check("every line carries its state as a class",
        byClass(box, "ts-queued").length === 1 && byClass(box, "ts-retry").length === 1
        && byClass(box, "ts-running").length === 2);

  /* ---- stop from the line ---- */
  ctx.renderTermSweeps(VIEW([RUN]));
  ctx.calls.length = 0;
  ctx.setConfirm(false);
  await byClass(box, "ts-stop")[0].fire("click");
  check("a refused confirmation sends nothing",
        !ctx.calls.some((c) => c[0] === "api"), ctx.calls);
  ctx.setConfirm(true);
  ctx.calls.length = 0;
  await byClass(box, "ts-stop")[0].fire("click");
  await settle();
  check("stop asks, then posts the job's route",
        ctx.calls[0][0] === "confirm" && ctx.calls.some((c) => c[0] === "api"
          && c[1] === "/api/sessions/s16/sweeps/abc123def456/stop" && c[2] === "POST"), ctx.calls);
  check("the answer redraws the line (nothing left)", box.classes.has("hidden"));
  check("and the rail is refreshed", ctx.calls.some((c) => c[0] === "refresh"));

  /* ---- what the row says, as data (no page) ---- */
  const row = ctx.sweepRow({ ...RUN, status: "queued", live: false, attempts: 0 }, NOW);
  check("a queued row has no stoppable claim", row.stoppable === false && row.parts[0] === "queued");
  check("a live running row is stoppable", ctx.sweepRow(RUN, NOW).stoppable === true);
  const title = ctx.sweepTitle(RUN);
  check("the hover names the job, the merge and the runner", title.includes("abc123def456")
        && title.includes("0123456789ab") && title.includes("4242"), title);
  check("the hover names the watcher when there is one",
        ctx.sweepTitle({ ...RUN, child: "s77" }).includes("s77"));

  if (failures) {
    console.log(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("termsweeps_check: ok");
})();
