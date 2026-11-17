/* The session header's review request button (claunch-72cmk.1), run against
   the real requestSessionReview in app.js.

   The press starts the main run's side run `review` through
   POST /api/cflow2/review-request. What has to hold: a session the cflow rail
   knows no run for is refused here, with a notice that names the session,
   and nothing is sent; a refusal from the daemon (a finished run, a review
   already running) goes up as the same kind of notice carrying the daemon's
   reason; a started side run says so; the request carries the run's cwd and
   scope from the rail row; and the button is usable again afterwards. Also
   the markup: the button stands in the header template among the panel
   buttons, before the details button. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");

function slice(name) {
  let start = src.indexOf(`async function ${name}(`);
  if (start < 0) start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

const FAIL = [];
function is(ok, what) {
  if (!ok) FAIL.push(what);
}

function harness(rail, answer) {
  const notices = [];
  const sent = [];
  const ctx = {
    cflow2RailCache: rail,
    notify: (title, sub, opts) => { notices.push({ title, sub, opts }); return null; },
    api: async (url, init) => {
      sent.push({ url, init, body: JSON.parse(init.body) });
      return { ok: answer.status < 400, status: answer.status, json: async () => answer.body };
    },
    JSON,
  };
  vm.createContext(ctx);
  vm.runInContext(slice("requestSessionReview"), ctx);
  return { ctx, notices, sent };
}

(async () => {
  const btn = { disabled: false };

  // --- no running run: refused here, nothing sent -------------------------
  let h = harness({}, { status: 200, body: {} });
  await h.ctx.requestSessionReview("s1", btn);
  is(h.sent.length === 0, "no request without a run on the rail");
  is(h.notices.length === 1 && h.notices[0].title === "review request refused",
     "the refusal is a notice");
  is(h.notices.length === 1 && h.notices[0].sub.startsWith("s1: ") &&
     /no cflow run is running/.test(h.notices[0].sub), "the notice names the session and the reason");
  is(h.notices.length === 1 && h.notices[0].opts.session === "s1", "the notice belongs to the session");

  // --- the daemon refuses: its reason is the notice -----------------------
  const rail = { s1: { cwd: "/w/s1", scope: "s1@main" } };
  h = harness(rail, { status: 400, body: { error: "side run 'review' is still running" } });
  await h.ctx.requestSessionReview("s1", btn);
  is(h.sent.length === 1 && h.sent[0].url === "/api/cflow2/review-request", "the route is pressed");
  is(h.sent.length === 1 && h.sent[0].init.method === "POST", "as a POST");
  is(h.sent.length === 1 && h.sent[0].body.cwd === "/w/s1" && h.sent[0].body.scope === "s1@main",
     "the run's cwd and scope come from the rail row");
  is(h.notices.length === 1 && h.notices[0].title === "review request refused" &&
     h.notices[0].sub.includes("still running"), "the daemon's reason goes up");
  is(btn.disabled === false, "the button is usable again after a refusal");

  // --- started -------------------------------------------------------------
  h = harness(rail, { status: 200, body: { side: { scope: "s1@main+review" } } });
  await h.ctx.requestSessionReview("s1", btn);
  is(h.notices.length === 1 && h.notices[0].title === "review request started" &&
     h.notices[0].sub.includes("s1@main+review"), "a started side run is told");
  is(btn.disabled === false, "the button is usable again after a start");

  // --- markup --------------------------------------------------------------
  const tpl = html.slice(html.indexOf('id="term-header-template"'));
  const at = (id) => tpl.indexOf(`id="${id}"`);
  is(at("term-reviewreq") > 0, "the button is in the header template");
  is(at("term-beadstreebtn") < at("term-reviewreq") && at("term-reviewreq") < at("term-details"),
     "it stands among the panel buttons, before details");
  is(/\$\("term-reviewreq"\)\.addEventListener\("click"/.test(src), "the press is bound");

  if (FAIL.length) {
    console.error("FAIL");
    for (const line of FAIL) console.error(`  - ${line}`);
    process.exit(1);
  }
  console.log("ok");
})();
