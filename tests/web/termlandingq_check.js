/* The leader's landing queue line (#term-landingq, claunch-h1gi4.3): the
   landing (merge) requests its v2 run is holding, by status, and how long the
   oldest has waited, from the `landing_queue` field of the /api/cflow2/rail
   row (server: cflow2_web._rail_landing_queue).
   What it must get right — the line and its header button exist only while
   the queue has an entry (and a terminal is on screen), the button folds the
   line without hiding the button, a session whose run declares no landing
   collection (a worker) shows neither, the counts come from the server's
   `statuses` and the age from `oldest_at` on the daemon's clock, the age
   keeps moving between polls without a rebuild, and the hover names the
   requests. Slice the real functions out of app.js and drive them against a
   stub DOM. */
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
    tag, kids: [], text: "", _cs: new Set(), handlers: {}, attrs: {},
    dataset: {}, title: "", type: "", removed: false,
    get textContent() { return n.text; },
    set textContent(v) { n.text = String(v); },
    appendChild(c) { this.kids.push(c); return c; },
    addEventListener(k, fn) { (n.handlers[k] ||= []).push(fn); },
    fire(k, ev) { return Promise.all((n.handlers[k] || []).map((fn) => fn(ev))); },
    setAttribute(k, v) { n.attrs[k] = String(v); },
    querySelector(sel) { return walk(n).find((k) => !k.removed && k._cs.has(sel.slice(1))) || null; },
    querySelectorAll(sel) {
      return walk(n).filter((k) => !k.removed && k._cs.has(sel.slice(1)));
    },
    remove() { n.removed = true; },
    set innerHTML(v) { if (v === "") this.kids = []; },
    classList: {
      add: (...cs) => cs.forEach((c) => n._cs.add(c)),
      remove: (...cs) => cs.forEach((c) => n._cs.delete(c)),
      contains: (c) => n._cs.has(c),
      toggle: (c, on) => { if (on) n._cs.add(c); else n._cs.delete(c); },
    },
  };
  return n;
}
function walk(n, out = []) {
  for (const k of n.kids) { out.push(k); walk(k, out); }
  return out;
}
const texts = (n) => walk(n).map((k) => k.text).join(" | ");
const byClass = (n, cls) => walk(n).filter((k) => k._cs.has(cls));

const box = node("div");
box._cs.add("hidden");
const button = node("button");
button._cs.add("hidden");
// The session header: renderTermLandingQ sets `landingq-open` on it while
// the line shows, which makes the line the header's second row (style.css,
// claunch-mlarx.1.3 line-width ④).
const header = node("div");
const $ = (id) => {
  if (id === "term-header") return header;
  if (id === "term-landingq") return box;
  if (id === "term-landingqbtn") return button;
  throw new Error("unexpected $: " + id);
};
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) String(cls).split(/\s+/).forEach((c) => c && n._cs.add(c));
  if (text !== undefined) n.text = String(text);
  return n;
}

const stubs = `
let currentPage = "terminal";
let currentName = "leader";
let refits = 0;
function refitSoon() { refits++; }
let termLandingQOpen = true;
let termLandingQView = null;
let termLandingQTick = null;
/* The page's clock minus the daemon's, the same correction the landing chip
   beside this line makes. Stub it at 0 so the age is exactly the gap. */
let railClockSkew = 0;
/* The rail cache the dashboard keeps; readTermLandingQ reads straight off it,
   so the check seeds it the way a rail poll would. */
let cflow2RailCache = {};
const timers = [];
function setInterval(fn, ms) { timers.push({ fn, ms, live: true }); return timers.length; }
function clearInterval(id) { if (timers[id - 1]) timers[id - 1].live = false; }
const localStorage = { setItem() {} };
`;

const ctx = {};
new Function(
  "exports", "$", "el",
  stubs
  + slice("fmtSpan") + slice("fmtAge") + slice("landingQNow")
  + slice("landingQStatusOrder") + slice("landingQRow") + slice("landingQTitle")
  + slice("setTermLandingQOpen") + slice("tickTermLandingQ")
  + slice("readTermLandingQ") + slice("renderTermLandingQ") + slice("paintLandingQLine") + slice("refreshTermLandingQ") + `
Object.assign(exports, {
  landingQRow, landingQTitle, landingQStatusOrder, readTermLandingQ,
  renderTermLandingQ, refreshTermLandingQ, setTermLandingQOpen, tickTermLandingQ,
  refits: () => refits,
  timers: () => timers.filter((t) => t.live),
  setPage: (p) => { currentPage = p; },
  setName: (n) => { currentName = n; },
  setRail: (cache) => { cflow2RailCache = cache; },
  setSkew: (v) => { railClockSkew = v; },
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

/* The row the server builds (cflow2_web._rail_landing_queue). */
const Q = (over) => ({
  count: 3,
  statuses: { requested: 2, waiting: 1 },
  oldest_at: T - 600,
  items: [
    { issue: "claunch-a.1", status: "requested", branch: "s1-x", requested_by: "s1", at: T - 600 },
    { issue: "claunch-a.2", status: "requested", branch: "s2-y", requested_by: "s2", at: T - 300 },
    { issue: "claunch-a.3", status: "waiting", branch: "s3-z", requested_by: "s3", at: T - 60 },
  ],
  ...over,
});

(async () => {
  /* ---- no queue: no line, no button ---- */
  ctx.renderTermLandingQ(null);
  check("no queue, no line", box._cs.has("hidden"));
  check("no queue, no button", button._cs.has("hidden"));
  check("no queue, the header is one row", !header._cs.has("landingq-open"));

  /* ---- a worker's run: the rail row carries no landing_queue ----
     This is the acceptance criterion that the line must not appear for a
     session whose run declares no landing collection. */
  ctx.setRail({ leader: { run: "r1", status: "running" } });
  ctx.refreshTermLandingQ();
  check("a session whose run has no landing collection shows nothing",
        box._cs.has("hidden") && button._cs.has("hidden"));

  /* ---- a leader with requests ---- */
  ctx.setRail({ leader: { run: "r1", status: "running", landing_queue: Q() } });
  const before = ctx.refits();
  ctx.refreshTermLandingQ();
  check("the line comes up from the rail row", !box._cs.has("hidden"));
  check("and the header button, with the count", !button._cs.has("hidden")
        && button.text.startsWith("landing 3"), button.text);
  check("the button says the line is open", button.attrs["aria-pressed"] === "true");
  check("the line is the header's second row (landingq-open)", header._cs.has("landingq-open"));
  check("appearing refits the terminal", ctx.refits() === before + 1);
  let t = texts(box);
  check("the line says how many request(s) wait", t.includes("3 requests"), t);
  check("and each status with its count",
        t.includes("requested 2") && t.includes("waiting 1"), t);
  check("and how long the oldest has waited", t.includes("oldest 10m"), t);
  const line = byClass(box, "lq-line")[0];
  check("the hover names each request and its branch",
        line.title.includes("claunch-a.1") && line.title.includes("s2-y"), line.title);
  check("the hover says how many requests in all", line.title.includes("3 landing request"), line.title);
  ctx.refreshTermLandingQ();
  check("the same queue does not refit again", ctx.refits() === before + 1);

  /* ---- a fold ---- */
  ctx.setTermLandingQOpen(false);
  check("folded: the line goes", box._cs.has("hidden"));
  check("folded: the header is one row again", !header._cs.has("landingq-open"));
  check("folded: the button stays to bring it back", !button._cs.has("hidden")
        && button.attrs["aria-pressed"] === "false", button.attrs);
  ctx.setTermLandingQOpen(true);
  check("unfolded: the line is back", !box._cs.has("hidden") && texts(box).includes("requested 2"));
  check("unfolded: the second row is back", header._cs.has("landingq-open"));

  /* ---- other pages hide it, and it comes back ---- */
  ctx.setPage("transcript");
  ctx.refreshTermLandingQ();
  check("no line off the terminal page", box._cs.has("hidden"));
  check("no second row off the terminal page", !header._cs.has("landingq-open"));
  ctx.setPage("terminal");
  ctx.refreshTermLandingQ();
  check("back on the terminal", !box._cs.has("hidden"));

  /* ---- which session ---- */
  ctx.setName("worker");
  ctx.setRail({ leader: { landing_queue: Q() }, worker: { run: "r2" } });
  ctx.refreshTermLandingQ();
  check("another session's row is not this session's queue",
        box._cs.has("hidden") && button._cs.has("hidden"), texts(box));
  ctx.setName("leader");
  ctx.refreshTermLandingQ();

  /* ---- an empty queue is no line (a worker and a leader with nothing due
     look the same, which is right: neither has anything to read) ----
     Both the line and the button, and `hidden` alone: the `|| texts(box)
     .includes("0 request")` half this used to carry accepted the bug it was
     meant to catch -- a leader with an empty queue drew a permanent
     "landing 0" control, and the assertion passed either way (mutation both
     directions: showing 0 and hiding both gave rc 0). Do not put the second
     half back; it is what let the empty case stay green. */
  ctx.setRail({ leader: { landing_queue: Q({ count: 0, statuses: {}, oldest_at: null, items: [] }) } });
  ctx.refreshTermLandingQ();
  check("an empty queue hides the line",
        box._cs.has("hidden") && button._cs.has("hidden"), texts(box));

  /* ---- the age keeps moving; the counts do not need a rebuild ----
     The rail only sends counts that change when a request arrives or a
     status moves, but the age of the oldest request moves every second. */
  ctx.setRail({ leader: { landing_queue: Q() } });
  ctx.refreshTermLandingQ();
  check("a shown queue schedules the clock tick", ctx.timers().length === 1,
        ctx.timers().map((x) => x.ms));
  const tick = ctx.timers()[0];
  const sigBefore = box.dataset.sig;
  const ageBefore = byClass(box, "lq-oldest")[0].text;
  Date.now = () => NOW + 120000;          // two minutes later, same daemon facts
  tick.fn();
  const ageAfter = byClass(box, "lq-oldest")[0].text;
  check("the age moves on the tick without a rebuild",
        ageAfter !== ageBefore && ageAfter.includes("12m"), `${ageBefore} -> ${ageAfter}`);
  check("and the row was not rebuilt (same signature)", box.dataset.sig === sigBefore);
  Date.now = () => NOW;

  /* ---- the status order is the declaration's, then whatever else ---- */
  const order = ctx.landingQStatusOrder({ landed: 1, requested: 2, waiting: 1 });
  check("statuses come in the declaration's order",
        order.join(",") === "requested,waiting,landed", order);
  const unknown = ctx.landingQStatusOrder({ zzz: 1, requested: 1 });
  check("a status the line does not know is appended, not dropped",
        unknown.includes("zzz") && unknown[0] === "requested", unknown);

  /* ---- the row, as data (no page) ---- */
  const row = ctx.landingQRow(Q(), T);
  check("the row counts every request", row.count === 3);
  check("the row reports the age in seconds", row.age === 600, row.age);
  check("a queue with no unsettled request has no age",
        ctx.landingQRow(Q({ oldest_at: null }), T).age === null);
  const settledOnly = ctx.landingQRow(Q({ oldest_at: null, statuses: { landed: 3 } }), T);
  check("landed rows have no age to wait on", settledOnly.age === null);

  /* ---- the daemon's clock, not this browser's ----
     The same correction the landing chip makes: a page two minutes ahead of
     the daemon must not age every request by two minutes. */
  ctx.setSkew(120);
  Date.now = () => (T + 120) * 1000;      // the page's clock runs two minutes ahead
  const skewed = ctx.landingQRow(Q({ oldest_at: T - 600 }));
  check("a page ahead of the daemon is corrected by the rail's skew reading",
        skewed.age === 600, skewed.age);
  Date.now = () => NOW;
  ctx.setSkew(0);

  if (failures) {
    console.log(`${failures} failure(s)`);
    process.exit(1);
  }
  console.log("termlandingq_check: ok");
})();
